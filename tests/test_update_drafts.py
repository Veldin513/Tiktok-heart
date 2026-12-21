"""Simulate local editing, confirmation and interrupted updates without changing the app."""
import pytest
from playwright.sync_api import expect
from test_activity_ui import desktop  # noqa: F401
from test_update_window import _available


@pytest.mark.parametrize(('action', 'theme'), [('install', 'light'), ('rollback', 'dark')])
def test_cancel_update_preserves_drafts_and_never_exposes_text(desktop, action, theme):  # noqa: F811
    page = desktop
    page.set_viewport_size(dict(width=490, height=340))
    page.evaluate('t => applyTheme(t)', theme)
    calls = []

    def serve(route):
        calls.append(route.request.url.rsplit('/', 1)[1])
        route.fulfill(json={'ok': True, 'data': _available('checked')})

    page.route('**/api/updates/*', serve)
    page.keyboard.press('Control+3')
    page.fill('#message-editor', 'Private draft')
    page.keyboard.press('Control+4')
    page.fill('#new-target-name', 'Private name')
    page.click('[data-profile-key="beta"] [data-profile-select]')
    page.keyboard.press('Control+6')
    page.fill('#telegram-admin', 'Private label')
    page.click('#schedule-12h')
    page.click('#update-check')
    page.click('#update-' + action)
    note = page.inner_text('#confirm-message')
    assert all(label in note.lower() for label in ('сообщения', 'адресаты', 'telegram', 'расписание'))
    assert 'Private' not in note
    assert 'без сохранения' in page.inner_text('#confirm-accept')
    page.keyboard.press('Escape')
    expect(page.locator('#telegram-admin')).to_have_value('Private label')
    assert not page.is_checked('#schedule-12h')
    page.keyboard.press('Control+4')
    page.click('[data-profile-key="alpha"] [data-profile-select]')
    expect(page.locator('#new-target-name')).to_have_value('Private name')
    page.keyboard.press('Control+3')
    expect(page.locator('#message-editor')).to_have_value('Private draft')
    assert calls == ['check']


@pytest.mark.parametrize('outcome', ['rejected', 'offline', 'committed'])
def test_guard_keeps_navigation_and_drafts_available_during_write(desktop, outcome):  # noqa: F811
    page = desktop
    writes = []
    statuses = []

    def serve(route):
        endpoint = route.request.url.rsplit('/', 1)[1]
        if endpoint == 'check':
            return route.fulfill(json={'ok': True, 'data': _available('checked')})
        if endpoint == 'status':
            statuses.append(endpoint)
            if len(statuses) == 1:
                return route.abort('connectionreset')
            return route.fulfill(json={'ok': True, 'data': {'current_version': '2.3.0', 'restart_required': False}})
        writes.append(route)

    page.route('**/api/updates/*', serve)
    page.keyboard.press('Control+3')
    editor = page.locator('#message-editor')
    editor.fill('Local draft')
    page.keyboard.press('Control+6')
    page.click('#update-check')
    page.click('#update-install')
    with page.expect_request('**/api/updates/install') as request:
        page.click('#confirm-accept')
    assert request.value.post_data_json == {'token': 'checked'}
    page.keyboard.press('Control+3')
    expect(editor).to_have_value('Local draft')
    assert editor.evaluate('el => el.readOnly')
    page.keyboard.press('Control+s')
    page.keyboard.press('Control+1')
    expect(page.locator('[data-action=stop_all]')).to_be_enabled()
    page.keyboard.press('Control+4')
    assert page.locator('#new-target-name').evaluate('el => !!el.closest("[inert]")')
    if outcome == 'rejected':
        writes[0].fulfill(status=400, json={'ok': False, 'error': 'Очередь занята.'})
    elif outcome == 'offline':
        writes[0].abort('connectionreset')
        expect(page.locator('#update-notice-label')).to_contain_text('Проверьте результат')
        page.click('#update-notice-open')
        expect(page.locator('#update-status')).to_be_focused()
        page.click('#update-status')
    else:
        writes[0].fulfill(json={'ok': True, 'data': {'current_version': '2.4.0', 'restart_required': True}})
        expect(page.locator('#update-notice-label')).to_contain_text('закройте')
    if outcome != 'committed':
        expect(page.locator('#update-notice')).to_be_hidden()
    page.keyboard.press('Control+3')
    expect(editor).to_have_value('Local draft')
    assert editor.is_editable() == (outcome != 'committed')
    assert len(writes) == 1


def test_reverted_schedule_is_not_flagged_as_a_lost_draft(desktop):  # noqa: F811
    page = desktop
    page.keyboard.press('Control+6')
    page.click('#schedule-12h')
    assert 'расписание' in page.evaluate('guardUpdateDrafts()')
    page.click('#schedule-12h')
    assert not page.evaluate('guardUpdateDrafts()')


def test_reload_before_restart_keeps_controls_read_only(desktop):  # noqa: F811
    page = desktop
    data = page.evaluate('state.diagnostics')
    data['update_restart_required'] = True
    page.route('**/api/live?startup=1&*', lambda route: route.fulfill(json={'ok': True, 'data': data}))
    page.reload()
    expect(page.locator('#update-notice-label')).to_contain_text('закройте', timeout=2000)
    expect(page.locator('[data-action=stop_all]')).to_be_enabled()
    page.keyboard.press('Control+3')
    expect(page.locator('#message-editor')).not_to_be_editable()
    page.click('#update-notice-open')
    expect(page.locator('#update-message')).to_be_focused()
    expect(page.locator('#update-message')).to_contain_text('Перезапустите')
    expect(page.locator('#update-check')).to_be_hidden()
