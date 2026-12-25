"""Keyboard feedback with large text in a temporary Chromium page and mocked API."""
import pytest


@pytest.fixture(params=[(360, 530), (640, 410)])
def compact_page(desktop, request):
    page = desktop
    width, height = request.param
    page.set_viewport_size({'width': width, 'height': height})
    page.add_style_tag(content="""
        :is(#view-diagnostics,#view-services) :is(.hint,button,select,input,textarea,.field-label,strong,
        h2,.badge,.setting-toggle,#diagnostic-summary) { font-size: 21px !important; }
    """)
    return page


def _visible(page, selector):
    assert page.locator(selector).evaluate("""el => {
        const r = el.getBoundingClientRect();
        const menu = document.querySelector(".sidebar").getBoundingClientRect();
        return r.height > 0 && r.top >= Math.max(0, menu.bottom) && r.bottom <= innerHeight &&
            r.left >= 0 && r.right <= innerWidth && document.documentElement.scrollWidth <= innerWidth;
    }"""), selector


@pytest.mark.parametrize('theme', ['light', 'dark'])
def test_large_text_diagnostics_wait_error_and_keyboard_retry(compact_page, theme):
    page = compact_page
    page.evaluate('theme => applyTheme(theme)', theme)
    pending = []
    page.route('**/api/checks?*', lambda route: route.abort('connectionreset'), times=1)
    page.route('**/api/checks/run', lambda route: pending.append(route))
    page.click('[data-view="diagnostics"]')
    page.wait_for_selector('#diagnostic-current')
    _visible(page, '#diagnostic-summary')
    _visible(page, '#diagnostic-current')
    page.click('#diagnostic-current')
    page.wait_for_selector('[data-check-action="messages"]')
    page.focus('#diagnostic-profile')
    page.keyboard.press('Tab')
    with page.expect_request('**/api/checks/run'):
        page.keyboard.press('Enter')
    assert page.is_disabled('#diagnostic-run')
    assert 'Проверяем' in page.inner_text('#diagnostic-summary')
    _visible(page, '#diagnostic-summary:focus')
    error = 'ОшибкаЧтенияФайла' * 6
    pending.pop().fulfill(status=409, json={'ok': False, 'error': error})
    page.wait_for_selector('#diagnostic-current:focus')
    assert error in page.inner_text('#diagnostic-summary')
    _visible(page, '#diagnostic-summary')
    _visible(page, '#diagnostic-current')
    with page.expect_request('**/api/checks?*'):
        page.keyboard.press('Enter')
    page.wait_for_selector('[data-check-action="messages"]')
    assert page.is_hidden('#diagnostic-current') and page.is_enabled('#diagnostic-run')
    _visible(page, '#diagnostic-summary:focus')

    with page.expect_request('**/api/checks/run'):
        page.click('#diagnostic-run')
    page.focus('[data-view="services"]')
    pending.pop().fulfill(status=409, json={'ok': False, 'error': error})
    page.wait_for_selector('#diagnostic-current')
    assert page.is_visible('[data-view="services"]:focus')


@pytest.mark.parametrize('theme', ['light', 'dark'])
def test_large_text_services_wait_and_error_keep_controls_in_view(compact_page, theme):
    page = compact_page
    page.evaluate('theme => applyTheme(theme)', theme)
    page.click('[data-view="services"]')
    page.wait_for_function('state.telegramLoaded && !state.telegramBusy')
    pending = []
    for button, status, api in (('#telegram-check', '#telegram-settings-status', 'telegram/check'),
                                ('#schedule-save', '#schedule-result', 'schedule')):
        page.route('**/api/' + api, lambda route: pending.append(route))
        page.focus(button)
        with page.expect_request('**/api/' + api):
            page.keyboard.press('Enter')
        assert page.is_disabled(button)
        _visible(page, button)
        if button == '#telegram-check':
            _visible(page, status)
            assert 'Подождите' in page.inner_text(status)
        else:
            assert 'Сохраняю' in page.inner_text(button)
        error = 'ОшибкаЧтенияФайла' * 40
        pending.pop().fulfill(status=409, json={'ok': False, 'error': error})
        page.wait_for_selector(status + '[data-error="true"]')
        assert error in page.inner_text(status)
        _visible(page, status)
        _visible(page, button + ':focus')
        page.keyboard.press('Tab')
        assert page.locator(status).evaluate('el => el === document.activeElement && el.scrollHeight > el.clientHeight')
