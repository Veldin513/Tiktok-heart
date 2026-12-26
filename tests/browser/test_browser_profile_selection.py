"""Profile selection in the browser pane uses synthetic Chromium responses only."""
from types import SimpleNamespace

import pytest

from app_shell.server import AppShellHandler
from tests import BROWSERS
from tests.support.desktop import desktop_page


@pytest.fixture
def browser_page(monkeypatch):
    if not BROWSERS.exists():
        pytest.skip('local Chromium not installed')
    monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(BROWSERS))
    with desktop_page() as (page, calls, diag):
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        page.click('[data-view="browser"]')
        yield page, calls, diag


def test_last_browser_request_wins_and_failed_reload_cannot_display_active_profile(browser_page):
    page, _calls, _diag = browser_page
    page.evaluate("""() => {
        const request = api;
        window.pending = [];
        api = (path, options) => path.startsWith('/api/browser-profile?')
            ? new Promise((resolve, reject) => pending.push({resolve, reject}))
            : request(path, options);
    }""")
    page.select_option('#bot-profile', 'beta')
    assert not page.locator('#browser-kv').text_content()
    page.select_option('#bot-profile', 'alpha')
    page.evaluate("pending[1].resolve({profile_key: 'alpha'})")
    page.wait_for_function("state.selectedBrowserProfile?.profile_key === 'alpha'")
    page.evaluate("pending[0].resolve({profile_key: 'beta'})")
    assert page.evaluate('state.selectedBrowserProfile.profile_key') == 'alpha'
    page.select_option('#bot-profile', 'beta')
    page.evaluate("pending[2].resolve({profile_key: 'beta', backup_count: 3})")
    page.wait_for_function("state.selectedBrowserProfile?.profile_key === 'beta'")
    displayed = page.locator('#browser-kv').text_content()
    assert 'beta' in displayed and 'alpha' not in displayed
    page.evaluate('refresh({full:true})')
    assert page.locator('#prune-backups-button').is_disabled()
    page.evaluate('activateView("logs"); activateView("browser")')
    assert page.evaluate('pending.length') == 4
    assert page.locator('#browser-kv').text_content() == displayed
    page.evaluate("pending[3].reject(new Error('Ошибка чтения'))")
    page.wait_for_function("document.querySelector('#toast').textContent === 'Ошибка чтения'")
    assert page.evaluate('state.selectedBrowserProfile') is None
    assert not page.locator('#browser-kv').text_content()


def test_failed_browser_read_retries_only_on_return_and_once_from_diagnostics(browser_page):
    page, _, diag = browser_page
    page.set_default_timeout(3000)
    page.evaluate("""() => {
        const request = api;
        window.reads = 0;
        api = (path, options) => path === '/api/browser-profile?profile_key=beta'
            ? ++reads < 3 ? Promise.reject(new Error('Ошибка чтения')) : Promise.resolve({profile_key:'beta'})
            : request(path, options);
    }""")
    page.select_option('#bot-profile', 'beta')
    page.click('[data-view="browser"]')
    assert page.evaluate('reads') == 1
    page.click('[data-view="logs"]')
    page.click('[data-view="browser"]')
    assert page.evaluate('reads') == 2
    report = {'profile_key': 'beta', 'profiles': diag['profiles']['items'],
              'checks': [{'key': 'browser', 'status': 'warning', 'action': 'browser'}]}
    page.route('**/api/checks?**', lambda r: r.fulfill(json={'ok': True, 'data': report}))
    page.click('[data-view="diagnostics"]')
    page.click('[data-check-action="browser"]')
    page.wait_for_function("state.selectedBrowserProfile?.profile_key === 'beta'")
    page.click('[data-view="logs"]')
    page.click('[data-view="browser"]')
    assert page.evaluate('reads') == 3


def test_missing_chrome_source_never_defaults_to_another_profile(browser_page):
    page, calls, diag = browser_page
    diag['chrome_profiles'] = {'items': [{'id': 'Default'}, {'id': 'Profile 1'}]}
    page.evaluate('refresh({full:true})')
    page.select_option('#chrome-profile', 'Profile 1', force=True)
    page.locator('#import-button').evaluate('button => button.click()')
    page.locator('#confirm-dialog').wait_for()
    diag['chrome_profiles']['items'].pop()
    page.evaluate('refresh({full:true})')
    page.click('#confirm-accept')
    page.wait_for_function("!document.querySelector('#confirm-dialog').dataset.confirming")
    page.evaluate('refresh({full:true})')
    assert not any(path == '/api/import-chrome' for _, path, _ in calls)
    assert page.input_value('#chrome-profile') == ''
    assert page.is_disabled('#chrome-profile option:checked')


def test_deleted_browser_profile_cannot_change_target_of_pending_action(browser_page):
    page, calls, diag = browser_page
    page.select_option('#bot-profile', 'beta')
    page.wait_for_function("state.selectedBrowserProfile?.profile_key === 'beta'")
    with page.expect_request('**/api/open-path'):
        page.locator('#view-browser [data-open-kind="browser_profile"]').evaluate('button => button.click()')
    assert ('POST', '/api/open-path', {'kind': 'browser_profile', 'bot_profile_key': 'beta'}) in calls
    page.locator('#compact-browser-button').evaluate('button => button.click()')
    page.locator('#confirm-dialog').wait_for()
    diag['profiles']['items'].pop()
    diag['profiles']['total'] = 1
    page.evaluate('refresh({full:true})')
    page.click('#confirm-accept')
    page.wait_for_function("!document.querySelector('#confirm-dialog').dataset.confirming")
    page.evaluate('refresh({full:true})')
    assert page.locator('#bot-profile').input_value() == ''
    assert page.locator('#auth-backup-button').is_disabled()
    assert page.locator('#dedicated-login-open').is_disabled()
    assert not any(path == '/api/compact-browser' for _, path, _ in calls)
    page.select_option('#bot-profile', 'alpha')
    assert page.locator('#auth-backup-button').is_enabled()


def test_last_backup_of_each_kind_is_preserved_and_delayed_login_stays_with_its_profile(browser_page):
    page, _calls, diag = browser_page
    diag['browser_profile'].update(backup_count=1, auth_backup_count=1)
    page.evaluate('refresh({full:true})')
    assert page.locator('#prune-backups-button').is_disabled()
    diag['browser_profile']['auth_backup_count'] = 2
    page.evaluate('refresh({full:true})')
    assert page.locator('#prune-backups-button').is_enabled()
    page.evaluate("""() => {
        const request = api;
        api = (path, options) => path === '/api/dedicated-login/open'
            ? new Promise(resolve => { window.completeLogin = resolve; })
            : request(path, options);
    }""")
    page.locator('#dedicated-login-open').evaluate('button => button.click()')
    page.select_option('#bot-profile', 'beta')
    page.evaluate('completeLogin({})')
    assert not page.locator('#dedicated-login-result').text_content()
    assert page.locator('#bot-profile').input_value() == 'beta'


def test_dedicated_login_remains_busy_on_return_to_profile(browser_page):
    page, _, _ = browser_page
    page.evaluate("""() => {
        const request = api;
        window.starts = 0;
        api = (path, options) => path === '/api/dedicated-login/open'
            ? new Promise(resolve => { window.completeLogin = resolve; window.starts++; })
            : request(path, options);
    }""")
    open_login = page.locator('#dedicated-login-open')
    open_login.click()
    page.select_option('#bot-profile', 'beta')
    assert open_login.is_enabled()
    assert not page.inner_text('#dedicated-login-result')
    page.select_option('#bot-profile', 'alpha')
    open_login.evaluate('button => button.click()')
    assert page.evaluate('starts') == 1
    assert open_login.is_disabled()
    assert page.locator('[data-login-method]').first.is_disabled()
    assert 'Открываем' in page.inner_text('#dedicated-login-result')
    page.evaluate('completeLogin({})')
    page.wait_for_function('!document.querySelector("#dedicated-login-open").disabled', timeout=4000)
    assert page.locator('[data-login-method]').first.is_enabled()


def test_manual_login_tracks_live_attempt_and_reloads_after_rejection(browser_page):
    page, _, diag = browser_page
    page.set_default_timeout(3500)
    browser = diag['browser_profile']
    browser.update(manual_login_pending=True, manual_login_revision='a' * 16)
    page.evaluate('refresh({full:true})')
    browser['manual_login_revision'] = 'b' * 16
    page.evaluate('refresh()')
    page.wait_for_function("state.selectedBrowserProfile?.manual_login_revision === 'b'.repeat(16)")
    requests = []

    def reject(route):
        requests.append(route.request.post_data_json)
        browser['manual_login_revision'] = 'c' * 16
        route.fulfill(status=409, json={'ok': False, 'error': 'Начата другая попытка входа.'})

    page.route('**/api/browser-profile?profile_key=alpha*', lambda route: route.fulfill(json={'ok': True, 'data': browser}))
    page.route('**/api/dedicated-login/verify', reject)
    page.click('#dedicated-login-verify')
    page.wait_for_function("state.selectedBrowserProfile?.manual_login_revision === 'c'.repeat(16)")
    assert requests == [{'bot_profile_key': 'alpha', 'revision': 'b' * 16}]
    assert page.inner_text('#dedicated-login-result') == 'Начата другая попытка входа.'

    pending = []
    page.route('**/api/dedicated-login/cancel', lambda route: pending.append(route))
    with page.expect_request('**/api/dedicated-login/cancel') as cancel:
        page.click('#dedicated-login-cancel')
    assert cancel.value.post_data_json == {'bot_profile_key': 'alpha', 'revision': 'c' * 16}
    page.select_option('#bot-profile', 'beta')
    pending[0].fulfill(status=409, json={'ok': False, 'error': 'Вход уже завершён.'})
    page.wait_for_function("!state.dedicatedLoginPending.size && state.selectedBrowserProfile?.profile_key === 'beta'")
    assert page.locator('#dedicated-login-actions').is_hidden()
    assert not page.inner_text('#dedicated-login-result')


def test_manual_login_without_revision_requires_refresh(browser_page):
    page, calls, diag = browser_page
    diag['browser_profile']['manual_login_pending'] = True
    page.evaluate('refresh({full:true})')
    assert page.locator('#dedicated-login-verify').is_disabled()
    assert page.locator('#dedicated-login-cancel').is_disabled()
    assert 'Обновите' in page.inner_text('#browser-auth-note')
    assert not any(method == 'POST' for method, *_ in calls)


def test_rejected_login_does_not_move_reader_away_from_profile_selection(browser_page):
    page, _, _ = browser_page
    page.set_viewport_size({'width': 640, 'height': 410})
    pending = []
    page.route('**/api/dedicated-login/open', lambda route: pending.append(route))
    with page.expect_request('**/api/dedicated-login/open'):
        page.click('#dedicated-login-open')
    page.focus('#bot-profile')
    page.evaluate('window.scrollTo(0, 0)')
    pending[0].fulfill(status=409, json={'ok': False, 'error': 'Не удалось открыть окно Chrome.'})
    page.wait_for_selector('#dedicated-login-result.error', timeout=4000)
    assert page.evaluate('document.activeElement.id === "bot-profile" && window.scrollY === 0')


def test_browser_actions_require_existing_explicit_profile(tmp_path):
    handler = object.__new__(AppShellHandler)
    handler.adapter = SimpleNamespace(
        get_profiles=lambda: [SimpleNamespace(key='alpha'), SimpleNamespace(key='beta')],
        browser_profile_summary=lambda key: {'user_data_dir': str(tmp_path / key)},
        delete_selected_backups=lambda **kw: pytest.fail('must not delete backups of the scheduled profile'),
    )
    assert handler._resolve_project_path({'kind': 'browser_profile', 'bot_profile_key': 'beta'}) == tmp_path / 'beta'
    for key in ('', None, 'deleted', '  '):
        with pytest.raises(ValueError, match='профиль'):
            handler._dispatch_command("/api/delete-backups", {'bot_profile_key': key, 'items': []})
