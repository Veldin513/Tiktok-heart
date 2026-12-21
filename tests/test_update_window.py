"""Use only synthetic API replies to exercise the update and rollback controls."""
import pytest
from test_activity_ui import desktop  # noqa: F401


def _show(page, width, theme):
    page.set_viewport_size({'width': width, 'height': 650})
    page.evaluate('theme => {applyTheme(theme); applyUiMode("advanced"); activateView("services");}', theme)


def _available(token):
    return {'current_version': '2.3.0', 'available_version': '2.4.0', 'install_token': token,
            'rollback_version': '2.2.0', 'rollback_token': token}


def _in_view(page, selector):
    assert page.locator(selector).evaluate("""el => {
        const r = el.getBoundingClientRect();
        const nav = document.querySelector('.sidebar').getBoundingClientRect();
        return r.height > 0 && r.left >= 0 && r.right <= innerWidth && r.bottom <= innerHeight &&
            r.top >= (el.closest('dialog') ? 0 : Math.max(0, nav.bottom));
    }"""), selector


@pytest.mark.parametrize(('action', 'width', 'height'), [('install', 360, 530), ('rollback', 640, 410)])
@pytest.mark.parametrize('theme', ['dark', 'light'])
def test_keyboard_recovers_local_result_after_lost_reply(desktop, action, width, height, theme):  # noqa: F811
    page = desktop
    calls = []

    def respond(route):
        endpoint = route.request.url.rsplit('/', 1)[1]
        calls.append(endpoint)
        if endpoint == 'check':
            return route.fulfill(json={'ok': True, 'data': _available('new')})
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


def test_late_update_reply_keeps_other_view_and_inactive_actions_inert(desktop):  # noqa: F811
    page = desktop
    pending = []
    page.route('**/api/updates/*', lambda route: pending.append(route))
    _show(page, 360, 'dark')
    with page.expect_request('**/api/updates/check'):
        page.click('#update-check')
    page.click('[data-view="profiles"]')
    page.focus('#new-target-name')
    pending.pop().fulfill(json={'ok': True, 'data': _available('first')})
    page.wait_for_function('!document.querySelector("#update-install").hidden')
    page.evaluate('document.querySelector("#update-install").click()')
    assert page.locator('#confirm-dialog').is_hidden()
    assert page.evaluate('document.activeElement.id') == 'new-target-name'
    assert not pending


@pytest.mark.parametrize(('action', 'width', 'theme'), [
    ('install', 360, 'light'), ('rollback', 1280, 'dark'),
])
def test_retry_requires_a_new_button_and_confirmation(desktop, action, width, theme):  # noqa: F811
    page = desktop
    calls = []

    def respond(route):
        endpoint = route.request.url.rsplit('/', 1)[1]
        calls.append((endpoint, route.request.post_data_json))
        if endpoint == 'check':
            return route.fulfill(json={'ok': True, 'data': _available('first' if len(calls) == 1 else 'second')})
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
def test_lost_reply_only_rechecks_local_status(desktop, action, width, theme):  # noqa: F811
    page = desktop
    calls = []

    def respond(route):
        endpoint = route.request.url.rsplit('/', 1)[1]
        calls.append(endpoint)
        if endpoint == 'check':
            return route.fulfill(json={'ok': True, 'data': _available('first')})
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
def test_unreadable_version_after_replacement_requires_restart(desktop, reply):  # noqa: F811
    page = desktop
    calls = []

    def respond(route):
        endpoint = route.request.url.rsplit('/', 1)[1]
        calls.append(endpoint)
        if endpoint == 'check':
            return route.fulfill(json={'ok': True, 'data': _available('first')})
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
