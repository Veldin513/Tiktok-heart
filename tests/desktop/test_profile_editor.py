"""Profile editing through the desktop UI, using a local simulated API."""
import pytest
from playwright.sync_api import expect


@pytest.fixture
def editor(window, desktop):
    page, _, diag = window
    profiles = diag['profiles']
    for profile in profiles['items']:
        profile['edit_revision'] = 'r1'
    profiles['archived'] = []
    page.evaluate('refresh({full:true})')
    page.click('[data-view=profiles]')
    return page, profiles


def test_edit_delete_restore_profile(editor):
    page, profiles = editor
    requests = []
    beta = profiles['items'][1]

    def action(route):
        data = route.request.post_data_json
        requests.append(data)
        if data['action'] == 'rename':
            beta.update(label=data['name'], edit_revision='r2')
        elif data['action'] == 'archive':
            profiles['items'].remove(beta)
            profiles['archived'].append(dict(key='beta', label=beta['label'], edit_revision='r3'))
        else:
            profiles['items'].append(beta)
            profiles['archived'].clear()
        route.fulfill(json={'ok': True, 'data': {'key': 'beta', 'label': beta['label']}})

    page.route('**/api/profile-action', action)
    page.click('[data-edit-profile=alpha]')
    assert page.is_disabled('#profile-delete')
    page.keyboard.press('Escape')
    page.click('[data-profile-select=beta]')
    page.click('[data-edit-profile=beta]')
    page.fill('#profile-edit-name', ' Личный <тест> ')
    page.keyboard.press('Enter')
    expect(page.locator('#launch-profile option[value=beta]')).to_have_text('Личный <тест>')
    expect(page.locator('#target-profile-caption')).to_have_text('Личный <тест>')
    page.click('[data-edit-profile=beta]')
    page.click('#profile-delete')
    page.keyboard.press('Escape')
    expect(page.locator('#profile-editor')).to_be_visible()
    assert len(requests) == 1
    page.click('#profile-delete')
    page.click('#confirm-accept')
    page.click('#deleted-profiles summary')
    assert not page.locator('#launch-profile option[value=beta]').count()
    assert page.locator('[data-profile-select=alpha]').get_attribute('aria-pressed') == 'true'
    page.click('[data-restore-profile=beta]')
    expect(page.locator('#deleted-profiles')).to_be_hidden()
    expect(page.locator('[data-profile-select=beta]')).to_have_attribute('aria-pressed', 'true')
    assert requests == [
        dict(action='rename', profile_key='beta', name='Личный <тест>', revision='r1'),
        dict(action='archive', profile_key='beta', revision='r2'),
        dict(action='restore', profile_key='beta', revision='r3'),
    ]


def test_profile_editor_preserves_drafts_and_handles_lost_reply(editor):
    page, profiles = editor
    page.set_viewport_size(dict(width=320, height=610))
    page.click('[data-profile-select=beta]')
    page.evaluate("document.querySelector('#new-target-name').value='Анна'")
    page.click('[data-edit-profile=beta]')
    assert page.is_disabled('#profile-delete')
    assert page.locator('#profile-editor').evaluate('el => el.scrollWidth <= el.clientWidth')
    page.keyboard.press('Control+1')
    expect(page.locator('#view-profiles')).to_be_visible()
    page.fill('#profile-edit-name', '  ')
    page.click('#profile-edit-save')
    expect(page.locator('#profile-edit-status')).to_contain_text('Введите имя')
    expect(page.locator('#profile-edit-name')).to_have_attribute('aria-invalid', 'true')

    def disconnect(route):
        profiles['items'][1]['label'] = route.request.post_data_json['name']
        route.abort()

    page.route('**/api/profile-action', disconnect)
    page.fill('#profile-edit-name', 'Путешествия')
    expect(page.locator('#profile-edit-status')).not_to_contain_text('Введите имя')
    page.click('#profile-edit-save')
    expect(page.locator('#profile-editor')).to_be_hidden()
    expect(page.locator('#target-profile-caption')).to_have_text('Путешествия')
    expect(page.locator('#new-target-name')).to_have_value('Анна')


def test_profile_refresh_leaves_unaffected_controls_in_place(editor):
    page, profiles = editor
    button = page.locator('[data-edit-profile=beta]')
    button.focus()
    page.evaluate('window.editedButton = document.activeElement')
    profiles['items'][0]['label'] = 'Новое имя другого профиля'
    page.evaluate('refresh({full:true})')
    expect(button).to_be_focused()
    assert button.evaluate('button => button === window.editedButton')
    page.keyboard.press('Enter')
    page.fill('#profile-edit-name', 'Мой черновик')
    profiles['items'].reverse()
    page.evaluate('refresh({full:true})')
    expect(page.locator('#profile-edit-name')).to_have_value('Мой черновик')
    page.keyboard.press('Escape')
    expect(button).to_be_focused()


def test_pending_profile_actions_do_not_steal_a_new_selection(editor):
    page, profiles = editor
    profiles['archived'] = [dict(key='travel', label='Поездки', edit_revision='r1')]
    page.evaluate('refresh({full:true})')
    pending = []
    page.route('**/api/profile-action', lambda route: pending.append(route))
    schedule = page.locator('[data-profile-action="set_active"][data-profile-key="beta"]')
    schedule.focus()
    with page.expect_request('**/api/profile-action'):
        page.keyboard.press('Enter')
    expect(schedule).to_be_disabled()
    name = page.locator('[data-profile-select=beta]')
    expect(name).to_be_focused()
    profiles['items'][0]['active'] = False
    profiles['items'][1]['active'] = True
    pending.pop().fulfill(json={'ok': True, 'data': {}})
    expect(schedule).to_have_count(0)
    expect(name).to_be_focused()

    page.click('#deleted-profiles summary')
    with page.expect_request('**/api/profile-action'):
        page.click('[data-restore-profile=travel]')
    edit = page.locator('[data-edit-profile=beta]')
    edit.focus()
    profiles['items'].extend(profiles['archived'])
    profiles['archived'].clear()
    profiles['total'] = len(profiles['items'])
    pending.pop().fulfill(json={'ok': True, 'data': {}})
    expect(page.locator('[data-profile-select=travel]')).to_be_visible()
    expect(edit).to_be_focused()
    expect(page.locator('[data-profile-select=alpha]')).to_have_attribute('aria-pressed', 'true')


def test_stale_editor_does_not_overwrite_newer_profile(editor):
    page, profiles = editor
    page.click('[data-edit-profile=beta]')
    page.fill('#profile-edit-name', 'Моя правка')
    profiles['items'][1].update(label='Новое имя', edit_revision='r2')
    page.evaluate('refresh({full:true})')
    requests = []

    def reject(route):
        requests.append(route.request.post_data_json)
        route.fulfill(status=400, json={'ok': False, 'error': 'Профиль изменился.'})

    page.route('**/api/profile-action', reject)
    page.click('#profile-edit-save')
    expect(page.locator('#profile-edit-status')).to_have_text('Профиль изменился.')
    assert requests == [dict(action='rename', profile_key='beta', revision='r1', name='Моя правка')]
    expect(page.locator('#profile-edit-name')).to_have_value('Моя правка')
    page.click('#profile-edit-cancel')
    expect(page.locator('[data-edit-profile=beta]')).to_be_focused()
    page.click('[data-edit-profile=beta]')
    expect(page.locator('#profile-edit-name')).to_have_value('Новое имя')
