from __future__ import annotations

import json
import shutil
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from app_shell.server import AppShellHandler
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
    monkeypatch.setattr(adapter, 'profile_login_confirmed', lambda _key: False)
    assert checks(service.collect('beta'))['queue']['action'] == 'browser'
    assert path.read_bytes() == before


@pytest.mark.parametrize(('field', 'value', 'description'), [
    ('dry_run', True, 'режим запуска'),
    ('fingerprint', 'obsolete', 'адресаты'),
    ('message_revision', 'obsolete', 'набор сообщений'),
    ('requester', 471011, 'права доступа'),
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
    assert '2 из 3' in delivery['notification'] and 'Фото · доставлено 1 из 3' in delivery['notification']
    assert not delivery['blocking'] and report['status'] == 'ok'
    assert 'private' not in json.dumps(report)


@pytest.mark.parametrize(('stored', 'expected'), [
    ('{broken', 'Итог не удалось прочитать'),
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
    original = Path(__file__).resolve().parents[1]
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
    root = Path(__file__).resolve().parents[1]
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
                assert page.locator('html').get_attribute('data-ui-mode') == 'simple'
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
