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
    adapter.log_files('alpha')['auth_debug'].write_text('fallback event', encoding='utf-8')
    def handle(route):
        query = urlparse(route.request.url).query
        if parse_qs(query)['name'] == ['log']:
            route.fulfill(status=500, json={'ok': False, 'error': 'Ошибка чтения'})
        else:
            route.fulfill(json={'ok': True, 'data': read(query)})
    page.route('**/api/logs?*', handle)
    page.click('#mode-toggle')
    page.click('[data-view="logs"]')
    page.click('#tab-events')
    page.locator('#logs').get_by_text('Ошибка чтения').wait_for()
    options = page.locator('#log-source option').evaluate_all(
        'opts => opts.map(o => ({value:o.value,label:o.text,profile:o.dataset.profile==="true"}))')
    assert options == read('name=log&profile_key=alpha')['options']
    page.select_option('#log-source', 'auth_debug')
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
    page.click('#log-alternate')
    page.wait_for_function("document.querySelector('#logs').innerText.includes('second beta')")
    assert page.locator('#log-profile').input_value() == 'beta'
    assert page.locator('.log-line').all_text_contents() == ['first', 'second beta']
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
    page.select_option('#log-source', 'log')
    page.click('#log-alternate')
    page.locator('#logs').get_by_text('second beta').wait_for()
    assert page.locator('#launch-profile').input_value() == 'beta'
    assert not any(method == 'POST' for method, *_ in calls)
    for width in (420, 980, 1280):
        page.set_viewport_size({'width': width, 'height': 720})
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')


def test_events_keep_scroll_search_and_source_when_new_output_arrives(journal, window):
    adapter, read = journal
    page, _, _ = window
    files = adapter.log_files('alpha')
    files['log'].write_text('\n'.join(f'[ERROR] event {i}' for i in range(130)), encoding='utf-8')
    page.route('**/api/logs?*', lambda r: r.fulfill(json={'ok': True, 'data': read(urlparse(r.request.url).query)}))
    page.click('#mode-toggle')
    page.click('[data-view="logs"]')
    page.click('#tab-events')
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
    page.locator('#logs').get_by_text('[ERROR] event 129', exact=True).wait_for()
    assert page.input_value('#log-source') == 'log'
    page.click('#log-alternate')
    page.locator('#logs').get_by_text('fresh run').wait_for()
    assert 'Технические подробности' in page.inner_text('#log-events h2')


def test_stale_log_response_cannot_overwrite_new_profile(journal, window):
    adapter, read = journal
    page, _, _ = window
    pending = []
    for profile in ('alpha', 'beta'):
        adapter.log_files(profile)['log'].write_text(profile, encoding='utf-8')

    def route(request):
        query = urlparse(request.request.url).query
        if parse_qs(query).get('profile_key') == ['beta']:
            pending.append(request)
        else:
            request.fulfill(json={'ok': True, 'data': read(query)})

    page.route('**/api/logs?*', route)
    page.click('#mode-toggle')
    page.click('[data-view="logs"]')
    page.click('#tab-events')
    page.locator('#logs').get_by_text('alpha').wait_for()
    with page.expect_request('**/api/logs?*profile_key=beta*'):
        page.select_option('#log-profile', 'beta')
    assert 'alpha' not in page.locator('#logs').inner_text()
    page.select_option('#log-profile', 'alpha')
    page.locator('#logs').get_by_text('alpha').wait_for()
    pending.pop().fulfill(json={'ok': True, 'data': read('name=log&profile_key=beta')})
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
    page.click('#tab-events')
    page.click('#log-latest')
    page.locator('#logs').get_by_text('first', exact=False).wait_for()
    assert page.input_value('#log-source') == 'log'
    assert page.locator('#log-source option[value="worker_stdout"]').inner_text() == 'Технические'
    assert page.locator('#log-alternate').is_hidden()
    adapter.log_files('beta')['worker_stdout'].write_text(
        'Traceback (most recent call last):\n  File "test.py"\nRuntimeError: example', encoding='utf-8')
    page.click('#refresh-button')
    page.get_by_role('button', name='Посмотреть ошибку').click()
    page.locator('#logs').get_by_text('RuntimeError: example').wait_for()
    assert page.locator('.log-line').all_text_contents() == [
        'Traceback (most recent call last):', '  File "test.py"', 'RuntimeError: example']
    assert page.input_value('#log-profile') == 'beta'
    page.select_option('#log-filter', 'errors')
    page.wait_for_function('document.querySelectorAll(".log-line").length === 2')
    assert page.locator('.log-line.error').last.inner_text() == 'RuntimeError: example'
    page.get_by_role('button', name='К сводке').click()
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
    adapter.log_files('beta')['log'].write_text('beta worker', encoding='utf-8')
    page.route('**/api/logs?*', lambda r: r.fulfill(json={'ok': True, 'data': read(urlparse(r.request.url).query)}))
    page.click('#mode-toggle')
    page.click('[data-view="browser"]')
    page.select_option('#bot-profile', 'beta')
    page.keyboard.press('Control+8')
    page.click('#tab-events')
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
    page.click('#tab-events')
    page.click('#log-alternate')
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
    monkeypatch.setattr('yara_app.journal_reader.LOG_PAGE_BYTES', budget)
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
    monkeypatch.setattr('yara_app.journal_reader.LOG_PAGE_BYTES', 50)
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
    page.click('#tab-events')
    page.select_option('#log-source', 'installation')
    page.fill('#log-lines', '40')
    page.press('#log-lines', 'Tab')
    page.wait_for_function('document.querySelectorAll(".log-line").length === 40')
    assert page.locator('#log-older, #log-newer, .log-pages').count() == 0
    assert page.is_disabled('#log-profile')
    assert page.locator('.log-line').first.inner_text() == 'Шаг 100'
    page.fill('#log-search', 'Шаг 55')
    page.locator('#logs').get_by_text('Совпадений нет', exact=False).wait_for()
    page.focus('#logs')
    page.keyboard.press('PageDown')
    page.locator('.log-line').get_by_text('Шаг 55', exact=True).wait_for()
    assert page.inner_text('.log-line mark') == 'Шаг 55'
    page.click('#log-reset')
    page.wait_for_function('document.querySelectorAll(".log-line").length === 80')
    assert page.locator('.log-line').first.inner_text() == 'Шаг 100'
    with install.open('ab') as stream:
        stream.write(b'\r\nnew\n')
    page.eval_on_selector('#logs', 'box => box.scrollTop = box.scrollHeight')
    page.wait_for_function('document.querySelectorAll(".log-line").length === 101')
    assert page.locator('.log-line').all_text_contents() == [f'Шаг {i}' for i in range(100, -1, -1)]
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    page.click('#log-jump')
    page.locator('.log-line').first.get_by_text('new').wait_for()
    page.eval_on_selector('#logs', 'box => box.scrollTop = box.scrollHeight')
    page.wait_for_function('document.querySelectorAll(".log-line").length === 80')
    page.select_option('#log-source', 'auth_debug')
    page.locator('#logs').get_by_text('TikTok', exact=False).wait_for()
    assert page.is_hidden('#log-extend')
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
    retained = page.locator('.log-line').nth(12).element_handle()
    with log.open('ab') as stream:
        stream.write(b'[INFO] "row" 250\n[INFO] "row" 251\n')
    page.evaluate('loadLogs()')
    assert page.locator('.log-line').first.inner_text() == '[INFO] "row" 251'
    assert page.eval_on_selector('#logs', top) == anchor
    assert retained.evaluate('el => el === el.parentElement?.children[14]')
    same = page.locator('.log-line').first.element_handle()
    page.evaluate('loadLogs()')
    assert same.evaluate('el => el.isConnected')


def test_repeated_events_group_without_losing_times_or_search_matches(journal, window):
    adapter, read = journal
    page, _, _ = window
    log = adapter.log_files('alpha')['log']
    log.write_text('\n'.join(f'19.12.2026 10:{stamp} [WARNING] Вход недоступен'
                             for stamp in ('00:00', '02:02', '02:03', '02:04')), encoding='utf8')
    page.route('**/api/logs?*', lambda r: r.fulfill(json={'ok': True, 'data': read(urlparse(r.request.url).query)}))
    page.evaluate('applyUiMode("advanced");activateView("logs", "log")')
    page.wait_for_selector('.log-repeat')
    assert page.locator('.log-line').count() == 2
    assert page.locator('.log-repeat').inner_text() == '×3'
    page.locator('.log-repeat').click()
    page.wait_for_function('document.querySelectorAll(".log-line").length === 4')
    assert '10:02:03' in page.inner_text('#logs')
    page.fill('#log-search', 'Вход')
    page.wait_for_function('document.querySelectorAll(".log-line mark").length === 4')
    page.fill('#log-search', 'недоступен')
    page.wait_for_function('document.querySelector(".log-line mark")?.textContent === "недоступен"')
    assert len(log.read_text('utf8').splitlines()) == 4


def test_old_console_copies_are_scoped_and_do_not_displace_events(journal):
    adapter, read = journal
    event = '20.12.2026 10:02:13 [INFO] Проверяем чат'
    files = adapter.log_files('alpha')
    files['log'].write_text(event, encoding='utf-8')
    os.utime(files['log'], (100, 100))
    files['worker_stdout'].write_text(event, encoding='utf-8')
    query = 'profile_key=alpha&name=worker_stdout'
    for source in ('worker_stdout', 'log'):
        latest = read(f'name={source}&profile_key=alpha&newest=1')
        assert latest['name'] == 'log'
        assert latest['lines'][0]['text'] == event and not latest['lines'][0].get('mirrored')
    assert read(query)['alternate'] == 'log'
    adapter.log_files('beta')['worker_stdout'].write_text(event, encoding='utf-8')
    assert not read('name=worker_stdout&profile_key=beta')['lines'][0].get('mirrored')
    records = [event, event.replace('13 ', '14 '), event.replace('INFO', 'ERROR'), 'Traceback', 'RuntimeError']
    files['worker_stdout'].write_text('\n'.join(records), encoding='utf-8')
    mixed = read(query + '&newest=1')
    assert mixed['name'] == 'worker_stdout'
    assert [row.get('mirrored', False) for row in mixed['lines']] == [True, False, False, False, False]
    files['log'].unlink()
    assert not read(query)['lines'][0].get('mirrored')


@pytest.mark.parametrize('source', ['log', 'worker_stdout'])
def test_legacy_steps_are_converted_before_counting_and_search(journal, source):
    adapter, read = journal
    path = adapter.log_files('alpha')[source]
    path.write_text(
        '20.12.2026 10:02:13 [INFO] [lifecycle] worker_start profile=alpha pid=101\n'
        '20.12.2026 10:02:13 [INFO] [phase:target_open_chat] start target=demo method=list\n'
        '20.12.2026 10:02:14 [INFO] [phase:target_open_chat] finish 19.5ms ok=False\n'
        '20.12.2026 10:02:16 [INFO] #ab123456 · Готово адресатов · 1\n'
        'Traceback: password=private-test\n', encoding='utf-8')
    before = path.read_bytes()
    query = f'name={source}&profile_key=alpha&include_filters=1'
    data = read(query)
    assert 'private-test' not in str(data)
    assert len(data['raw_lines']) == 5 and 'phase:target_open_chat' in data['raw_lines'][1]['text']
    assert [row['raw_index'] for row in data['lines']] == [0, 2, 3, 4]
    assert data['total'] == data['shown'] == data['counts']['all'] == 4
    assert data['counts']['warnings'] == data['counts']['errors'] == 1
    assert data['lines'][0]['converted'] and data['lines'][1]['converted']
    assert data['lines'][2]['text'] == data['raw_lines'][3]['text']
    assert not data['lines'][3].get('converted')
    match = read(query + '&filter=warnings&search=переход')
    assert match['shown'] == 1 and 'raw_lines' not in match
    assert 'Переход в чат · 19.5 мс · этап прерван' in match['lines'][0]['text']
    assert not read(query + '&search=private-test')['shown']
    assert path.read_bytes() == before


def test_file_cursor_survives_split_phase_and_mixed_generations(journal):
    adapter, read = journal
    path = adapter.log_files('alpha')['worker_stdout']
    rows = [f'20.12.2026 10:00:00 [INFO] #1234abcd · Шаг {i}' for i in range(39)]
    rows.extend([
        '20.12.2026 10:00:01 [INFO] [phase:target_open_chat] start target=demo method=list run=1234abcd',
        '20.12.2026 10:00:02 [INFO] [phase:target_open_chat] finish 17ms ok=True target=demo method=list run=1234abcd',
    ])
    rows.extend(f'20.12.2026 10:00:03 [INFO] #1234abcd · Шаг {i}' for i in range(39, 78))
    path.write_text('\n'.join(rows) + '\n', encoding='utf-8')
    query = 'name=worker_stdout&profile_key=alpha&include_filters=1&lines=40'
    head = read(query)
    assert head['older'] and 'demo · Переход в чат из списка · 17 мс' in head['lines'][0]['text']
    with path.open('a', encoding='utf8') as stream:
        stream.write('Следующий запуск\n')
    older = read(query + '&before=' + head['older'])
    assert not older['reset'] and not older['older']
    assert [row['text'] for row in older['raw_lines'] + head['raw_lines']] == rows
    assert len(older['lines']) == 39 and len(head['lines']) == 40
    assert not any('phase:' in row['text'] for row in older['lines'] + head['lines'])


def test_console_summary_keeps_crash_and_allows_inspecting_copies(journal, window):
    adapter, read = journal
    page, calls, _ = window
    event = '20.12.2026 10:02:13 [INFO] Проверяем чат'
    files = adapter.log_files('alpha')
    files['worker_stdout'].write_text(event, encoding='utf-8')
    os.utime(files['worker_stdout'], (100, 100))
    files['log'].write_text(event, encoding='utf-8')
    page.route('**/api/logs?*', lambda r: r.fulfill(json={'ok': True, 'data': read(urlparse(r.request.url).query)}))
    page.click('#mode-toggle')
    page.evaluate('activateView("logs", "worker_stdout")')
    page.locator('#logs').get_by_text('Все найденные строки', exact=False).wait_for()
    assert 'Технические подробности' in page.inner_text('#log-events h2')
    page.click('#log-raw')
    page.locator('#logs').get_by_text(event, exact=True).wait_for()
    files['worker_stdout'].write_text(event + '\nRuntimeError: test', encoding='utf-8')
    page.click('#log-raw')
    # Changing presentation must not reload the file under a reader.
    page.evaluate('loadLogs()')
    page.locator('#logs').get_by_text('RuntimeError: test').wait_for()
    assert page.locator('.log-line').all_text_contents() == ['RuntimeError: test']
    assert 'Скрыто копий' in page.inner_text('#logs-meta')
    page.fill('#log-search', 'Проверяем')
    page.locator('#logs mark').wait_for()
    assert event in page.inner_text('#logs')
    assert not any(method == 'POST' for method, *_ in calls)


def test_journal_refresh_keeps_output_order_and_rechecks_overlapping_rows(window):
    page, _, _ = window
    page.evaluate('state.autoRefresh = false; applyUiMode("advanced"); activateView("logs", "log")')
    page.evaluate('loadLogs()')
    page.wait_for_function('document.querySelector("#logs").clientHeight > 0')
    page.evaluate("""() => {
        const output = document.querySelector('#logs');
        const lines = Array.from({length: 100}, (_, i) => ({text: 'line ' + i}));
        renderLogLines(lines, true);
        output.scrollTop = output.scrollHeight;
        window.keptLine = output.children[30];
        renderLogLines([...lines.slice(1), {text: 'last line'}], true);
    }""")
    assert page.eval_on_selector('#logs', """el => el.children[29] === window.keptLine &&
        el.firstChild.textContent === 'line 1' && el.lastChild.textContent === 'last line' &&
        el.scrollTop + el.clientHeight >= el.scrollHeight - 2""")
    page.evaluate("""() => {
        const row = text => ({text: '20.12.2026 10:00:11 [INFO] ' + text, kind: 'info'});
        renderLogLines([row('A'), row('B'), row('C')], false);
        renderLogLines([row('A'), row('B'), row('B'), row('C'), row('D')], false);
    }""")
    assert page.locator('.log-line').count() == 4
    assert page.locator('.log-line').nth(2).locator('.log-repeat').inner_text() == '×2'


def _write_isolated_worker_log(adapter, captured):
    files = adapter.log_files('beta')
    write_json(adapter.profiles_path, {'alpha': [], 'beta': [{'name': 'demo', 'url': '@demo'}]})
    adapter.update_control_state({'dry_run': True})
    code = """
import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv.pop(1))
assert Path.cwd() == Path(os.environ['YARA_BASE_DIR'])
def isolated(event, args):
    if event in ('socket.connect', 'subprocess.Popen'):
        raise AssertionError('external call')
sys.addaudithook(isolated)
from yara_app import tiktok_checker as worker
assert worker.ACTIVE_PROFILE == 'beta'
worker.auth_coord_adapter.scheduler.reanchor_from_queue = lambda: {}
worker.auth_coord_adapter.resume_worker_queue = lambda: True
worker.wait_for_internet = lambda: False
worker.check_tiktok_streak()
worker._append_run_history('phase_timing', phase='target_open_chat', elapsed_ms=15, ok=False,
                           target='demo', error='private-body', message='private-text')
from types import SimpleNamespace
worker.store = SimpleNamespace(get_cooldown_status=lambda name: SimpleNamespace(
    allowed=False, seconds_left=300, hours_passed=1))
worker.check_tiktok_streak()
"""
    env = {**os.environ, 'YARA_BASE_DIR': str(adapter.base_dir), 'YARA_WORKER_CAPTURED': '1' if captured else '0',
           'TG_TOKEN': '', 'TG_CHAT_IDS': '', 'TG_DISABLE_NOTIFICATIONS': '1', 'PYTHONIOENCODING': 'utf-8'}
    files['worker_stdout'].parent.mkdir(parents=True, exist_ok=True)
    with files['worker_stdout'].open('ab') as stream:
        result = subprocess.run(
            [sys.executable, '-B', '-u', '-c', code, str(WEB.parents[1]), 'beta'],
            env=env, cwd=adapter.base_dir, timeout=15, stdout=stream if captured else subprocess.PIPE,
            stderr=subprocess.PIPE, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
    assert result.returncode == 0, result.stderr.decode(errors='replace')
    return files


@pytest.mark.parametrize('captured', [True, False])
def test_worker_records_technical_steps_separately_from_summary(journal, captured):
    adapter, read = journal
    files = _write_isolated_worker_log(adapter, captured)
    events = [row['text'] for row in read('name=log&profile_key=beta')['lines']]
    response = read('name=worker_stdout&profile_key=beta&include_filters=1')
    details = [row['text'] for row in response['lines']]
    raw = files['worker_stdout'].read_text('utf8').splitlines()
    assert [row['text'] for row in response['raw_lines']] == raw
    assert any('[lifecycle] worker_start profile=beta pid=' in line for line in raw)
    assert sum('[phase:internet_check] start' in line for line in raw) == 1
    assert sum('[phase:internet_check] finish' in line for line in raw) == 1
    assert all('private-' not in line for line in raw)
    assert all('[phase:' not in line and '[lifecycle]' not in line for line in details)
    assert any('Запуск для профиля beta' in row for row in events)
    assert not set(events).intersection(details)
    trace = '\n'.join(details)
    assert 'Старт процесса' in trace and 'Проверка без отправки' in trace
    assert 'Проверка соединения' in trace and 'код offline' in trace
    assert 'Переход в чат · 15 мс · этап прерван' in trace and 'private-' not in trace
    assert trace.count('Старт процесса') == 2 and 'до конца интервала 300 с' in trace
    assert trace.count('Проверка соединения') == 1
    assert any('Пауза между отправками' in row for row in events)
    assert 'Проверка соединения' not in '\n'.join(events)
    assert not read('name=log&profile_key=beta')['process_error_at']
    assert not read('name=worker_stdout&profile_key=alpha')['lines']


def test_technical_journal_can_be_chosen_before_first_attempt_and_keeps_selection(journal, window):
    adapter, read = journal
    page, _, _ = window
    page.route('**/api/logs?*', lambda r: r.fulfill(json={'ok': True, 'data': read(urlparse(r.request.url).query)}))
    page.click('#mode-toggle')
    page.click('[data-view="logs"]')
    page.click('#tab-events')
    page.select_option('#log-source', 'worker_stdout')
    page.locator('#logs').get_by_text('этапы следующего запуска', exact=False).wait_for()
    adapter.log_files('beta')['worker_stdout'].write_text('phase beta', encoding='utf-8')
    page.select_option('#log-profile', 'beta')
    page.locator('#logs').get_by_text('phase beta').wait_for()
    assert page.input_value('#log-source') == 'worker_stdout'
    page.click('[data-view="overview"]')
    page.click('[data-view="logs"]')
    page.click('#tab-events')
    page.locator('#logs').get_by_text('этапы следующего запуска', exact=False).wait_for()
    assert page.input_value('#log-source') == 'worker_stdout'
    page.select_option('#log-source', 'log')
    assert page.input_value('#log-profile') == 'alpha'
    assert page.input_value('#launch-profile') == 'alpha'


def test_process_file_and_converted_statistics_share_one_paused_snapshot(journal, window):
    adapter, read = journal
    files = _write_isolated_worker_log(adapter, True)
    page, calls, _ = window
    page.route('**/api/logs?*', lambda r: r.fulfill(json={'ok': True, 'data': read(urlparse(r.request.url).query)}))
    page.click('#mode-toggle')
    page.evaluate('activateView("logs", "worker_stdout")')
    page.select_option('#log-profile', 'beta')
    page.locator('#logs .log-message').get_by_text('Проверка соединения', exact=False).wait_for()
    page.click('#log-pause')
    visible = page.locator('#logs .log-message').all_text_contents()
    assert sum('Проверка соединения' in row for row in visible) == 1
    assert sum('этап прерван' in row for row in visible) == 1
    assert page.locator('#logs .log-run').count() == 2
    assert page.locator('#logs .log-totals').count() == 2
    assert 'Не было соединения с TikTok.' in page.locator('#logs .log-totals').first.inner_text()
    assert 'Ошибки 0' not in page.inner_text('#logs')
    assert 'до конца интервала 5 мин' in page.inner_text('#logs')
    assert page.locator('#logs .log-counter.skipped').inner_text() == 'Пропуски 1'
    assert '[phase:' not in page.inner_text('#logs')
    before = files['worker_stdout'].read_text('utf8').splitlines()
    with files['worker_stdout'].open('a', encoding='utf8') as stream:
        stream.write('Запись после паузы\\n')
    page.click('#log-raw')
    assert page.locator('#logs .log-line').all_text_contents() == before
    page.click('#log-raw')
    assert page.locator('#logs .log-message').all_text_contents() == visible
    assert not any(method == 'POST' for method, *_ in calls)


@pytest.mark.parametrize('width,theme', [(1280, 'dark'), (640, 'light')])
def test_check_statistics_separate_completed_chats_from_skips(journal, window, width, theme):
    from yara_app.log_events import log_worker_detail
    from yara_app.runtime_paths import worker_detail_logger

    adapter, read = journal
    page, _, _ = window
    page.set_viewport_size({'width': width, 'height': 520})
    page.evaluate('theme=>applyTheme(theme)', theme)
    path = adapter.log_files('alpha')['worker_stdout']
    logger = worker_detail_logger(path)

    def write(event, **details):
        log_worker_detail(logger, 'acbd1234', event, details)

    write('lifecycle', stage='worker_start', profile='alpha', pid=42)
    write('target_result', target='first', skipped=True, reason='cooldown', seconds_left=5400)
    write('target_result', target='second', skipped=True, reason='dry_run')
    write('run_finished', status='skipped', dry_run=True, reason='dry_run', duration_seconds=1.84,
          success_count=0, failed_count=0, total_targets=2, checked_count=1, skipped_count=2)
    page.route('**/api/logs?*', lambda r: r.fulfill(json={'ok': True, 'data': read(urlparse(r.request.url).query)}))
    page.click('#mode-toggle')
    page.evaluate('activateView("logs", "worker_stdout")')
    summary = page.locator('#logs .log-totals')
    assert summary.locator('.checked').inner_text() == 'Проверено 1'
    assert summary.locator('.skipped').inner_text() == 'Пропуски 1'
    assert '1,84 с' in summary.inner_text()
    assert '1 ч 30 мин' in page.inner_text('#logs')
    assert summary.evaluate('node=>node.scrollWidth<=node.clientWidth+1')
    page.fill('#log-search', 'проверено 1')
    page.locator('#logs mark').wait_for()
    assert 'Пропуски 1' in page.inner_text('#logs')
    page.click('#log-raw')
    page.locator('#logs mark').wait_for()
    assert 'принято 0 · проверено 1 · пропусков 1' in page.inner_text('#logs')
