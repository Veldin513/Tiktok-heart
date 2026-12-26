"""Exercise backup controls with synthetic profiles and a local-only HTTP endpoint."""
import pytest

from tests import BROWSERS
from tests.support.desktop import desktop_page

pytestmark = pytest.mark.skipif(not BROWSERS.exists(), reason='local Chromium not installed')


@pytest.fixture
def copies(monkeypatch):
    monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(BROWSERS))
    with desktop_page() as (page, calls, diag):
        page.set_default_timeout(5000)
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        page.evaluate('state.autoRefresh = false')
        sample = {'kind': 'auth', 'name': 'auth_backup_alpha_20261220_133055.zip', 'valid': True,
                  'encrypted': True, 'modified_at': 1797762655, 'size_bytes': 12348000, 'revision': '42.12348000'}
        profile = diag['browser_profile']
        profile.update(latest_auth_backups=[sample, dict(sample, name='older.zip', revision='41.12400', encrypted=False,
                                                          entry_count=84)], auth_backup_count=2, profile_key='alpha')
        page.route('**/api/browser-profile*', lambda route: route.fulfill(json={'ok': True, 'data': profile}))
        page.evaluate('refresh({full:true})')
        page.click('[data-view="browser"]')
        page.locator('details').filter(has=page.locator('#backup-list')).locator('summary').click()
        page.locator('.backup-check').first.wait_for()
        yield page, sample
        assert not any(method == 'POST' for method, *_ in calls)


@pytest.mark.parametrize(('width', 'theme'), [(1280, 'dark'), (720, 'light'), (420, 'dark')])
def test_restore_selection_and_result_stay_visible(copies, width, theme):
    page, sample = copies
    page.set_viewport_size({'width': width, 'height': 820})
    page.evaluate('theme => applyTheme(theme)', theme)
    first = page.locator('.backup-item').first
    assert 'Зашифрована' in first.inner_text() and 'файлов: 0' not in first.inner_text()
    assert first.evaluate('e => e.scrollWidth <= e.clientWidth + 1')
    first.locator('.backup-name').click()
    checkbox = first.locator('input')
    checkbox.focus()
    page.evaluate('refresh({full:true})')
    assert checkbox.is_checked() and checkbox.evaluate('e => document.activeElement === e')
    button = page.locator('#restore-selected-backup-button')
    page.locator('.backup-check').last.check()
    assert button.is_disabled()
    page.locator('.backup-check').last.uncheck()
    requests = []
    page.route('**/api/restore-auth-backup', lambda route: requests.append(route))
    button.click()
    assert sample['name'] in page.inner_text('#confirm-message')
    page.keyboard.press('Escape')
    page.locator('#confirm-dialog').wait_for(state='hidden')
    assert not requests
    button.click()
    with page.expect_request('**/api/restore-auth-backup'):
        page.click('#confirm-accept')
    page.evaluate('refresh({full:true})')
    assert button.is_disabled() and checkbox.is_disabled()
    assert page.locator('#delete-selected-backups-button').is_disabled()
    request, = requests
    assert request.request.post_data_json == {'name': sample['name'], 'revision': sample['revision'],
                                              'bot_profile_key': 'alpha', 'include_global': False}
    request.fulfill(json={'ok': True, 'data': {'preserved_count': 3, 'browser_restored': True}})
    page.locator('#auth-backup-result').get_by_text('Проверьте вход', exact=False).wait_for()
    assert 'сохранены' in page.inner_text('#auth-backup-result')
    assert not checkbox.is_checked() and button.is_disabled()


@pytest.mark.parametrize('action', ['restore-selected-backup', 'delete-selected-backups'])
def test_refresh_during_confirmation_cancels_changed_file(copies, action):
    page, sample = copies
    page.locator('.backup-check').first.check()
    page.click(f'#{action}-button')
    sample['revision'] = '57.12348000'
    page.evaluate('refresh({full:true})')
    page.click('#confirm-accept')
    page.get_by_text('Копия изменилась.', exact=False).first.wait_for()
    assert not page.locator('.backup-check').first.is_checked()


@pytest.mark.parametrize(('action', 'endpoint'), [
    ('delete-selected-backups', 'delete-backups'), ('prune-backups', 'prune-browser-backups'),
])
def test_refresh_cannot_reenable_backup_commands_while_deleting(copies, action, endpoint):
    page, _ = copies
    pending = []
    route = '**/api/' + endpoint
    page.route(route, lambda request: pending.append(request))
    page.locator('.backup-check').first.check()
    button = page.locator(f'#{action}-button')
    button.click()
    with page.expect_request(route):
        page.click('#confirm-accept')
    page.evaluate('refresh({full:true})')
    for selector in ('#delete-selected-backups-button', '#restore-selected-backup-button',
                     '#prune-backups-button', '.backup-check'):
        assert page.locator(selector).first.is_disabled(), selector
    assert button.get_attribute('aria-busy') == 'true'
    request, = pending
    assert request.request.post_data_json['bot_profile_key'] == 'alpha'
    request.fulfill(status=409, json={'ok': False, 'error': 'Данные изменились'})
    page.wait_for_function('!document.querySelector("#delete-selected-backups-button").disabled')
    assert button.is_enabled()
    assert page.locator('.backup-check').first.is_checked()
    assert page.is_enabled('#restore-selected-backup-button')


def test_restore_from_window_through_local_server(tmp_path, monkeypatch):
    import json
    import threading
    from http.server import ThreadingHTTPServer

    from playwright.sync_api import expect, sync_playwright

    from app_shell.server import AppShellHandler
    from yara_app.project_adapter import ProjectAdapter, WorkerStatus
    from yara_app.ttbot.models import safe_name_key

    monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(BROWSERS))
    adapter = ProjectAdapter(tmp_path)
    adapter.ensure_runtime_files()
    monkeypatch.setattr(adapter, 'get_worker_schedule_status_cached', lambda **_kw: {'enabled': False})
    monkeypatch.setattr(adapter, 'get_worker_schedule_status', lambda: {'enabled': False})
    monkeypatch.setattr(adapter, 'get_worker_status', lambda: WorkerStatus(running=False, pid=None))
    monkeypatch.setattr(adapter, 'get_telegram_bot_status', lambda: WorkerStatus(running=False, pid=None))
    monkeypatch.setattr(adapter, 'list_google_chrome_profiles', lambda: [])
    monkeypatch.setattr('yara_app.project_adapter.chrome_profile_running', lambda _: False)
    monkeypatch.setattr(AppShellHandler, 'adapter', adapter)
    adapter.add_target('default', 'Alice', '@alice')
    root = adapter._bot_profile_root('default')
    login = root / 'browser/user_data/Local State'
    login.parent.mkdir(parents=True, exist_ok=True)
    login.write_text('snapshot')
    guard = root / 'state/target_send_guards' / (safe_name_key('Alice') + '.json')
    guard.parent.mkdir(parents=True, exist_ok=True)
    guard.write_text(json.dumps({'status': 'sent', 'sent_at': 1000}))
    adapter.create_auth_backup('default')
    login.write_text('current')
    guard.write_text(json.dumps({'status': 'unconfirmed'}))
    AppShellHandler._clear_diagnostics_cache()
    server = ThreadingHTTPServer(('127.0.0.1', 0), AppShellHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f'http://127.0.0.1:{server.server_port}'
    posts, errors = [], []

    def route(request):
        url = request.request.url
        if not url.startswith(base + '/'):
            errors.append('Unexpected external request')
            return request.abort()
        if request.request.method == 'POST':
            posts.append(url)
            if url != base + '/api/restore-auth-backup':
                return request.abort()
        return request.continue_()

    try:
        with sync_playwright() as runtime:
            browser = runtime.chromium.launch(headless=True)
            page = browser.new_page(viewport={'width': 940, 'height': 820}, reduced_motion='reduce')
            page.set_default_timeout(6000)
            page.on('pageerror', lambda e: errors.append(str(e)))
            page.route('**/*', route)
            page.goto(base + '/')
            page.locator('#bot-profile option[value="default"]').wait_for(state='attached')
            page.click('[data-view="browser"]')
            page.locator('details').filter(has=page.locator('#backup-list')).locator('summary').click()
            page.locator('.backup-check').first.check()
            page.click('#restore-selected-backup-button')
            page.click('#confirm-accept')
            expect(page.locator('#auth-backup-result')).to_contain_text('Проверьте вход')
            expect(page.locator('#auth-backup-result')).to_contain_text('сохранены')
            expect(page.locator('.backup-check')).to_have_count(2)
            assert login.read_text() == 'snapshot'
            assert adapter.get_target_state('Alice', 'default')['delivery_unconfirmed']
            assert posts == [base + '/api/restore-auth-backup'] and not errors
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        AppShellHandler._clear_diagnostics_cache()


def test_data_only_copy_is_not_offered_as_a_login(copies):
    page, sample = copies
    sample.update(has_browser=False, encrypted=False, entry_count=3)
    page.evaluate('refresh({full:true})')
    page.get_by_text('Данные без входа', exact=False).click()
    page.get_by_role('button', name='Восстановить данные', exact=True).click()
    assert 'нет входа в TikTok' in page.inner_text('#confirm-message')
    page.keyboard.press('Escape')
