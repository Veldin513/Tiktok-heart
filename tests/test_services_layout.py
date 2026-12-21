"""Use a synthetic page to check keyboard access to the services settings."""
import pytest
from test_activity_ui import desktop  # noqa: F401


def _show(page, width, theme):
    page.set_viewport_size({'width': width, 'height': 650})
    page.evaluate('theme => applyTheme(theme)', theme)
    page.click('[data-view="services"]')
    page.wait_for_function('state.telegramLoaded && !state.telegramBusy')


def _assert_feedback(page, control, result, text):
    assert page.locator(control).evaluate('el => el.matches(":focus-visible")')
    status = page.locator(result)
    assert text in status.inner_text()
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    assert status.evaluate("""el => {
        const rect = el.getBoundingClientRect();
        const menu = document.querySelector('.sidebar').getBoundingClientRect();
        return rect.bottom <= innerHeight && rect.top >= (menu.right > rect.left ? menu.bottom : 0);
    }""")


@pytest.mark.parametrize('width', [360, 820, 1280])
def test_services_keep_focus_and_display_errors_beside_controls(desktop, width):  # noqa: F811
    page = desktop
    error = 'Проверка не удалась. ' + 'ДлиннаяОшибка' * 6
    failed = True

    def respond(route):
        if failed:
            return route.fulfill(status=409, json={'ok': False, 'error': error})
        if route.request.url.endswith('/api/schedule'):
            return route.fulfill(json={'ok': True, 'data': {'save_confirmed': True}})
        route.fulfill(json={'ok': True, 'data': {'name': 'Пример', 'username': 'example'}})

    page.route('**/api/telegram/check', respond)
    page.route('**/api/schedule', respond)
    for theme in ('light', 'dark'):
        _show(page, width, theme)
        for failed in (True, False):
            page.focus('#telegram-botfather')
            page.keyboard.press('Tab')
            page.keyboard.press('Enter')
            page.wait_for_function('!state.telegramBusy')
            _assert_feedback(page, '#telegram-check', '#telegram-settings-status', error if failed else 'Токен принят')
            page.focus('#schedule-enabled')
            page.keyboard.press('Shift+Tab')
            page.keyboard.press('Enter')
            page.wait_for_function('!state.scheduleSaveInFlight')
            _assert_feedback(page, '#schedule-save', '#schedule-result', error if failed else 'Автозапуск сохранён')
            page.keyboard.press('Tab')
            assert page.locator('#schedule-enabled').evaluate('el => el.matches(":focus-visible")')
            page.keyboard.press('Space')
            assert page.locator('#schedule-result').is_hidden()
            assert 'отключится' in page.inner_text('#schedule-mode')
            assert page.locator('#schedule-12h').is_disabled()
            page.keyboard.press('Space')
            page.keyboard.press('Tab')
            assert page.locator('#schedule-12h').evaluate('el => el.matches(":focus-visible")')
            page.keyboard.press('Space')
            assert page.locator('#schedule-12h').is_checked()


def test_late_telegram_error_does_not_take_focus_from_schedule(desktop):  # noqa: F811
    page = desktop
    pending = []
    page.route('**/api/telegram/check', lambda route: pending.append(route))
    _show(page, 360, 'dark')
    with page.expect_request('**/api/telegram/check'):
        page.click('#telegram-check')
    page.focus('#schedule-enabled')
    pending[0].fulfill(status=409, json={'ok': False, 'error': 'Токен не принят'})
    page.wait_for_function('!state.telegramBusy')
    assert page.evaluate("document.activeElement.id === 'schedule-enabled'")


def test_telegram_save_failure_keeps_draft_and_retry_keeps_focus(desktop):  # noqa: F811
    page = desktop
    settings = {'token_configured': True, 'admin_name': 'Пример', 'admin_chat_ids': [123],
                'allowed_chat_ids': [123], 'revision': 'sample'}
    saves = []

    def respond(route):
        if route.request.method == 'POST':
            saves.append(route.request.post_data_json['admin_name'])
            if len(saves) == 1:
                return route.fulfill(status=409, json={'ok': False, 'error': 'Повторите сохранение.'})
            settings['admin_name'] = saves[-1]
        route.fulfill(json={'ok': True, 'data': settings})

    page.route('**/api/telegram/settings*', respond)
    _show(page, 360, 'light')
    page.fill('#telegram-admin', 'Новое имя')
    page.focus('#telegram-ids')
    page.keyboard.press('Tab')
    for text in ('Повторите сохранение.', 'Сохранено.'):
        page.keyboard.press('Enter')
        page.wait_for_function('!state.telegramBusy')
        _assert_feedback(page, '#telegram-settings-form [type=submit]', '#telegram-settings-status', text)
        assert page.input_value('#telegram-admin') == 'Новое имя'
    assert saves == ['Новое имя', 'Новое имя']


def _configured_telegram(page, theme):
    settings = {'token_configured': True, 'admin_name': 'Пример', 'admin_chat_ids': [123],
                'allowed_chat_ids': [123, 456, 789], 'revision': 'shown'}
    page.route('**/api/telegram/settings*', lambda route: route.fulfill(json={'ok': True, 'data': settings}))
    page.evaluate('state.diagnostics.telegram_ready = true')
    _show(page, 420, theme)
    page.evaluate('state.diagnostics.telegram_ready = true; renderTelegramControls()')


def test_pending_access_edits_prevent_old_bot_start_and_keep_stop_available(desktop):  # noqa: F811
    page = desktop
    _configured_telegram(page, 'dark')
    assert page.is_enabled('#telegram-toggle')
    page.fill('#telegram-ids', '456')
    assert page.is_disabled('#telegram-toggle')
    assert page.is_disabled('#telegram-send-test')
    assert 'Сохраните' in page.inner_text('#telegram-guide')
    assert page.is_visible('#telegram-reload')
    page.click('[data-view="overview"]')
    assert page.get_attribute('#home-telegram', 'data-action') is None
    page.click('#home-telegram')
    assert page.is_visible('#telegram-settings-form')
    assert page.input_value('#telegram-ids') == '456'
    assert page.evaluate('runAction("restart_all")') is False
    assert page.evaluate('runAction("start_telegram")') is False
    page.evaluate('renderTelegramControls({telegram_bot:{running:true}})')
    assert page.is_enabled('#telegram-toggle')
    assert page.get_attribute('#home-telegram', 'data-action') == 'stop_telegram'
    page.evaluate('renderTelegramControls({telegram_ready:true})')
    page.click('#telegram-reload')
    page.click('#confirm-accept')
    page.wait_for_function('!state.telegramDirty && !state.telegramBusy')
    assert page.is_enabled('#telegram-toggle')
    assert page.input_value('#telegram-ids') == '456, 789'


@pytest.mark.parametrize('reason', ['settings_changed', 'unconfirmed'])
def test_telegram_test_pins_recipients_and_displays_partial_result(desktop, reason):  # noqa: F811
    page = desktop
    _configured_telegram(page, 'light')
    requests = []

    def respond(route):
        requests.append(route.request.post_data_json)
        route.fulfill(json={'ok': True, 'data': {'delivered_count': 1, 'total_count': 3, 'interrupted': reason}})

    page.route('**/api/telegram/test', respond)
    page.click('#telegram-send-test')
    assert 'Чатов в списке: 3' in page.inner_text('#confirm-message')
    with page.expect_request('**/api/telegram/test'):
        page.click('#confirm-accept')
    page.wait_for_function('!state.telegramBusy')
    assert requests == [{'revision': 'shown'}]
    status = page.locator('#telegram-settings-status')
    assert '1 из 3' in status.inner_text()
    assert 'повтор' in status.inner_text().lower()
    assert status.get_attribute('data-error') == 'true'
    assert page.is_visible('#telegram-reload') == (reason == 'settings_changed')
