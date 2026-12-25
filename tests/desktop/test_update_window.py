"""Use only synthetic API replies to exercise the update and rollback controls."""
import pytest
from playwright.sync_api import expect


def available_update(token):
    return {'current_version': '2.3.0', 'available_version': '2.4.0', 'install_token': token,
            'rollback_version': '2.2.0', 'rollback_token': token}


def _show(page, width, theme):
    page.set_viewport_size({'width': width, 'height': 650})
    page.evaluate('theme => {applyTheme(theme); activateView("services");}', theme)
    page.locator('#source-updates > summary').press('Enter')


def _in_view(page, selector):
    assert page.locator(selector).evaluate("""el => {
        const r = el.getBoundingClientRect();
        const nav = document.querySelector('.sidebar').getBoundingClientRect();
        return r.height > 0 && r.left >= 0 && r.right <= innerWidth && r.bottom <= innerHeight &&
            r.top >= (el.closest('dialog') ? 0 : Math.max(0, nav.bottom));
    }"""), selector


@pytest.mark.parametrize(('width', 'height'), [(360, 530), (1280, 820)])
def test_version_menu_keeps_current_view_and_waits_for_manual_check(desktop, width, height):
    page = desktop
    page.emulate_media(reduced_motion='no-preference')
    page.set_viewport_size({'width': width, 'height': height})
    opener = page.locator('#source-updates > summary')
    panel = page.locator('.version-sheet')
    opener.press('Enter')
    page.keyboard.press('Tab')
    expect(page.locator('#update-check')).to_be_focused()
    expect(panel).to_be_in_viewport(ratio=1)
    page.keyboard.press('Escape')
    expect(panel).to_be_hidden()
    expect(opener).to_be_focused()
    expect(page.locator('#view-overview')).to_be_visible()

    opener.press('Enter')
    page.keyboard.press('Control+3')
    expect(panel).to_be_hidden()
    expect(page.locator('#view-messages')).to_be_visible()
    opener.press('Enter')
    page.locator('#update-status').press('Tab')
    expect(panel).to_be_hidden()
    expect(page.locator('#view-messages')).to_be_visible()


@pytest.mark.parametrize(('action', 'width', 'height'), [('install', 360, 530), ('rollback', 640, 410)])
@pytest.mark.parametrize('theme', ['dark', 'light'])
def test_keyboard_recovers_local_result_after_lost_reply(desktop, action, width, height, theme):
    page = desktop
    calls = []

    def respond(route):
        endpoint = route.request.url.rsplit('/', 1)[1]
        calls.append(endpoint)
        if endpoint == 'check':
            return route.fulfill(json={'ok': True, 'data': available_update('new')})
        if endpoint == action:
            return route.abort('connectionreset')
        if calls.count('status') == 1:
            return route.fulfill(status=409, json={'ok': False, 'error': 'Операция ещё выполняется.'})
        route.fulfill(json={'ok': True, 'data': {'restart_required': True, 'message': 'Перезапустите приложение.'}})

    page.route('**/api/updates/*', respond)
    _show(page, width, theme)
    page.set_viewport_size({'width': width, 'height': height})
    page.locator('#update-check').press('Enter')
    page.wait_for_selector('#update-install')
    _in_view(page, '#update-check:focus-visible')
    _in_view(page, '#update-rollback')
    page.keyboard.press('Tab')
    if action == 'rollback':
        page.keyboard.press('Tab')
    assert page.evaluate('document.activeElement.id') == 'update-' + action
    page.keyboard.press('Enter')
    page.wait_for_selector('#confirm-dialog[open]')
    _in_view(page, '#confirm-dialog [value=cancel]:focus-visible')
    _in_view(page, '#confirm-accept')
    page.keyboard.press('Tab')
    page.keyboard.press('Enter')
    page.wait_for_selector('#update-status:enabled')
    assert page.inner_text('#update-status') == 'Проверить результат'
    _in_view(page, '#update-status:focus-visible')
    _in_view(page, '#update-message')
    page.locator('#source-updates > summary').press('Enter')
    assert page.locator('#update-status').is_hidden()
    page.click('[data-view="overview"]')
    page.locator('#update-notice-open').press('Enter')
    _in_view(page, '#update-status:focus-visible')
    assert page.locator('#source-updates button:visible').all_inner_texts() == ['Проверить результат']
    page.keyboard.press('Enter')
    page.wait_for_selector('#update-status', state='hidden')
    _in_view(page, '#update-message:focus-visible')
    assert page.inner_text('#update-message') == 'Перезапустите приложение.'
    assert not page.locator('#toast.show').count()
    page.click('[data-view="overview"]')
    page.locator('#update-notice-open').press('Enter')
    _in_view(page, '#update-message:focus-visible')
    assert not page.locator('#source-updates button:visible').count()
    assert calls == ['check', action, 'status', 'status']


def test_late_update_reply_keeps_other_view_and_inactive_actions_inert(desktop):
    page = desktop
    page.emulate_media(reduced_motion='reduce')
    pending = []
    page.route('**/api/updates/*', lambda route: pending.append(route))
    _show(page, 360, 'dark')
    with page.expect_request('**/api/updates/check'):
        page.click('#update-check')
    assert page.get_attribute('#update-check', 'aria-busy') == 'true'
    page.click('[data-view="profiles"]')
    page.focus('#new-target-name')
    data = {**available_update('first'), 'message': 'Описание обновления. ' * 45}
    pending.pop().fulfill(json={'ok': True, 'data': data})
    page.wait_for_function('!document.querySelector("#update-install").hidden')
    assert page.get_attribute('#update-check', 'aria-busy') is None
    assert page.locator('#source-updates .primary:not([hidden])').evaluate_all('nodes => nodes.map(n => n.id)') == ['update-install']
    page.evaluate('document.querySelector("#update-install").click()')
    assert page.locator('#confirm-dialog').is_hidden()
    assert page.evaluate('document.activeElement.id') == 'new-target-name'
    page.locator('#source-updates > summary').press('Enter')
    page.keyboard.press('Tab')
    expect(page.locator('#update-message')).to_be_focused()
    assert not pending


@pytest.mark.parametrize(('action', 'width', 'theme'), [
    ('install', 360, 'light'), ('rollback', 1280, 'dark'),
])
def test_retry_requires_a_new_button_and_confirmation(desktop, action, width, theme):
    page = desktop
    calls = []

    def respond(route):
        endpoint = route.request.url.rsplit('/', 1)[1]
        calls.append((endpoint, route.request.post_data_json))
        if endpoint == 'check':
            return route.fulfill(json={'ok': True, 'data': available_update('first' if len(calls) == 1 else 'second')})
        if len(calls) == 2:
            return route.fulfill(status=409, json={'ok': False, 'error': 'Файлы изменились. ' + 'Ошибка' * 40})
        route.fulfill(json={'ok': True, 'data': {'current_version': '2.4.0', 'restart_required': True,
                                                'message': 'Перезапустите приложение.'}})

    page.route('**/api/updates/*', respond)
    _show(page, width, theme)
    page.click('#update-check')
    button = page.locator('#update-' + action)
    button.wait_for()
    button.evaluate('el => window.oldAction = el')
    button.press('Enter')
    assert page.locator('#confirm-dialog').evaluate('el => el.scrollWidth <= el.clientWidth')
    page.keyboard.press('Escape')
    page.wait_for_function('!document.querySelector("#confirm-dialog").dataset.confirming')
    assert button.evaluate('el => el.matches(":focus-visible")')
    button.click()
    page.click('#confirm-accept')
    page.get_by_text('Файлы изменились.', exact=False).wait_for()
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    assert button.is_hidden()
    page.click('#update-check')
    button.wait_for()
    page.evaluate('oldAction.click()')
    assert page.locator('#confirm-dialog').is_hidden()
    button.click()
    page.click('#confirm-accept')
    page.locator('#update-check').wait_for(state='hidden')
    assert calls == [('check', {}), (action, {'token': 'first'}), ('check', {}), (action, {'token': 'second'})]


@pytest.mark.parametrize(('action', 'width', 'theme'), [
    ('install', 1280, 'light'), ('rollback', 360, 'dark'),
])
def test_lost_reply_only_rechecks_local_status(desktop, action, width, theme):
    page = desktop
    calls = []

    def respond(route):
        endpoint = route.request.url.rsplit('/', 1)[1]
        calls.append(endpoint)
        if endpoint == 'check':
            return route.fulfill(json={'ok': True, 'data': available_update('first')})
        if endpoint == action:
            return route.abort('connectionreset')
        if action == 'install' and calls.count('status') == 1:
            return route.fulfill(status=409, json={'ok': False, 'error': 'Операция ещё выполняется.'})
        route.fulfill(json={'ok': True, 'data': {
            'current_version': '2.4.0' if action == 'install' else '2.2.0',
            'restart_required': True, 'message': 'Перезапустите приложение.'}})

    page.route('**/api/updates/*', respond)
    _show(page, width, theme)
    page.click('#update-check')
    page.click('#update-' + action)
    page.click('#confirm-accept')
    page.locator('#update-check').wait_for(state='hidden')
    if action == 'install':
        assert page.locator('#update-version').is_hidden()
        assert page.locator('#source-updates button:visible').all_inner_texts() == ['Проверить результат']
        assert 'Операция ещё выполняется.' in page.inner_text('#update-message')
        page.click('#update-status')
    page.get_by_text('Перезапустите приложение.', exact=True).wait_for()
    assert not page.locator('#source-updates button:visible').count()
    assert page.inner_text('#update-version') == ('v2.4.0' if action == 'install' else 'v2.2.0')
    assert calls == ['check', action, 'status'] + (['status'] if action == 'install' else [])


@pytest.mark.parametrize('reply', ['restart', 'lost', 'failed_status'])
def test_unreadable_version_after_replacement_requires_restart(desktop, reply):
    page = desktop
    calls = []

    def respond(route):
        endpoint = route.request.url.rsplit('/', 1)[1]
        calls.append(endpoint)
        if endpoint == 'check':
            return route.fulfill(json={'ok': True, 'data': available_update('first')})
        if endpoint == 'install':
            if reply == 'lost':
                return route.abort('connectionreset')
            if reply == 'failed_status':
                return route.fulfill(status=500, json={'ok': False, 'error': 'Ошибка статуса.'})
            return route.fulfill(status=400, json={'ok': False, 'error': 'Установка прервана.',
                                                   'restart_required': True})
        route.fulfill(json={'ok': True, 'data': {'restart_required': True,
                                                'message': 'Для продолжения перезапустите приложение.'}})

    page.route('**/api/updates/*', respond)
    _show(page, 360, 'dark')
    page.click('#update-check')
    page.click('#update-install')
    page.click('#confirm-accept')
    page.wait_for_function('document.querySelector("#update-install").hidden')
    assert 'перезапустите' in page.inner_text('#update-message').lower()
    assert not page.locator('#source-updates button:visible').count()
    page.evaluate('updates.showVersion("2.3.0")')
    assert page.locator('#update-version').is_hidden()
    assert calls == ['check', 'install'] + ([] if reply == 'restart' else ['status'])


@pytest.mark.parametrize(('action', 'theme'), [('install', 'light'), ('rollback', 'dark')])
def test_cancel_update_preserves_drafts_and_never_exposes_text(desktop, action, theme):
    page = desktop
    page.set_viewport_size(dict(width=490, height=340))
    page.evaluate('t => applyTheme(t)', theme)
    calls = []

    def serve(route):
        calls.append(route.request.url.rsplit('/', 1)[1])
        route.fulfill(json={'ok': True, 'data': available_update('checked')})

    page.route('**/api/updates/*', serve)
    page.keyboard.press('Control+3')
    page.fill('#message-editor', 'Private draft')
    page.keyboard.press('Control+4')
    page.fill('#new-target-name', 'Private name')
    page.click('[data-profile-key="beta"] [data-profile-select]')
    page.keyboard.press('Control+6')
    page.fill('#telegram-admin', 'Private label')
    page.click('#schedule-12h')
    page.click('#source-updates > summary')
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
def test_guard_keeps_navigation_and_drafts_available_during_write(desktop, outcome):
    page = desktop
    writes = []
    statuses = []

    def serve(route):
        endpoint = route.request.url.rsplit('/', 1)[1]
        if endpoint == 'check':
            return route.fulfill(json={'ok': True, 'data': available_update('checked')})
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
    page.click('#source-updates > summary')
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


def test_reverted_schedule_is_not_flagged_as_a_lost_draft(desktop):
    page = desktop
    page.keyboard.press('Control+6')
    page.click('#schedule-12h')
    assert 'расписание' in page.evaluate('guardUpdateDrafts()')
    page.click('#schedule-12h')
    assert not page.evaluate('guardUpdateDrafts()')


def test_reload_before_restart_keeps_controls_read_only(desktop):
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
