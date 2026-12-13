"""Use the real log reader and HTML with disposable local log files."""
import os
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


def test_source_can_be_changed_after_first_read_failed(journal, window):
    adapter, read = journal
    page, _, _ = window
    adapter.log_files('alpha')['log'].write_text('fallback event', encoding='utf-8')
    def handle(route):
        query = urlparse(route.request.url).query
        if parse_qs(query)['name'] == ['worker_stdout']:
            route.fulfill(status=500, json={'ok': False, 'error': 'Ошибка чтения'})
        else:
            route.fulfill(json={'ok': True, 'data': read(query)})
    page.route('**/api/logs?*', handle)
    page.click('#mode-toggle')
    page.click('[data-view="logs"]')
    page.locator('#logs').get_by_text('Ошибка чтения').wait_for()
    options = page.locator('#log-source option').evaluate_all(
        'opts => opts.map(o => ({value:o.value,label:o.text,profile:o.dataset.profile==="true"}))')
    assert options == read('name=log&profile_key=alpha')['options']
    page.select_option('#log-source', 'log')
    page.locator('#logs').get_by_text('fallback event').wait_for()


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


def test_automatic_source_keeps_scroll_and_search_until_reset(journal, window):
    adapter, read = journal
    page, _, _ = window
    files = adapter.log_files('alpha')
    files['log'].write_text('\n'.join(f'[ERROR] event {i}' for i in range(130)), encoding='utf-8')
    page.route('**/api/logs?*', lambda r: r.fulfill(json={'ok': True, 'data': read(urlparse(r.request.url).query)}))
    page.click('#mode-toggle')
    page.click('[data-view="logs"]')
    page.locator('#logs').get_by_text('[ERROR] event 129', exact=True).wait_for()
    assert page.input_value('#log-source') == 'log'
    page.eval_on_selector('#logs', 'el => el.scrollTop = 350')
    page.evaluate('loadLogs()')
    assert page.eval_on_selector('#logs', 'el => el.scrollTop') == 350
    files['worker_stdout'].write_text('fresh run', encoding='utf-8')
    os.utime(files['log'], (100, 100))
    page.fill('#log-search', 'event 129')
    page.wait_for_function('document.querySelector("#logs-meta").textContent.includes("1 из 130")')
    assert page.input_value('#log-source') == 'log'
    page.select_option('#log-filter', 'errors')
    page.fill('#log-search', '')
    page.wait_for_function('document.querySelector("#logs-meta").textContent.includes("130 из 130")')
    assert page.input_value('#log-source') == 'log'
    page.click('#log-reset')
    page.locator('#logs').get_by_text('fresh run').wait_for()
    assert page.input_value('#log-source') == 'worker_stdout'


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


def test_large_log_uses_newest_complete_utf8_lines_and_reports_filter_counts(journal):
    adapter, read = journal
    log = adapter.log_files('beta')['log']
    content = ['old ' + 'ы' * 1800] * 700 + [f'{idx} [ERROR] Ошибка' for idx in range(45)]
    content += ['[INFO] skipped', '[WARNING] Ошибка доступа', '[INFO] событие', '[INFO] ✅ Принято']
    log.write_bytes('\r\n'.join(content).encode('utf-8-sig'))
    data = read('name=log&profile_key=beta&lines=40')
    assert [entry['text'] for entry in data['lines']] == content[-40:]
    assert not data['truncated'] and data['modified_at'] == log.stat().st_mtime
    filtered = read('name=log&profile_key=beta&lines=40&filter=errors&search=Ошибка')
    assert filtered['counts']['all'] == 37
    assert filtered['counts']['errors'] == filtered['shown']
    assert not filtered['counts']['success']
    with pytest.raises(ValueError):
        read('name=bad-source')


def test_latest_run_opens_real_events_and_manual_source_stays_selected(journal, window):
    adapter, read = journal
    page, calls, diag = window
    adapter.log_files('beta')['log'].write_text('[ERROR] first\n[WARNING] second', encoding='utf-8')
    diag['state']['last_run_profile'] = 'beta'
    page.evaluate('refresh()')
    page.route('**/api/logs?*', lambda r: r.fulfill(json={'ok': True, 'data': read(urlparse(r.request.url).query)}))
    page.click('#mode-toggle')
    page.click('[data-view="logs"]')
    page.click('#log-latest')
    page.locator('#logs').get_by_text('first', exact=False).wait_for()
    assert page.input_value('#log-source') == 'log'
    page.select_option('#log-source', 'worker_stdout')
    page.locator('#logs').get_by_text('ещё не создан', exact=False).wait_for()
    page.click('#log-alternate')
    page.locator('#logs').get_by_text('first', exact=False).wait_for()
    assert page.input_value('#log-source') == 'log'
    assert page.input_value('#log-profile') == 'beta'
    assert page.input_value('#launch-profile') == 'alpha'
    assert 'Запись в файл' in page.inner_text('#logs-meta')
    assert 'Ошибки (1)' in page.inner_text('#log-filter')
    page.fill('#log-search', 'nothing')
    page.locator('#logs').get_by_text('Совпадений нет', exact=False).wait_for()
    page.click('#log-reset')
    page.locator('#logs').get_by_text('second', exact=False).wait_for()
    assert page.input_value('#log-search') == ''
    assert not any(method == 'POST' for method, *_ in calls)


def test_newest_profile_output_ignores_stale_or_blank_files(journal):
    adapter, read = journal
    files = adapter.log_files('beta')
    stdout = files['worker_stdout']
    stdout.write_text('stale output', encoding='utf-8')
    os.utime(stdout, (100, 100))
    files['log'].write_text('fresh events', encoding='utf-8')
    query = 'name=worker_stdout&profile_key=beta'
    assert read(query)['lines'][0]['text'] == 'stale output'
    result = read(query + '&newest=1')
    assert result['name'] == 'log' and result['lines'][0]['text'] == 'fresh events'
    stdout.write_text(' \n\t\n', encoding='utf-8')
    assert read(query + '&newest=1')['name'] == 'log'
    stdout.write_text('new run', encoding='utf-8')
    os.utime(files['log'], (100, 100))
    assert read('name=log&profile_key=beta&newest=1')['lines'][0]['text'] == 'new run'
    assert read('name=auth_debug&profile_key=beta&newest=1')['name'] == 'auth_debug'


def test_open_from_browser_preserves_its_profile(journal, window):
    adapter, read = journal
    page, _, _ = window
    adapter.log_files('beta')['worker_stdout'].write_text('beta worker', encoding='utf-8')
    page.route('**/api/logs?*', lambda r: r.fulfill(json={'ok': True, 'data': read(urlparse(r.request.url).query)}))
    page.click('#mode-toggle')
    page.click('[data-view="browser"]')
    page.select_option('#bot-profile', 'beta')
    page.keyboard.press('Control+8')
    page.locator('#logs').get_by_text('beta worker').wait_for()
    assert page.input_value('#log-profile') == 'beta'
    assert page.input_value('#launch-profile') == 'alpha'


def test_worker_exit_refreshes_visible_log_once_without_polling(journal, window):
    adapter, read = journal
    page, _, diag = window
    output = adapter.log_files('beta')['worker_stdout']
    output.write_text('before', encoding='utf-8')
    requests, pending = [], []

    def logs(route):
        query = urlparse(route.request.url).query
        requests.append(query)
        route.fulfill(json={'ok': True, 'data': read(query)})

    page.route('**/api/logs?*', logs)
    page.route('**/api/worker-exit?*', lambda route: pending.append(route))
    page.evaluate('state.autoRefresh = false')
    page.select_option('#launch-profile', 'beta')
    diag['worker_queue']['current'] = {'profile': 'beta', 'pid': 321, 'started_at': 13.5}
    page.evaluate('refresh()')
    page.click('#mode-toggle')
    page.click('[data-view="logs"]')
    page.locator('#logs').get_by_text('before').wait_for()
    assert len(pending) == 1
    initial = len(requests)
    diag['worker_queue']['current'] = None
    output.write_text('before\nafter skip', encoding='utf-8')
    pending.pop().fulfill(json={'ok': True, 'data': {'changed': True}})
    page.locator('#logs').get_by_text('after skip').wait_for()
    page.wait_for_function('!state.refreshInFlight')
    assert len(requests) == initial + 1 and not pending
    assert page.input_value('#log-profile') == 'beta'


def test_log_pages_remain_stable_on_append_but_reset_on_replace_or_profile_switch(journal):
    adapter, read = journal
    path = adapter.log_files('alpha')['log']
    content = [f'Событие {i} ' + 'ы' * 860 for i in range(89)]
    raw = '\r\n\r\n'.join(content).encode('utf-8-sig')
    path.write_bytes(raw)
    query = 'name=log&lines=40&profile_key=alpha'
    page = read(query)
    assert [row['text'] for row in page['lines']] == content[-40:]
    assert page['older'] and not page['reset']
    with path.open('ab') as stream:
        stream.write(b'\r\nextra\n')
    mid = read(query + '&before=' + page['older'])
    assert [row['text'] for row in mid['lines']] == content[-80:-40]
    assert not mid['reset']
    oldest = read(query + '&before=' + mid['older'])
    assert [row['text'] for row in oldest['lines']] == content[:-80]
    assert not oldest['older']
    adapter.log_files('beta')['log'].write_bytes(raw)
    assert read(query.replace('alpha', 'beta') + '&before=' + page['older'])['reset']
    replacement = path.with_suffix('.next')
    replacement.write_bytes(raw + b'\nnew file')
    replacement.replace(path)
    changed = read(query + '&before=' + page['older'])
    assert changed['reset'] and changed['lines'][-1]['text'] == 'new file'
    path.write_bytes(b'changed')
    assert read(query + '&before=9999-invalid')['reset']


@pytest.mark.parametrize('budget', [18, 19, 20, 33, 64])
def test_byte_budget_does_not_drop_whole_records_or_split_utf8(journal, monkeypatch, budget):
    adapter, read = journal
    monkeypatch.setattr('app_shell.server.LOG_PAGE_BYTES', budget)
    rows = [f'{index} привет' for index in range(20)]
    adapter.log_files('alpha')['log'].write_bytes(('\r\n'.join(rows) + '\r\n').encode())
    query = 'name=log&profile_key=alpha'
    found = []
    before = ''
    for _ in range(24):
        page = read(query + '&before=' + before)
        assert not page['truncated'] and not page['reset']
        found = [row['text'] for row in page['lines']] + found
        before = page['older']
        if not before:
            break
    assert found == rows


def test_http_debug_output_omits_search_text(monkeypatch, capsys):
    handler = object.__new__(AppShellHandler)
    handler.path = '/api/logs?search=not-for-debug-output'
    handler.client_address = ('127.0.0.1', 12345)
    monkeypatch.setenv('APP_SHELL_HTTP_LOG', '1')
    handler.log_message('%s', handler.path)
    output = capsys.readouterr().out
    assert '/api/logs' in output
    assert 'not-for-debug-output' not in output


def test_mask_before_counting_and_never_render_part_of_oversized_entry(journal, monkeypatch):
    adapter, read = journal
    log = adapter.log_files('alpha')['log']
    log.write_bytes(b'[INFO] sessionid=fakeprivatevalue\n[INFO] password=fakeprivatevalue\n'
                    b'[INFO] Authorization: Bearer fakeprivatevalue\n')
    query = 'name=log&profile_key=alpha'
    assert 'fakeprivatevalue' not in str(read(query))
    result = read(query + '&search=fakeprivatevalue')
    assert result['shown'] == result['counts']['all'] == 0
    assert 'fakeprivatevalue' not in str(result)
    monkeypatch.setattr('app_shell.server.LOG_PAGE_BYTES', 50)
    log.write_bytes(b'first\nsessionid=' + b'fakeprivatevalue' * 8 + b'\nlast\n')
    before = ''
    rows, skipped = [], False
    for _ in range(8):
        part = read(query + '&before=' + before)
        rows = [row['text'] for row in part['lines']] + rows
        skipped |= part['truncated']
        before = part['older']
        if not before:
            break
    assert skipped and rows == ['first', 'last']


@pytest.mark.parametrize(('theme', 'width'), [('dark', 420), ('light', 980), ('dark', 1280)])
def test_install_log_navigation_and_context(journal, window, theme, width):
    adapter, read = journal
    page, calls, _ = window
    install = adapter.log_files()['installation']
    assert install == adapter.base_dir / 'logs/install.log'
    install.write_bytes(('\r\n'.join(f'Шаг {i}' for i in range(101)) + '\r\n').encode('utf-8-sig'))
    page.route('**/api/logs?*', lambda r: r.fulfill(json={'ok': True, 'data': read(urlparse(r.request.url).query)}))
    page.evaluate('theme => { state.autoRefresh = false; applyTheme(theme); applyUiMode("advanced"); }', theme)
    page.set_viewport_size({'width': width, 'height': 820})
    page.click('[data-view="logs"]')
    page.select_option('#log-source', 'installation')
    page.fill('#log-lines', '40')
    page.press('#log-lines', 'Tab')
    page.wait_for_selector('#log-older:enabled')
    assert page.is_disabled('#log-profile')
    assert page.locator('.log-line').first.inner_text() == 'Шаг 100'
    page.fill('#log-search', 'Шаг 55')
    page.locator('#logs').get_by_text('Совпадений нет', exact=False).wait_for()
    page.click('#log-older')
    page.locator('.log-line').get_by_text('Шаг 55', exact=True).wait_for()
    assert page.inner_text('.log-line mark') == 'Шаг 55'
    page.click('#log-reset')
    page.locator('.log-line').first.get_by_text('Шаг 60', exact=True).wait_for()
    with install.open('ab') as stream:
        stream.write(b'\r\nnew\n')
    page.evaluate('loadLogs()')
    assert page.locator('.log-line').first.inner_text() == 'Шаг 60'
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    page.click('#log-older')
    page.locator('#log-page').get_by_text('Страница 3').wait_for()
    assert page.is_disabled('#log-older')
    page.click('#log-newer')
    page.locator('#log-page').get_by_text('Страница 2').wait_for()
    page.click('#log-newest')
    page.locator('.log-line').first.get_by_text('new').wait_for()
    page.click('#log-older')
    page.locator('#log-page').get_by_text('Страница 2').wait_for()
    page.select_option('#log-source', 'auth_debug')
    page.locator('#logs').get_by_text('TikTok', exact=False).wait_for()
    assert page.is_hidden('.log-pages')
    assert page.input_value('#log-profile') == 'alpha'
    assert not any(method == 'POST' for method, *_ in calls)


def test_refresh_preserves_first_visible_row_even_when_page_size_stays_constant(journal, window):
    adapter, read = journal
    page, _, _ = window
    page.evaluate('state.autoRefresh = false')
    log = adapter.log_files('alpha')['log']
    log.write_bytes(('\n'.join(f'[INFO] "row" {i}' for i in range(250)) + '\n').encode())
    page.route('**/api/logs?*', lambda r: r.fulfill(json={'ok': True, 'data': read(urlparse(r.request.url).query)}))
    page.evaluate('applyUiMode("advanced");activateView("logs", "log")')
    page.wait_for_selector('.log-line')
    page.eval_on_selector('#logs', 'el => el.scrollTop = 350')
    top = 'el => [...el.children].find(n => n.getBoundingClientRect().bottom > el.getBoundingClientRect().top + 1).textContent'
    anchor = page.eval_on_selector('#logs', top)
    with log.open('ab') as stream:
        stream.write(b'[INFO] "row" 250\n[INFO] "row" 251\n')
    page.evaluate('loadLogs()')
    assert page.locator('.log-line').first.inner_text() == '[INFO] "row" 251'
    assert page.eval_on_selector('#logs', top) == anchor
    same = page.locator('.log-line').first.element_handle()
    page.evaluate('loadLogs()')
    assert same.evaluate('el => el.isConnected')
