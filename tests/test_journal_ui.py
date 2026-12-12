"""Use the real log reader and HTML with disposable local log files."""
import subprocess
import sys
from urllib.parse import parse_qs, urlparse

import pytest
from test_desktop_profile_flow import WEB, desktop_page
from test_log_paths import setup_project, write_json

from app_shell.server import AppShellHandler


@pytest.fixture
def journal(tmp_path):
    adapter = setup_project(tmp_path, 'alpha')
    write_json(adapter.profiles_path, {'alpha': [], 'beta': [{'name': 'demo'}]})
    handler = object.__new__(AppShellHandler)
    handler.adapter = adapter
    replies = []
    handler._send_json = replies.append

    def read(query):
        handler._handle_get_logs(query)
        return replies.pop()['data']

    return adapter, read


@pytest.fixture
def window(monkeypatch):
    browsers = WEB.parents[1] / '.playwright-browsers'
    if not browsers.exists():
        pytest.skip('local Chromium not installed')
    monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(browsers))
    with desktop_page() as (page, calls, diag):
        page.set_default_timeout(4000)
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        yield page, calls, diag


def test_real_local_output_of_one_off_launch_is_visible_in_its_own_log(journal, monkeypatch):
    adapter, read = journal
    adapter.log_files()['worker_stdout'].write_text('only alpha', encoding='utf-8')

    def launch(**kwargs):
        # Only the temporary print("ok") script created by setup_project.
        assert kwargs['script_path'] == adapter.base_dir / 'tiktok_checker.py'
        with kwargs['stdout_path'].open('ab') as stdout:
            subprocess.run([sys.executable, '-B', str(kwargs['script_path'])],
                           stdout=stdout, check=True, **adapter._windows_subprocess_kwargs())

    monkeypatch.setattr(adapter, '_launch_python_process', launch)
    adapter.start_profile_worker('beta')
    result = read('name=worker_stdout&profile_key=beta')
    assert result['profile_key'] == 'beta'
    assert [item['text'] for item in result['lines']] == ['ok']
    assert read('name=worker_stdout')['lines'][0]['text'] == 'only alpha'
    assert adapter.get_control_state()['active_profile'] == 'alpha'
    assert adapter.worker_stdout_path.parent == adapter.base_dir / 'profiles/alpha/logs'
    for key in ('unknown', '', '..%2Falpha'):
        with pytest.raises(ValueError):
            read('profile_key=' + key)


def test_log_filters_match_line_severity(journal):
    adapter, read = journal
    adapter.log_files('beta')['log'].write_text(
        '[CRITICAL] failure\n[FATAL] failure\nTraceback (most recent call last)\n'
        '[INFO] success_count=0\n[INFO] success=False\n[INFO] ✅ Принято\n[WARNING] Пауза', encoding='utf-8')
    for mode, kinds in [('errors', ['error'] * 3), ('success', ['success']), ('warnings', ['warning']),
                        ('important', ['error'] * 3 + ['success', 'warning'])]:
        data = read('name=log&profile_key=beta&filter=' + mode)
        assert [line['kind'] for line in data['lines']] == kinds


def test_journal_shows_selected_profile_and_common_logs_separately(journal, window):
    adapter, read = journal
    page, calls, _ = window
    adapter.log_files('alpha')['worker_stdout'].write_text('only alpha', encoding='utf-8')
    adapter.log_files('beta')['worker_stdout'].write_text('first\nsecond beta', encoding='utf-8')
    (adapter.common_logs_dir / 'worker_scheduler.log').write_text('skip_cooldown', encoding='utf-8')
    page.route('**/api/logs?*', lambda r: r.fulfill(json={'ok': True, 'data': read(urlparse(r.request.url).query)}))
    page.select_option('#launch-profile', 'beta')
    page.click('#mode-toggle')
    page.click('.home-history [data-open-log-source]')
    page.wait_for_function("document.querySelector('#logs').innerText.includes('second beta')")
    assert page.locator('#log-profile').input_value() == 'beta'
    assert page.locator('.log-line').all_text_contents() == ['second beta', 'first']
    assert 'beta' in page.locator('#log-folder').get_attribute('data-open-path')
    page.select_option('#log-filter', 'errors')
    page.locator('#logs').get_by_text('Совпадений нет', exact=False).wait_for()
    page.select_option('#log-filter', 'all')
    page.select_option('#log-source', 'worker_scheduler')
    page.locator('#logs').get_by_text('skip_cooldown').wait_for()
    assert page.locator('#log-profile').is_disabled()
    assert 'profiles' not in page.locator('#log-folder').get_attribute('data-open-path')
    (adapter.common_logs_dir / 'worker_queue.log').write_text('queue event', encoding='utf-8')
    page.select_option('#log-source', 'worker_queue')
    page.locator('#logs').get_by_text('queue event').wait_for()
    page.select_option('#log-source', 'auth_debug')
    page.locator('#logs').get_by_text('ещё не создан', exact=False).wait_for()
    assert page.locator('[data-open-current-log]').is_disabled()
    page.select_option('#log-source', 'worker_stdout')
    page.locator('#logs').get_by_text('second beta').wait_for()
    assert page.locator('#launch-profile').input_value() == 'beta'
    assert not any(method == 'POST' for method, *_ in calls)
    for width in (420, 980, 1280):
        page.set_viewport_size({'width': width, 'height': 720})
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')


def test_stale_log_response_cannot_overwrite_new_profile(journal, window):
    adapter, read = journal
    page, _, _ = window
    pending = []
    for profile in ('alpha', 'beta'):
        adapter.log_files(profile)['worker_stdout'].write_text(profile, encoding='utf-8')

    def route(request):
        query = urlparse(request.request.url).query
        if parse_qs(query).get('profile_key') == ['beta']:
            pending.append(request)
        else:
            request.fulfill(json={'ok': True, 'data': read(query)})

    page.route('**/api/logs?*', route)
    page.click('#mode-toggle')
    page.click('[data-view="logs"]')
    page.locator('#logs').get_by_text('alpha').wait_for()
    with page.expect_request('**/api/logs?*profile_key=beta*'):
        page.select_option('#log-profile', 'beta')
    assert 'alpha' not in page.locator('#logs').inner_text()
    page.select_option('#log-profile', 'alpha')
    page.locator('#logs').get_by_text('alpha').wait_for()
    pending.pop().fulfill(json={'ok': True, 'data': read('profile_key=beta')})
    page.wait_for_load_state('networkidle')
    assert page.locator('#logs').inner_text() == 'alpha'
    assert page.locator('#log-profile').input_value() == 'alpha'


def test_first_open_from_performance_reads_only_that_source(journal, window):
    adapter, read = journal
    page, _, _ = window
    adapter.log_files()['app_shell_perf'].write_text('performance', encoding='utf-8')
    page.route('**/api/logs?*', lambda r: r.fulfill(json={'ok': True, 'data': read(urlparse(r.request.url).query)}))
    page.click('#mode-toggle')
    page.click('[data-view="diagnostics"]')
    page.click('#diagnostic-technical-summary > summary')
    page.click('[data-open-log-source="app_shell_perf"]')
    page.locator('#logs').get_by_text('performance').wait_for()
    assert page.locator('#log-source').input_value() == 'app_shell_perf'


def test_diagnostics_opens_the_selected_profile_app_log(journal, window):
    adapter, read = journal
    page, _, _ = window
    adapter.log_files('beta')['log'].write_text('app beta', encoding='utf-8')
    page.route('**/api/logs?*', lambda r: r.fulfill(json={'ok': True, 'data': read(urlparse(r.request.url).query)}))
    page.click('#mode-toggle')
    page.click('[data-view="diagnostics"]')
    page.locator('[data-check-key]').first.wait_for()
    page.evaluate("() => { state.diagnosticProfileKey = 'beta'; activateView('logs', 'log'); }")
    page.locator('#logs').get_by_text('app beta').wait_for()
    assert page.locator('#log-profile').input_value() == 'beta'
