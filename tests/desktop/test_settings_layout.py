"""Exercise the settings screens using only local HTML and synthetic profiles."""
import pytest

from tests.support.desktop import desktop_page

pytestmark = pytest.mark.usefixtures('local_browser')


def test_browser_shows_login_state_without_expanding_technical_data():
    with desktop_page() as (page, calls, _):
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        page.click('[data-view="browser"]')
        badge = page.locator('#browser-auth-state')
        page.evaluate("renderBrowser({profile_key: 'alpha', manual_login_pending: true, manual_login_revision: 'a'.repeat(16)})")
        assert badge.inner_text() == 'Выполняется вход'
        assert page.locator('#dedicated-login-verify').is_visible()
        assert page.locator('#dedicated-login-cancel').is_visible()
        assert page.locator('#browser-kv').is_hidden()
        page.evaluate("renderBrowser({profile_key:'alpha', backup_count:2})")
        assert page.is_enabled('#prune-backups-button')
        page.evaluate('renderBrowser({}, {loading:true})')
        assert 'alpha' in page.locator('#browser-kv').text_content()
        assert page.is_disabled('#prune-backups-button')
        page.evaluate('renderBrowser({default_profile_exists:true, cookies_exists:true, session_validation:{valid:true}})')
        assert badge.inner_text() == 'Вход проверен ранее'
        assert page.locator('#dedicated-login-actions').is_hidden()
        page.evaluate('renderBrowser({}, {loading:true})')
        assert badge.inner_text() == 'Загрузка…'
        assert not page.locator('#browser-kv').text_content()
        page.evaluate('renderBrowser({}, {error:true})')
        assert badge.inner_text() == 'Ошибка загрузки'
        assert not any(method == 'POST' for method, *_ in calls)


def test_fresh_browser_details_override_stale_login_shortcut():
    with desktop_page() as (page, calls, diag):
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        diag['profile_login_confirmed'] = {'alpha': True, 'beta': True}
        page.evaluate('state.autoRefresh = false; refresh({full:true})')
        page.click('[data-view="browser"]')
        profile = {'profile_key': 'beta', 'default_profile_exists': True, 'cookies_exists': True,
                   'session_validation': {'valid': True}}
        page.route('**/api/browser-profile?*', lambda route: route.fulfill(json={'ok': True, 'data': profile}))
        page.select_option('#bot-profile', 'beta')
        page.wait_for_function("state.selectedBrowserProfile?.profile_key === 'beta'")
        shortcut = page.locator('#browser-next')
        assert shortcut.is_visible()
        for field in ('cookies_exists', 'default_profile_exists', 'session_validation'):
            previous = profile[field]
            profile[field] = {} if field == 'session_validation' else False
            page.evaluate('loadSelectedBrowserProfile()')
            assert shortcut.is_hidden(), field
            assert shortcut.get_attribute('data-profile') == ''
            profile[field] = previous
        page.evaluate('loadSelectedBrowserProfile()')
        assert shortcut.is_visible()
        assert not any(method == 'POST' for method, *_ in calls)


def test_narrow_window_keeps_manual_login_and_queued_profile_readable():
    with desktop_page() as (page, calls, diag):
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        name = 'МойДлинныйПрофиль' * 4
        diag['profiles']['items'][0]['label'] = name
        diag['worker_queue']['waiting'] = [{'profile': 'alpha', 'label': name, 'position': 1}]
        diag['browser_profile'].update(manual_login_pending=True, manual_login_revision='a' * 16)
        page.evaluate('refresh({full:true})')
        for width in (360, 420, 820):
            page.set_viewport_size({'width': width, 'height': 640})
            for theme in ('light', 'dark'):
                page.evaluate('theme => document.documentElement.dataset.theme = theme', theme)
                page.click('[data-view="browser"]')
                verify = page.locator('#dedicated-login-verify')
                verify.wait_for()
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                assert verify.evaluate('el => el.getBoundingClientRect().bottom <= innerHeight'), (width, theme)
                page.focus('#dedicated-login-open')
                page.keyboard.press('Tab')
                assert verify.evaluate('el => el.matches(":focus-visible")')
                page.keyboard.press('Tab')
                assert page.locator('#dedicated-login-cancel').evaluate('el => el.matches(":focus-visible")')

                page.click('[data-view="profiles"]')
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                page.focus('#profile-search')
                page.keyboard.press('Tab')
                profile = page.locator('[data-profile-select="alpha"]')
                assert profile.evaluate('el => el.matches(":focus-visible")')
                assert profile.locator('.profile-name').inner_text() == name
                assert profile.locator('.profile-login').evaluate("""el => {
                    const range = document.createRange();
                    range.selectNodeContents(el);
                    return range.getClientRects().length === 1;
                }"""), (width, theme)
        assert not any(method == 'POST' for method, *_ in calls)


@pytest.mark.parametrize('theme', ['light', 'dark'])
def test_small_window_shows_queued_login_and_rejected_check(theme):
    with desktop_page() as (page, calls, diag):
        page.set_default_timeout(4000)
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        page.evaluate('theme => applyTheme(theme)', theme)
        name = 'PROFILE_' * 6
        diag['profiles']['items'][0]['label'] = name
        queue = diag['worker_queue']
        browser = diag['browser_profile']
        pending = []
        page.route('**/api/browser-profile?profile_key=alpha*',
                   lambda route: route.fulfill(json={'ok': True, 'data': browser}))
        page.route('**/api/dedicated-login/verify', lambda route: pending.append(route))

        def in_view(selector):
            assert page.locator(selector).evaluate("""el => {
                const r = el.getBoundingClientRect();
                return r.height > 0 && r.left >= 0 && r.right <= innerWidth && r.top >= 0 && r.bottom <= innerHeight;
            }"""), selector

        for width, height in ((640, 410), (360, 560)):
            page.set_viewport_size({'width': width, 'height': height})
            queue['error'] = 'Не удалось прочитать очередь. Обратитесь к администратору.'
            queue['awaiting_login'] = []
            browser.update(manual_login_pending=True, manual_login_revision='a' * 16)
            page.evaluate('refresh({full:true})')
            page.click('[data-view="profiles"]')
            in_view('#worker-queue-status.error')
            assert page.inner_text('#worker-queue-status') == queue['error']
            del queue['error']
            queue['awaiting_login'] = [{'profile': 'alpha', 'label': name, 'created_at': 1793556099}]
            page.evaluate('refresh({full:true})')
            assert 'Нужен вход' in page.inner_text('.queue-profile-link')
            in_view('.queue-profile-link')
            in_view('.worker-queue-actions button:first-child')
            page.click('.worker-queue-actions button:first-child')
            page.locator('#dedicated-login-verify').wait_for()
            page.eval_on_selector('#view-browser', 'el => Promise.all(el.getAnimations().map(a => a.finished))')
            for selector in ('#browser-auth-note', '#dedicated-login-verify', '#dedicated-login-cancel'):
                in_view(selector)

            for keep_open in (True, False):
                page.focus('#dedicated-login-verify')
                with page.expect_request('**/api/dedicated-login/verify'):
                    page.keyboard.press('Enter')
                assert page.is_disabled('#dedicated-login-verify')
                browser.update(manual_login_pending=keep_open, manual_login_revision='a' * 16 if keep_open else '')
                reason = ('Закройте окно Chrome и повторите проверку.' if keep_open else
                          'Проверка не подтвердила вход. Откройте TikTok и войдите ещё раз.')
                pending.pop().fulfill(status=409, json={'ok': False, 'error': reason})
                page.wait_for_selector('#dedicated-login-result.error')
                assert page.inner_text('#dedicated-login-result') == reason
                in_view('#dedicated-login-result')
                in_view('#dedicated-login-verify:focus' if keep_open else '#dedicated-login-open:focus')
        assert not any(method == 'POST' for method, *_ in calls)


def test_dedicated_login_buttons_follow_selected_profile():
    with desktop_page() as (page, _, diag):
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        page.click('[data-view="browser"]')
        pending = page.locator('#dedicated-login-actions')
        assert pending.is_hidden()

        requests = []

        def fake_login(route):
            requests.append(route.request.post_data_json)
            opened = route.request.url.endswith('/open')
            diag['browser_profile'].update(manual_login_pending=opened, manual_login_revision='a' * 16 if opened else '')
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
        assert requests == [{'bot_profile_key': 'alpha'}, {'bot_profile_key': 'alpha', 'revision': 'a' * 16}]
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
            route.fulfill(json={'ok': True, 'data': {'save_confirmed': True}})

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
        for view, control in [('browser', '#dedicated-login-open'), ('services', '#telegram-token')]:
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
