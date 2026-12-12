"""Check navigation against the isolated desktop UI and simulated API."""
import pytest
from test_desktop_profile_flow import WEB, desktop_page

pytestmark = pytest.mark.skipif(not (WEB.parents[1] / '.playwright-browsers').exists(), reason='local Chromium not installed')


@pytest.fixture(autouse=True)
def local_browser(monkeypatch):
    monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(WEB.parents[1] / '.playwright-browsers'))


@pytest.mark.parametrize('theme', ['light', 'dark'])
def test_navigation_is_stable_at_minimum_window_width(theme):
    with desktop_page() as (page, _, _):
        page.set_viewport_size({'width': 980, 'height': 680})
        page.evaluate('theme => applyTheme(theme)', theme)
        assert page.locator('#page-title').inner_text() == 'Главная'
        page.click('#mode-toggle')
        items = page.locator('.nav-item:visible')
        assert items.count() == 8
        positions = items.evaluate_all('nodes => nodes.map(n => [n.offsetLeft, n.offsetTop])')
        assert len({y for x, y in positions}) == 1
        page.keyboard.press('Control+4')
        assert page.locator('.nav-item[aria-current="page"]').inner_text() == 'Профили и очередь'
        assert items.evaluate_all('nodes => nodes.map(n => [n.offsetLeft, n.offsetTop])') == positions
        assert page.locator('.topbar').evaluate('el => el.scrollWidth <= el.clientWidth')
        page.set_viewport_size({'width': 1041, 'height': 680})
        assert page.locator('#page-title').evaluate('el => el.clientHeight < 2 * parseFloat(getComputedStyle(el).lineHeight)')
        assert page.locator('.top-actions').evaluate('el => el.clientHeight === el.querySelector("button").offsetHeight')
        page.keyboard.press('Control+8')
        assert page.locator('#page-title').inner_text() == 'Журнал'
        page.click('#mode-toggle')
        assert page.locator('.nav-item[aria-current="page"]').inner_text() == 'Главная'


def test_refresh_shortcut_never_starts_workers_and_keeps_drafts():
    with desktop_page() as (page, calls, _):
        page.set_default_timeout(4000)
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        page.click('[data-view="messages"]')
        page.fill('#message-editor', 'Черновик')
        with page.expect_request('**/api/diagnostics?*'):
            page.keyboard.press('Control+r')
        page.wait_for_function('!state.refreshInFlight')
        assert page.input_value('#message-editor') == 'Черновик'
        page.keyboard.press('Control+Shift+r')
        page.locator('#confirm-dialog').wait_for()
        page.keyboard.press('Escape')
        assert not any(method == 'POST' for method, *_ in calls)


@pytest.mark.parametrize('shortcut', ['Control+8', 'Control+l'])
def test_log_shortcuts_open_journal_from_simple_mode(shortcut):
    with desktop_page() as (page, _, _):
        page.click('[data-view="browser"]')
        page.select_option('#bot-profile', 'beta')
        page.keyboard.press(shortcut)
        assert page.locator('#view-logs').is_visible()
        assert page.input_value('#log-profile') == 'beta'
        if shortcut == 'Control+l':
            assert page.evaluate('document.activeElement.id') == 'log-search'


def test_keyboard_navigation_is_visible_in_a_short_window():
    with desktop_page() as (page, _, _):
        page.set_viewport_size({'width': 1280, 'height': 460})
        page.evaluate("applyUiMode('advanced')")
        page.emulate_media(reduced_motion='reduce')
        for _ in range(10):
            page.keyboard.press('Tab')
            assert page.evaluate('''() => {
                const el = document.activeElement;
                const rect = el.getBoundingClientRect();
                const style = getComputedStyle(el);
                return el.closest(".sidebar") && parseFloat(style.outlineWidth) >= 2 &&
                    style.transitionDuration === "0s" &&
                    el.contains(document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2));
            }''')
        page.keyboard.press('Control+1')
        page.wait_for_function('document.querySelector(".nav").scrollTop === 0', timeout=2000)
        assert page.locator('.nav-item.active').get_attribute('aria-keyshortcuts') == 'Control+1'
