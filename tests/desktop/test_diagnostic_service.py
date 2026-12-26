from __future__ import annotations

import json
import shutil
import threading
import time
from http.server import ThreadingHTTPServer

import pytest

from app_shell.server import AppShellHandler
from tests import ROOT
from yara_app.auth_flow import record_session_validation
from yara_app.diagnostic_service import DiagnosticService
from yara_app.fileio import atomic_write_text, read_json
from yara_app.project_adapter import ProjectAdapter
from yara_app.worker_queue import targets_fingerprint


@pytest.fixture
def diagnostic_app(tmp_path, monkeypatch):
    adapter = ProjectAdapter(tmp_path)
    adapter.ensure_runtime_files()
    for key in ('alpha', 'beta'):
        adapter.create_profile(key)
        adapter.add_target(key, key + '_friend', '@' + key + '_friend')
        root = adapter._bot_profile_root(key)
        cookies = root / 'browser/user_data/Default/Network/Cookies'
        cookies.parent.mkdir(parents=True, exist_ok=True)
        cookies.touch()
        record_session_validation(root / 'state', valid=True, source='test')
    adapter.update_control_state({'active_profile': 'alpha', 'paused': False, 'dry_run': False, 'stop_requested': False})
    adapter.message_pool_path.write_text('hello\n', encoding='utf-8')
    adapter.main_script_path.parent.mkdir(parents=True, exist_ok=True)
    adapter.main_script_path.write_text('# never run')
    monkeypatch.setattr(adapter, 'get_worker_schedule_status_cached', lambda **_kw: {
        'available': True, 'installed': True, 'enabled': True, 'at_logon': True, 'every_12_hours': True})
    monkeypatch.setattr(adapter, 'start_profile_worker', lambda *_a, **_kw: pytest.fail('diagnostics started worker'))
    monkeypatch.setattr(adapter, 'resume_worker_queue', lambda: pytest.fail('diagnostics started queue'))
    return adapter


def checks(report):
    return {item['key']: item for item in report['checks']}


def test_duplicate_recipient_is_reported_without_changing_profiles(diagnostic_app):
    adapter = diagnostic_app
    data = read_json(adapter.profiles_path)
    data['alpha'].append({'name': 'alias', 'url': '@Alpha_friend'})
    atomic_write_text(adapter.profiles_path, json.dumps(data))
    before = adapter.profiles_path.read_bytes()
    report = DiagnosticService(adapter).collect('alpha')
    assert checks(report)['recipients']['blocking']
    assert 'повтор' in checks(report)['recipients']['state']
    assert adapter.profiles_path.read_bytes() == before


def test_incomplete_stop_warns_about_schedule_until_cleared(diagnostic_app):
    service = DiagnosticService(diagnostic_app)
    diagnostic_app.update_control_state({'stop_requested': True})
    controls = checks(service.collect('alpha'))['controls']
    assert controls['status'] == 'warning'
    assert 'по расписанию будет пропущен' in controls['details']
    assert diagnostic_app.get_control_state()['stop_requested']
    diagnostic_app.update_control_state({'stop_requested': False})
    assert checks(service.collect('alpha'))['controls']['status'] == 'ok'


def test_selected_log_never_uses_schedule_or_shared_errors(diagnostic_app):
    adapter = diagnostic_app
    alpha = adapter._bot_profile_root('alpha') / 'logs'
    beta = adapter._bot_profile_root('beta') / 'logs'
    for path in (alpha, beta):
        path.mkdir(exist_ok=True)
    (alpha / 'tiktok_worker.out.log').write_text('[ERROR] other failure\n')
    (beta / 'tiktok_worker.out.log').touch()
    (beta / 'tiktok_bot.log').write_text('[WARNING] private-entry\n')
    adapter.launcher_log_path.write_text('[ERROR] launcher\n')
    service = DiagnosticService(adapter)
    report = service.run('beta')
    item = checks(report)['logs']
    assert item['errors'] == 0 and item['warnings'] == 1 and item['source'] == 'log'
    assert 'private-entry' not in json.dumps(service.history())
    assert checks(service.collect('alpha'))['logs']['errors'] == 1
    assert adapter.get_control_state()['active_profile'] == 'alpha'


def test_queue_and_cooldown_explain_skip_without_starting(diagnostic_app, monkeypatch):
    adapter = diagnostic_app
    service = DiagnosticService(adapter)
    monkeypatch.setattr(adapter, 'get_target_state', lambda *_a, **_kw: {
        'ready': False, 'cooldown_left_s': 90, 'next_send_at_text': '2026-12-12 21:00:00'})
    profile = next(p for p in adapter.get_profiles() if p.key == 'beta')
    entry = {'id': 'job', 'profile': 'beta', 'fingerprint': targets_fingerprint(profile), 'ignore_cooldown': False,
             'message_revision': adapter.get_profile_messages('beta')['revision'],
             'boot_force': False, 'dry_run': False}
    path = adapter.worker_queue().path
    atomic_write_text(path, json.dumps({'waiting': [], 'history': [], 'awaiting_login': [entry]}))
    before = path.read_bytes()
    beta = checks(service.collect('beta'))
    assert beta['queue']['status'] == 'warning' and 'продолжить' in beta['queue']['state']
    assert beta['timing']['status'] == 'info' and '21:00:00' in beta['timing']['details']
    assert beta['timing']['reason'] == 'cooldown'
    assert not beta['timing']['blocking']
    assert checks(service.collect('alpha'))['queue']['status'] == 'ok'
    for flag in ('paused', 'stop_requested'):
        adapter.update_control_state({flag: True})
        held = checks(service.collect('beta'))
        assert held['controls']['blocking']
        assert held['queue']['state'] == 'Заявка приостановлена'
        assert held['queue']['status'] == 'info'
        adapter.update_control_state({flag: False})
    monkeypatch.setattr(adapter, 'get_target_state', lambda *_a, **_kw: {'delivery_unconfirmed': True})
    assert checks(service.collect('beta'))['queue']['state'] == 'Заявка приостановлена'
    monkeypatch.setattr(adapter, 'get_target_state', lambda *_a, **_kw: {'ready': True})
    assert 'продолжить' in checks(service.collect('beta'))['queue']['state']
    assert path.read_bytes() == before
    adapter.update_control_state({'dry_run': True})
    entry['dry_run'] = True
    atomic_write_text(path, json.dumps({'waiting': [], 'history': [], 'awaiting_login': [entry]}))
    assert 'продолжить' in checks(service.collect('beta'))['queue']['state']
    before = path.read_bytes()
    monkeypatch.setattr(adapter, 'profile_login_confirmed', lambda _key: False)
    assert checks(service.collect('beta'))['queue']['action'] == 'browser'
    assert path.read_bytes() == before


def test_disabled_profile_diagnostic_identifies_profile_instead_of_missing_targets(diagnostic_app):
    adapter = diagnostic_app
    data = read_json(adapter.profiles_path)
    data['beta'] = {'enabled': False, 'targets': data['beta']}
    atomic_write_text(adapter.profiles_path, json.dumps(data))
    recipients = checks(DiagnosticService(adapter).collect('beta'))['recipients']
    assert recipients['blocking'] and recipients['reason'] == 'profile_disabled'


@pytest.mark.parametrize(('field', 'value', 'description'), [
    ('dry_run', True, 'режим запуска'),
    ('fingerprint', 'obsolete', 'адресаты'),
    ('message_revision', 'obsolete', 'набор сообщений'),
    ('requester', 471011, 'права доступа'),
    ('queue_grant', 'old_grant', 'права доступа'),
])
def test_stale_queue_job_matches_worker_validation_without_changing_anything(
        diagnostic_app, monkeypatch, field, value, description):
    adapter = diagnostic_app
    profile = next(p for p in adapter.get_profiles() if p.key == 'beta')
    queue = adapter.worker_queue()
    item = {'id': 'job', 'profile': 'beta', 'fingerprint': targets_fingerprint(profile),
            'message_revision': adapter.get_profile_messages('beta')['revision'],
            'ignore_cooldown': False, 'boot_force': False, 'dry_run': False}
    item[field] = value
    if field == 'queue_grant':
        item['requester'] = 471011
        atomic_write_text(adapter.telegram_config_path, json.dumps({
            'allowed_chat_ids': [471011], 'queue_grants': {'471011': 'new_grant'}}))
    queue.save({'waiting': [], 'history': [], 'awaiting_login': [item]})
    with pytest.raises((ValueError, PermissionError)):
        queue._validate(item)
    before = queue.path.read_bytes()
    monkeypatch.setattr(adapter, 'ensure_runtime_files', lambda: pytest.fail('must not create defaults'))
    report = DiagnosticService(adapter).collect('beta')
    entry = checks(report)['queue']
    assert entry['state'] == 'Заявка устарела' and entry['blocking']
    assert description in entry['details'] and entry['action'] == 'profiles'
    assert '471011' not in json.dumps(report)
    assert queue.path.read_bytes() == before


def test_unreadable_permissions_are_not_reported_as_a_revoked_grant(diagnostic_app, monkeypatch):
    from yara_app import worker_queue

    app = diagnostic_app
    profile = next(p for p in app.get_profiles() if p.key == 'beta')
    queue = app.worker_queue()
    queue.enqueue_locked(profile)
    data = queue.read()
    data['waiting'][0]['requester'] = 471011
    queue.save(data)
    before = queue.path.read_bytes()
    read = worker_queue.read_json

    def deny_config(path, *args, **kwargs):
        if path == app.telegram_config_path:
            raise PermissionError('private file path')
        return read(path, *args, **kwargs)

    monkeypatch.setattr(worker_queue, 'read_json', deny_config)
    entry = checks(DiagnosticService(app).collect('beta'))['queue']
    assert entry['status'] == 'unknown' and entry['error_type'] == 'PermissionError'
    assert 'private' not in str(entry) and 'Отмените' not in str(entry)
    assert queue.path.read_bytes() == before


def test_attempt_separates_tiktok_confirmations_from_telegram_and_current_blockers(diagnostic_app):
    path = diagnostic_app._bot_profile_root('beta') / 'artifacts' / 'run_summary.json'
    path.parent.mkdir(exist_ok=True)
    atomic_write_text(path, json.dumps({
        'status': 'partial', 'total_targets': 3, 'success_count': 1, 'failed_count': 1, 'skipped_count': 1,
        'notification': {'ok': False, 'sent_count': 2, 'failed_count': 1,
                         'photos': {'sent_count': 1, 'failed_count': 2}, 'extra': 'private report'},
        'results': [{'success': True, 'confirmation': 'server_ack', 'message': 'private text'},
                    {'success': False, 'skipped': True, 'reason': 'cooldown'},
                    {'success': False, 'reason': 'chat_not_ready'}],
    }))
    report = DiagnosticService(diagnostic_app).collect('beta')
    delivery = checks(report)['delivery']
    assert delivery['outcome'] == 'partial'
    assert '1 из 3' in delivery['details'] and 'Ошибок: 1' in delivery['details']
    assert 'Проверьте адресата' in delivery['details'] and 'пауза' in delivery['details']
    assert '2 из 3' in delivery['notification'] and 'Фото · доставлено 1 из 3' in delivery['notification']
    assert not delivery['blocking'] and report['status'] == 'ok'
    assert 'private' not in json.dumps(report)


@pytest.mark.parametrize(('stored', 'expected'), [
    ('{broken', 'Не удалось подтвердить отправку'),
    ('{"status": "running"}', 'незавершённая запись'),
    ('{"status": "success", "success_count": 1}', 'Не удалось подтвердить отправку'),
])
def test_missing_proof_of_delivery_does_not_appear_as_idle_or_success(diagnostic_app, stored, expected):
    path = diagnostic_app._bot_profile_root('beta') / 'artifacts' / 'run_state.json'
    path.parent.mkdir(exist_ok=True)
    atomic_write_text(path, stored)
    entry = checks(DiagnosticService(diagnostic_app).collect('beta'))['delivery']
    assert entry['outcome'] == 'unknown'
    assert expected in entry['state'] and 'чат' in entry['details']
    if stored == '{broken':
        from yara_app.run_activity import profile_activity
        from yara_app.run_results import RUN_UNREADABLE

        home = diagnostic_app.get_profile_overview('beta', compact=True)['run']
        assert home['reason'] == 'run_unreadable'
        assert entry['state'] == home['outcome']['label']
        assert entry['details'] == profile_activity(diagnostic_app, 'beta')['notice'] == RUN_UNREADABLE
    assert path.read_text() == stored


def test_unconfirmed_delivery_and_broken_history_remain_separate(diagnostic_app, monkeypatch):
    adapter = diagnostic_app
    monkeypatch.setattr(adapter, 'get_target_state', lambda *_a, **_kw: {'delivery_unconfirmed': True})
    path = adapter.common_logs_dir / 'diagnostics_history.json'
    atomic_write_text(path, '[{"checks":[null]}]')
    service = DiagnosticService(adapter)
    report = service.run('beta')
    assert checks(report)['timing']['blocking']
    assert checks(report)['timing']['action'] == 'profiles'
    assert not report['log_saved'] and path.read_text() == '[{"checks":[null]}]'
    with pytest.raises(ValueError):
        service.history()


def test_report_uses_selected_profile_own_text_and_does_not_write_settings(diagnostic_app, monkeypatch):
    adapter = diagnostic_app
    raw = read_json(adapter.profiles_path)
    raw['beta'] = {'targets': raw['beta'], 'message_settings': {'source': 'personal', 'messages': ['personal']}}
    atomic_write_text(adapter.profiles_path, json.dumps(raw))
    adapter.message_pool_path.write_text('')
    before = {p: p.read_bytes() for p in adapter.base_dir.rglob('*') if p.is_file()}
    monkeypatch.setattr(adapter, 'ensure_runtime_files', lambda: pytest.fail('diagnostics created defaults'))
    service = DiagnosticService(adapter)
    beta, alpha = service.collect('beta'), service.collect('alpha')
    assert beta['profile_key'] == 'beta' and beta['status'] == 'ok'
    assert checks(beta)['messages']['state'] == 'Сообщений: 1'
    assert checks(alpha)['messages']['blocking']
    assert 'score' not in beta and checks(beta)['schedule']['details'].endswith('Успешный запуск этим ещё не доказан.')
    assert before == {p: p.read_bytes() for p in adapter.base_dir.rglob('*') if p.is_file()}


@pytest.mark.parametrize('valid,expected', [(None, 'unknown'), (False, 'warning'), (True, 'ok')])
def test_login_never_infers_current_session_from_cookie_file(diagnostic_app, valid, expected):
    adapter = diagnostic_app
    record_session_validation(adapter._bot_profile_root('alpha') / 'state', valid=valid, source='test')
    report = DiagnosticService(adapter).collect('alpha')
    assert checks(report)['login']['status'] == expected
    if valid is not True:
        assert report['status'] != 'ok'
    else:
        assert 'не гарантирует' in checks(report)['login']['details']


def test_independent_failures_are_reported_and_old_log_errors_do_not_block(diagnostic_app):
    adapter = diagnostic_app
    adapter.worker_stdout_path.parent.mkdir(parents=True, exist_ok=True)
    adapter.worker_stdout_path.write_text('[ERROR] old failure\n' * 6)
    service = DiagnosticService(adapter)
    assert service.collect('alpha')['status'] == 'ok'
    adapter.worker_queue().path.write_text('{broken')
    adapter.telegram_config_path.write_text('{broken')
    report = service.collect('alpha')
    items = checks(report)
    assert items['queue']['status'] == items['telegram']['status'] == 'unknown'
    assert items['runtime']['status'] == items['messages']['status'] == 'ok'
    assert items['logs']['status'] == 'info'
    assert report['unknown'] == 2 and report['status'] != 'ok'
    assert adapter.worker_queue().path.read_text() == '{broken'


def test_diagnostics_flags_disabled_startup_while_repeat_is_active(diagnostic_app, monkeypatch):
    monkeypatch.setattr(diagnostic_app, 'get_worker_schedule_status_cached', lambda **_kw: {
        'installed': True, 'enabled': True, 'every_12_hours': True,
        'tasks': {'startup': {'installed': True, 'enabled': False}},
    })
    report = DiagnosticService(diagnostic_app).collect('beta')
    schedule = checks(report)['schedule']
    assert schedule['status'] == 'warning'
    assert not schedule['blocking']
    assert 'При входе в Windows: не включено' in schedule['details']
    assert 'Повтор по времени: включён' in schedule['details']
    assert 'Профиль расписания: alpha' in schedule['details']


def test_self_test_and_audit_exclude_secrets_and_preserve_damaged_history(diagnostic_app, monkeypatch):
    adapter = diagnostic_app
    calls = []
    secret = 'PRIVATE_SESSION_VALUE'
    def probe(**kwargs):
        calls.append(kwargs)
        return {'ok': True, 'exit_code': 0, 'stdout': secret, 'stderr': secret}
    monkeypatch.setattr(adapter, 'worker_starter_self_test', probe)
    def broken_browser(_key):
        raise RuntimeError('sessionid=' + secret)
    monkeypatch.setattr(adapter, 'browser_profile_live_status', broken_browser)
    service = DiagnosticService(adapter)
    report = service.run('beta', self_test=True)
    assert calls == [{'no_browser': True, 'diagnostic_only': True, 'profile_key': 'beta'}]
    assert report['log_saved'] and secret not in json.dumps(report)
    assert service.history()[0]['profile_key'] == 'beta'
    path = adapter.common_logs_dir / 'diagnostics_history.json'
    assert secret not in path.read_text(encoding='utf-8')
    path.write_text('{broken')
    report = service.run('alpha')
    assert not report['log_saved'] and path.read_text() == '{broken'


def test_real_readonly_self_test_uses_existing_launcher_without_changing_profiles(diagnostic_app, monkeypatch):
    adapter = diagnostic_app
    original = ROOT
    monkeypatch.setenv('PYTHONPATH', str(original))
    starter = adapter.base_dir / 'scripts/start_worker_once.py'
    starter.parent.mkdir()
    shutil.copy2(original / 'scripts/start_worker_once.py', starter)
    before = {p: p.read_bytes() for p in (adapter.base_dir / 'profiles').rglob('*') if p.is_file()}
    config = adapter.control_state_path.read_bytes()
    result = adapter.worker_starter_self_test(no_browser=True, diagnostic_only=True, profile_key='beta')
    assert result['ok'], (result.get('report'), result.get('stderr'))
    assert result['report']['profile_key'] == 'beta' and result['safe_mode'] == 'no_send'
    assert config == adapter.control_state_path.read_bytes()
    assert before == {p: p.read_bytes() for p in (adapter.base_dir / 'profiles').rglob('*') if p.is_file()}
    assert not (adapter.base_dir / 'yara_app/__pycache__').exists()


def test_real_self_test_during_normal_cooldown_does_not_report_a_problem(diagnostic_app, monkeypatch):
    adapter = diagnostic_app
    root = ROOT
    monkeypatch.setenv('PYTHONPATH', str(root))
    starter = adapter.base_dir / 'scripts/start_worker_once.py'
    starter.parent.mkdir()
    shutil.copy2(root / 'scripts/start_worker_once.py', starter)
    last = adapter._iter_target_state_paths('beta_friend', 'beta')['last_send'][0]
    atomic_write_text(last, str(time.time() - 10))
    before = last.read_bytes()
    service = DiagnosticService(adapter)
    report = service.run('beta', self_test=True)
    for data in (report, service.history()[0]):
        assert data['warnings'] == data['unknown'] == data['blockers'] == 0
        assert data['status'] == 'ok' and 'Замечаний' not in data['summary']
        assert data['self_test']['ok'] and data['self_test']['reason'] == 'passed'
        timing = checks(data)['timing']
        assert timing['status'] == 'info' and timing['reason'] == 'cooldown'
        assert timing['next_send_at'] > time.time() and timing['next_send_at_text'] in timing['details']
        assert checks(data['self_test'])['timing']['next_send_at'] == timing['next_send_at']
    assert last.read_bytes() == before


@pytest.mark.parametrize(('probe', 'reason', 'word'), [
    ({'error': 'Starter not found: /private/path'}, 'missing_starter', 'start_worker_once.py'),
    ({'error': 'Self-test timed out after 90 seconds'}, 'timeout', 'ожидания'),
    ({'exit_code': 0, 'stdout': 'private/path'}, 'invalid_output', 'без читаемого отчёта'),
    ({'exit_code': 12, 'stderr': 'private/path'}, 'process_exit', 'кодом 12'),
    ({'exit_code': 2, 'report': {'checks': [{'essential': True, 'blocking': True, 'title': 'Вход в TikTok'}]}},
     'required_checks', 'Вход в TikTok'),
    ({'ok': True, 'exit_code': 0, 'report': {'profile_key': 'alpha', 'checks': [{'title': 'private/path'}]}},
     'profile_mismatch', 'другой профиль'),
])
def test_failed_self_test_explains_the_process_not_unrelated_warnings(diagnostic_app, monkeypatch, probe, reason, word):
    # A disabled schedule is an unrelated issue, not the cause of the process failure.
    monkeypatch.setattr(diagnostic_app, 'get_worker_schedule_status_cached',
                        lambda **_kwargs: {'installed': True, 'enabled': False})
    monkeypatch.setattr(diagnostic_app, 'worker_starter_self_test', lambda **_kwargs: probe)
    service = DiagnosticService(diagnostic_app)
    report = service.run('beta', self_test=True)
    assert report['warnings'] == 1
    assert report['self_test']['reason'] == reason and not report['self_test']['ok']
    assert word in report['summary'] and 'Замечаний' not in report['summary']
    assert service.history()[0]['summary'] == report['summary']
    assert 'private/path' not in json.dumps(report)


def test_diagnostic_self_test_keeps_json_separate_from_console_output(diagnostic_app, monkeypatch, capsys):
    from scripts import start_worker_once as starter

    def collect(self, profile_key, *, include_schedule):
        print('diagnostic library message')
        return {'profile_key': profile_key,
                'checks': [{'essential': True, 'blocking': False, 'status': 'info', 'reason': 'cooldown'}]}

    monkeypatch.setattr(starter, 'PROJECT_ROOT', diagnostic_app.base_dir)
    monkeypatch.setattr(starter, 'configure_stdio', lambda: None)
    monkeypatch.setattr(starter.sys, 'argv', ['starter', '--self-test', '--diagnostic-only', '--no-browser', '--profile=beta'])
    monkeypatch.setattr(DiagnosticService, 'collect', collect)
    assert starter.main() == 0
    output = capsys.readouterr()
    assert json.loads(output.out)['ok'] and 'diagnostic library message' in output.err


def test_compact_home_does_not_load_history_or_full_message_text(diagnostic_app, monkeypatch):
    adapter = diagnostic_app
    monkeypatch.setattr(adapter, 'get_run_history_snapshot', lambda *_a, **_kw: pytest.fail('home loaded full history'))
    monkeypatch.setattr(adapter, 'get_profile_messages', lambda *_a, **_kw: pytest.fail('home loaded all text'))
    data = adapter.get_profile_overview('beta', compact=True)
    assert data['profile_key'] == 'beta' and not data['scheduled']
    assert data['messages'] == data['history'] == {}


@pytest.mark.parametrize('theme,width', [('light', 980), ('dark', 1280)])
def test_diagnostic_page_runs_checks_and_self_test_and_opens_history(diagnostic_app, monkeypatch, theme, width):
    from playwright.sync_api import sync_playwright

    adapter = diagnostic_app
    monkeypatch.setattr(adapter, 'worker_starter_self_test', lambda **_kw: {'ok': True, 'exit_code': 0})
    monkeypatch.setattr(AppShellHandler, 'adapter', adapter)
    AppShellHandler._clear_diagnostics_cache()
    server = ThreadingHTTPServer(('127.0.0.1', 0), AppShellHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with sync_playwright() as runtime:
            browser = runtime.chromium.launch(channel='chrome', headless=True)
            page = browser.new_page(viewport={'width': width, 'height': 1000})
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            try:
                page.add_init_script(f'localStorage.setItem("tiktok-heart-theme", "{theme}")')
                page.goto(f'http://127.0.0.1:{server.server_port}/')
                page.locator('nav [data-view="diagnostics"]').click()
                page.locator('#diagnostic-profile option[value="beta"]').wait_for(state='attached')
                page.locator('#diagnostic-profile').select_option('beta')
                page.locator('#diagnostic-meta').get_by_text('beta', exact=False).wait_for()
                page.get_by_role('button', name='Проверить приложение', exact=True).click()
                page.locator('#diagnostic-history [data-check-history]').first.wait_for()
                assert DiagnosticService(adapter).history()[0]['profile_key'] == 'beta'
                page.get_by_role('button', name='Самотест запуска', exact=True).click()
                page.locator('#diagnostic-test-result').get_by_text('Самотест пройден', exact=False).wait_for()
                assert DiagnosticService(adapter).history()[0]['self_test']['ok']
                page.locator('#diagnostic-history [data-check-history]').first.click()
                page.locator('#diagnostic-summary').get_by_text('Сохранённая проверка.', exact=False).wait_for()
                assert page.locator('#diagnostic-dependencies').is_visible()
                assert page.locator('.health-score').count() == 0
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                assert not errors
            finally:
                browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(3)
        AppShellHandler._clear_diagnostics_cache()


def test_long_running_worker_warning_without_killing_process(diagnostic_app, monkeypatch):
    adapter = diagnostic_app
    adapter.update_control_state({'last_run_pid': 876, 'last_run_started_at': 1})
    monkeypatch.setattr(adapter, '_pid_matches_script', lambda *args, **kwargs: True)
    checks = DiagnosticService(adapter).collect()['checks']
    assert any(item['status'] == 'warning' and 'двух часов' in str(item) for item in checks)


@pytest.mark.parametrize('format_name', ['legacy', 'current', 'displayed'])
def test_diagnostics_and_desktop_count_visible_steps_of_last_run(diagnostic_app, monkeypatch, format_name):
    adapter = diagnostic_app
    monkeypatch.setattr(adapter, 'list_google_chrome_profiles', lambda: [])
    adapter.ensure_runtime_files()
    stamp = '01.01.2026 10:00:00 '
    info = stamp + '[INFO] '
    previous = '[ERROR] previous attempt'
    prefix = '' if format_name == 'legacy' else '#abf00021 · '
    visible = [info + prefix + 'Старт процесса · PID 1 · профиль alpha',
               stamp + '[WARNING] ' + prefix + 'Переход в чат · 15 мс · этап прерван']
    if format_name == 'displayed':
        lines = visible
    else:
        run = ' run=abf00021' if format_name == 'current' else ''
        lines = [info + '[lifecycle] worker_start pid=1 profile=alpha' + run,
                 info + '[phase:target_open_chat] start target=error' + run,
                 info + '[phase:target_open_chat] finish 15ms ok=False' + run,
                 info + '[lifecycle] worker_skip_no_targets' + run]
        # A phase can carry the name on start only. It must not change
        # severity. There is no separate total to explain this skip.
        visible[1] = stamp + '[WARNING] ' + prefix + 'error · Переход в чат · 15 мс · этап прерван'
        visible.append(info + prefix + 'Пропуск · нет адресатов')
    adapter.worker_stdout_path.write_text('\n'.join([previous, *lines]), encoding='utf8')
    item = checks(DiagnosticService(adapter).collect('alpha'))['logs']
    assert (item['source'], item['errors'], item['warnings']) == ('worker_stdout', 0, 1)
    assert f'журнале профиля: {len(visible)}.' in item['details']
    report = adapter.diagnostics()
    summary = report['health']['log_summary']['worker']
    assert summary['errors'] == 0 and summary['warnings'] == 1
    assert report['recent_worker_stdout'] == [previous, *visible]


def test_hidden_phase_starts_do_not_use_up_diagnostic_line_limits(diagnostic_app, monkeypatch):
    adapter = diagnostic_app
    monkeypatch.setattr(adapter, 'list_google_chrome_profiles', lambda: [])
    adapter.ensure_runtime_files()
    prefix = '01.01.2026 10:00:00 [INFO] [phase:internet_check] '
    lines = ['[ERROR] first']
    for index in range(199):
        lines += ([prefix + 'start', prefix + f'finish {index}ms ok=True']
                  if index != 99 else ['[ERROR] second'])
    adapter.worker_stdout_path.write_text('\n'.join(lines), encoding='utf8')
    item = checks(DiagnosticService(adapter).collect('alpha'))['logs']
    assert item['errors'] == 1 and 'журнале профиля: 100.' in item['details']
    report = adapter.diagnostics()
    assert report['health']['log_summary']['worker']['errors'] == 2
    recent = report['recent_worker_stdout']
    assert len(recent) == 30
    assert all(f'Проверка соединения · {index} мс' in line for index, line in enumerate(recent, 169))


def test_legacy_summary_excludes_old_errors_and_counts_interrupted_steps(diagnostic_app, monkeypatch):
    monkeypatch.setattr(diagnostic_app, 'list_google_chrome_profiles', lambda: [])
    path = diagnostic_app.log_files('alpha')['log']
    path.parent.mkdir(parents=True, exist_ok=True)
    prefix = '01.01.2026 10:00:00 [INFO] '
    path.write_text('[ERROR] previous attempt\n' + prefix + '[lifecycle] worker_start pid=42 profile=alpha\n'
                    + prefix + '[phase:target_open_chat] start\n'
                    + prefix + '[phase:target_open_chat] finish 19.5ms ok=False\n', encoding='utf8')
    item = checks(DiagnosticService(diagnostic_app).collect('alpha'))['logs']
    assert (item['source'], item['errors'], item['warnings']) == ('log', 0, 1)
    assert 'журнале профиля: 2.' in item['details']
    recent = diagnostic_app.diagnostics()['recent_log']
    assert len(recent) == 3 and '[WARNING]' in recent[-1] and '19.5' in recent[-1]


def test_profile_check_does_not_count_fragments_of_oversize_rows(diagnostic_app):
    path = diagnostic_app.log_files('alpha')['log']
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'x' * 70000 + b'[ERROR] broken\n[INFO] intact')
    item = checks(DiagnosticService(diagnostic_app).collect('alpha'))['logs']
    assert item['errors'] == 0 and 'журнале профиля: 1.' in item['details']


def test_hidden_console_rows_cannot_displace_profile_log(diagnostic_app):
    import os

    adapter = diagnostic_app
    logs = adapter.log_files('alpha')
    logs['log'].parent.mkdir(parents=True, exist_ok=True)
    logs['log'].write_text('[ERROR] current\n', encoding='utf8')
    os.utime(logs['log'], (10, 10))
    logs['worker_stdout'].write_text('01.01.2026 10:00:00 [INFO] [phase:target_open_chat] start\n', encoding='utf8')
    item = checks(DiagnosticService(adapter).collect('alpha'))['logs']
    assert item['source'] == 'log' and item['errors'] == 1


def test_diagnostics_uses_newer_worker_log_instead_of_old_console_errors(diagnostic_app):
    import os

    adapter = diagnostic_app
    logs = adapter.log_files('alpha')
    logs['log'].parent.mkdir(parents=True, exist_ok=True)
    logs['worker_stdout'].write_text('[ERROR] old\n', encoding='utf8')
    logs['log'].write_text('[INFO] current\n', encoding='utf8')
    os.utime(logs['worker_stdout'], (10, 10))
    item = checks(DiagnosticService(adapter).collect('alpha'))['logs']
    assert item['source'] == 'log' and item['errors'] == 0


@pytest.mark.parametrize(('status', 'reason', 'hint'), [
    ('skipped', 'no_targets', 'Добавьте адресата'),
    ('failed', 'unhandled_exception', 'журнал'),
    ('failed', 'target_error', 'журнал'),
])
def test_last_attempt_explains_why_and_what_to_check(diagnostic_app, status, reason, hint):
    path = diagnostic_app._bot_profile_root('beta') / 'artifacts' / 'run_state.json'
    path.parent.mkdir(exist_ok=True)
    atomic_write_text(path, json.dumps({'status': status, 'reason': reason, 'error': 'private detail'}))
    check = checks(DiagnosticService(diagnostic_app).collect('beta'))['delivery']
    assert hint in check['details'] and 'private' not in check['details']
    assert 'не определяет готовность' not in check['details']


def test_disconnected_bot_has_same_status_in_live_full_and_diagnostics(diagnostic_app, monkeypatch):
    import os

    from yara_app.project_adapter import WorkerStatus
    from yara_app.telegram_errors import record_polling_issue

    adapter = diagnostic_app
    adapter.telegram_config_path.write_text(json.dumps({'token': 'only-test', 'allowed_chat_ids': [1]}))
    adapter.update_control_state({'telegram_bot_pid': os.getpid()})
    monkeypatch.setattr(adapter, 'list_google_chrome_profiles', lambda: [])
    monkeypatch.setattr(adapter, 'get_worker_status', lambda: WorkerStatus(False, None))
    monkeypatch.setattr(adapter, 'get_telegram_bot_status', lambda: WorkerStatus(True, os.getpid()))
    monkeypatch.setattr(adapter, '_pid_matches_script', lambda pid, script, **_: script == adapter.telegram_script_path)
    record_polling_issue(adapter, 'offline')
    live = adapter.live_status(defer_schedule=True)
    full = adapter.diagnostics()
    check = checks(DiagnosticService(adapter).collect('alpha', include_schedule=False))['telegram']
    assert full['telegram_bot']['issue'] == live['telegram_bot']['issue']
    assert check['state'] == live['telegram_bot']['issue']['title'] == 'Нет связи с Telegram'
    assert check['status'] == 'warning' and not check['blocking']
    assert check['details'] == live['telegram_bot']['issue']['detail']
    record_polling_issue(adapter, None)
    assert adapter.live_status(defer_schedule=True)['telegram_bot']['issue'] is None
    assert checks(DiagnosticService(adapter).collect('alpha', include_schedule=False))['telegram']['status'] == 'ok'


def test_recovery_pause_explains_settings_loss(diagnostic_app):
    app = diagnostic_app
    app.control_state_path.unlink()
    app.ensure_runtime_files()
    check = checks(DiagnosticService(app).collect('alpha'))['controls']
    assert check['blocking'] and check['action'] == 'profiles'
    assert 'настройк' in check['state'].lower()
    assert 'расписани' in check['details'] and 'режим' in check['details']


@pytest.mark.parametrize(('previous', 'expected'), [([], 1), (['1234abcd'], 1), (['9876abcf'], 2)])
def test_total_is_only_folded_with_its_own_target_errors(diagnostic_app, previous, expected):
    path = diagnostic_app.log_files('alpha')['worker_stdout']
    path.parent.mkdir(parents=True, exist_ok=True)
    prefix = '01.01.2026 10:00:00 [ERROR] #'
    lines = [prefix + run + ' · alice · Ошибка · код send_rejected' for run in previous]
    lines.append(prefix + '1234abcd · Отказ · 1 с · принято 0 · пропусков 0 · ошибок 1 · код send_rejected')
    path.write_text('\n'.join(lines), encoding='utf8')
    item = checks(DiagnosticService(diagnostic_app).collect('alpha'))['logs']
    assert item['errors'] == expected


@pytest.mark.parametrize('file', ['run_history.jsonl', 'run_history.jsonl.pending'])
def test_last_attempt_from_journal_only_agrees_across_views(diagnostic_app, file, monkeypatch):
    from yara_app.run_activity import profile_activity

    adapter = diagnostic_app
    monkeypatch.setattr(adapter, 'list_google_chrome_profiles', lambda: [])
    folder = adapter._bot_profile_root('alpha') / 'artifacts'
    folder.mkdir(exist_ok=True)
    identity = 'c' * 32
    events = [{'event': 'run_started', 'timestamp': 50, 'total_targets': 2},
              {'event': 'target_result', 'timestamp': 51, 'target': 'PrivateName', 'success': True,
               'confirmation': 'server_ack', 'message': 'PrivateText'},
              {'event': 'run_finished', 'timestamp': 52, 'status': 'partial', 'success_count': 1,
               'failed_count': 1, 'confirmed_count': 1, 'duration_seconds': 2},
              {'event': 'notification_result', 'timestamp': 53,
               'notification': {'sent_count': 1, 'failed_count': 1, 'error': 'PrivateError'}}]
    path = folder / file
    path.write_bytes(b''.join(json.dumps(dict(item, profile_name='alpha', run_id=identity)).encode() + b'\n'
                              for item in events))
    row, = profile_activity(adapter, 'alpha')['runs']
    home = adapter.get_profile_overview('alpha', compact=True)['run']
    live = adapter.live_status(defer_schedule=True)['run']
    full = adapter.diagnostics()['run']
    for display in (home, live, full):
        assert display['run_id'] == row['run_id'] == identity
        assert display['outcome'] == row['outcome']
        assert display['dry_run'] == row['check'] is False
        assert display['completed_at'] == row['at'] == 52
        assert display['duration_seconds'] == 2 and display['total_targets'] == 2
        assert display['notification'] == row['reports']
        assert 'Private' not in json.dumps(display)
    delivery = checks(DiagnosticService(adapter).collect('alpha'))['delivery']
    assert delivery['outcome'] == 'partial' and delivery['attempt_at'] == 52
    assert '1 из 2' in delivery['notification']
    assert not adapter.get_profile_overview('beta', compact=True)['run']['run_id']
    assert not (folder / 'run_state.json').exists()
    assert not (folder / 'run_summary.json').exists()
