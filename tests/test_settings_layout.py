"""Exercise the settings screens using only local HTML and synthetic profiles."""
import pytest
from test_desktop_profile_flow import WEB, desktop_page

pytestmark = pytest.mark.skipif(not (WEB.parents[1] / '.playwright-browsers').exists(), reason='local Chromium not installed')


@pytest.fixture(autouse=True)
def local_browser(monkeypatch):
    monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(WEB.parents[1] / '.playwright-browsers'))


def test_browser_shows_login_state_without_expanding_technical_data():
    with desktop_page() as (page, calls, _):
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        page.click('[data-view="browser"]')
        badge = page.locator('#browser-auth-state')
        page.evaluate('renderBrowser({manual_login_pending: true})')
        assert badge.inner_text() == 'Выполняется вход'
        assert page.locator('#dedicated-login-verify').is_visible()
        assert page.locator('#dedicated-login-cancel').is_visible()
        assert page.locator('#browser-kv').is_hidden()
        page.evaluate('renderBrowser({default_profile_exists:true, cookies_exists:true, session_validation:{valid:true}})')
        assert badge.inner_text() == 'Вход проверен ранее'
        assert page.locator('#dedicated-login-actions').is_hidden()
        page.evaluate('renderBrowser({}, {loading:true})')
        assert badge.inner_text() == 'Загрузка…'
        assert not page.locator('#browser-kv').text_content()
        page.evaluate('renderBrowser({}, {error:true})')
        assert badge.inner_text() == 'Ошибка загрузки'
        assert not any(method == 'POST' for method, *_ in calls)


def test_dedicated_login_buttons_follow_selected_profile():
    with desktop_page() as (page, _, diag):
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        page.click('[data-view="browser"]')
        pending = page.locator('#dedicated-login-actions')
        assert pending.is_hidden()

        def fake_login(route):
            assert route.request.post_data_json['bot_profile_key'] == 'alpha'
            diag['browser_profile']['manual_login_pending'] = route.request.url.endswith('/open')
            route.fulfill(json={'ok': True, 'data': {}})

        page.route('**/api/dedicated-login/*', fake_login)
        page.route('**/api/browser-profile?profile_key=alpha*', lambda route: route.fulfill(
            json={'ok': True, 'data': diag['browser_profile']}))
        page.click('#dedicated-login-open')
        pending.wait_for()
        page.select_option('#bot-profile', 'beta')
        pending.wait_for(state='hidden')
        page.wait_for_function("state.selectedBrowserProfile?.profile_key === 'beta'")
        page.select_option('#bot-profile', 'alpha')
        pending.wait_for()
        page.click('#dedicated-login-cancel')
        pending.wait_for(state='hidden')
        assert page.locator('#dedicated-login-result').inner_text() == 'Вход отменён.'


def test_schedule_repeat_cannot_be_saved_without_autostart():
    with desktop_page() as (page, calls, diag):
        page.set_default_timeout(4000)
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        page.click('[data-view="services"]')
        repeat = page.locator('#schedule-12h')
        assert repeat.is_checked()
        page.uncheck('#schedule-enabled')
        assert repeat.is_disabled() and not repeat.is_checked()
        page.evaluate('refresh()')
        assert 'отключится' in page.inner_text('#schedule-mode')
        assert repeat.is_disabled()
        posted = []

        def fake_save(route):
            posted.append(route.request.post_data_json)
            diag['worker_schedule'].update(enabled=False, every_12_hours=True)
            route.fulfill(json={'ok': True, 'data': {}})

        page.route('**/api/schedule', fake_save)
        page.click('#schedule-save')
        page.wait_for_function('!state.scheduleSaveInFlight && !state.scheduleDirty')
        assert not posted[0]['enabled'] and not posted[0]['every_12_hours']
        assert repeat.is_disabled() and not repeat.is_checked()
        page.check('#schedule-enabled')
        repeat.check()
        assert '12 часов' in page.inner_text('#schedule-meta')
        assert not any(method == 'POST' for method, *_ in calls)


def test_settings_fit_in_both_themes(tmp_path):
    with desktop_page() as (page, calls, _):
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        for view, control in [('browser', '#dedicated-login-open'), ('services', '#telegram-token'),
                              ('protection', '#protection-enable')]:
            page.click(f'[data-view="{view}"]')
            page.locator(control).wait_for()
            for width, theme in [(1280, 'light'), (980, 'dark'), (720, 'light'), (420, 'dark')]:
                page.set_viewport_size({'width': width, 'height': 820})
                page.evaluate('theme => document.documentElement.dataset.theme = theme', theme)
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), (view, width)
                assert page.locator(control).bounding_box()['y'] < 730, (view, width)
                if width in (980, 1280):
                    page.screenshot(path=str(tmp_path / f'{view}-{theme}.png'), full_page=True, animations='disabled')
            if view == 'browser':
                page.eval_on_selector_all('#view-browser details', 'items => items.forEach(item => item.open = true)')
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            page.set_viewport_size({'width': 1280, 'height': 820})
        assert not any(method == 'POST' for method, *_ in calls)
