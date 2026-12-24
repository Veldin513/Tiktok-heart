"""Only local handler calls and canned responses. Never contact Telegram or TikTok."""
import io
import json

import pytest

from app_shell import server
from yara_app.desktop_operations import desktop_event, desktop_operation
from yara_app.project_adapter import ProjectAdapter, WorkerStatus


@pytest.mark.parametrize(('path', 'data', 'level', 'expected'), [
    ('/api/telegram/check', {'username': 'private'}, 'INFO', 'бот ответил'),
    ('/api/telegram/chats', [], 'INFO', 'чатов не найдено'),
    ('/api/telegram/test', {'delivered_count': 0}, 'ERROR', 'доставка не подтверждена'),
    ('/api/telegram/test', {'delivered_count': 1}, 'INFO', 'доставка подтверждена'),
    ('/api/worker-queue/resume', {'resumed': True}, 'INFO', 'обработка заявок возобновлена'),
    ('/api/worker-queue/cancel', {'removed': 0}, 'INFO', 'нет подходящих заявок'),
    ('/api/checks/run', {'status': 'warning'}, 'WARNING', 'есть замечания'),
    ('/api/checks/run', {'status': 'ok', 'log_saved': False}, 'WARNING', 'не сохранился'),
    ('/api/checks/self-test', {'self_test': {'ok': False}}, 'ERROR', 'самотест не пройден'),
    ('/api/message-pool/backup', {'path': 'private'}, 'INFO', 'копия создана'),
    ('/api/auth-backup', {'path': 'private'}, 'INFO', 'копия создана'),
    ('/api/auth-backup', {'included_count': 2, 'error_count': 1, 'errors': ['private']},
     'WARNING', 'без части файлов'),
    ('/api/auth-backup', {'included_count': 0, 'errors': ['private']}, 'ERROR', 'не попали файлы'),
    ('/api/schedule', {'state': 'unknown'}, 'WARNING', 'не удалось проверить'),
    ('/api/worker-queue/resume', {'resumed': False}, 'ERROR', 'очередь не запустилась'),
    ('/api/project-backup', {'path': 'private'}, 'INFO', 'копия создана'),
    ('/api/prune-browser-backups', {'removed_count': 1, 'auth_backups': {
        'removed': [{'ok': False, 'error': 'private'}]}}, 'WARNING', 'только часть'),
    ('/api/delete-backups', {'removed_count': 0, 'skipped_count': 3}, 'WARNING', 'копии не удалены'),
    ('/api/validate-auth-backup', {'ok': False, 'error': 'private'}, 'ERROR', 'с ошибкой'),
    ('/api/maintenance', {'ok': False, 'error': 'private'}, 'ERROR', 'с ошибкой'),
    ('/api/schedule', {'save_confirmed': False, 'installed': False}, 'WARNING', 'не подтвердила'),
    ('/api/schedule', {'busy': True}, 'WARNING', 'не применены'),
    ('/api/updates/check', {'message': 'private'}, 'WARNING', 'недоступно'),
])
def test_desktop_result_uses_real_status_but_not_raw_values(path, data, level, expected):
    operation = desktop_operation(path, {'profile_key': 'private'})
    message, severity = desktop_event(operation, {'ok': True, 'data': data}, 200)
    assert (severity, expected in message) == (level, True)
    assert 'private' not in message and 'команда обработана' not in message


@pytest.mark.parametrize(('action', 'status', 'result', 'level', 'expected'), [
    ('install', 200, {'message': 'Обновление установлено. Перезапустите приложение.', 'restart_required': True},
     'SUCCESS', 'файлы обновлены'),
    ('install', 200, {'message': 'Перезапустите приложение, чтобы завершить сохранение копии.', 'restart_required': True},
     'WARNING', 'сохранение копии'),
    ('rollback', 200, {'message': 'Прежняя версия восстановлена. Перезапустите приложение.', 'restart_required': True},
     'SUCCESS', 'прежняя версия восстановлена'),
    ('install', 400, {'error': 'Установка не удалась. Прежняя версия восстановлена.'},
     'ERROR', 'прежняя версия восстановлена'),
    ('install', 400, {'error': 'Установка прервана. Проверьте доступ к папке и выполните откат.'},
     'ERROR', 'выполните откат'),
    ('check', 400, {'error': 'Нет связи с GitHub. Проверьте подключение и повторите попытку.'},
     'ERROR', 'нет связи с GitHub'),
    ('rollback', 400, {'error': 'После обновления исходники изменились. Автоматический откат отменён.'},
     'ERROR', 'откат отменён'),
    ('install', 400, {'restart_required': True, 'error': 'private'}, 'ERROR', 'перезапустите приложение'),
    ('rollback', 500, {'restart_required': True, 'error': 'private'}, 'ERROR', 'перезапустите приложение'),
    ('install', 400, {'error': 'Установка не удалась. Прежняя версия восстановлена. private'},
     'ERROR', 'запрос отклонён'),
])
def test_update_event_reports_only_known_safe_results(tmp_path, monkeypatch, action, status, result, level, expected):
    from yara_app.source_updates import UpdateError

    adapter = ProjectAdapter(tmp_path)
    handler = local_handler(adapter, monkeypatch, '/api/updates/' + action, {'token': 'private'})

    def simulate(_path, _payload):
        if status == 200:
            handler._send_json({'ok': True, 'data': {**result, 'rollback_token': 'private'}})
            return
        handler._restart_required = result.get('restart_required', False)
        raise (UpdateError if status == 400 else RuntimeError)(result['error'])

    monkeypatch.setattr(handler, '_handle_update', simulate)
    handler.do_POST()
    line, = adapter.launcher_log_path.read_text('utf8').splitlines()
    assert f'[{level}]' in line and expected in line
    assert 'private' not in line and str(tmp_path) not in line


@pytest.mark.parametrize(('action', 'data', 'level', 'expected'), [
    ('start_worker', {'running': False}, 'ERROR', 'не запустился'),
    ('stop_telegram', {'running': True}, 'ERROR', 'ещё работает'),
    ('set_dry_run', {'dry_run': False}, 'INFO', 'включена отправка сообщений'),
    ('set_dry_run', {'dry_run': True}, 'INFO', 'проверка без отправки'),
])
def test_action_result_follows_response_not_request(action, data, level, expected):
    operation = desktop_operation('/api/action', {'action': action, 'enabled': not data.get('dry_run')})
    message, severity = desktop_event(operation, {'ok': True, 'data': data}, 200)
    assert severity == level and expected in message


def test_specialized_logs_keep_ownership_of_existing_events():
    assert desktop_operation('/api/login/input', {}) is None
    assert desktop_operation('/api/dedicated-login/open', {}) is None
    assert desktop_operation('/api/action', {'action': 'private'}) is None
    for path, action, result in [
        ('/api/worker-queue/cancel', '', {'removed': 2}),
        ('/api/profile-action', 'cancel_queue', {'removed': 1}),
        ('/api/profile-action', 'start', {'queued': True}),
        ('/api/target-action', 'confirm_visible', {'until': 123}),
    ]:
        operation = desktop_operation(path, {'action': action})
        assert desktop_event(operation, {'ok': True, 'data': result}, 200) is None
        assert 'отклонён' in desktop_event(operation, {'ok': False}, 400)[0]


@pytest.mark.parametrize(('result', 'level', 'expected'), [
    ({'ok': True, 'name': 'private'}, 'INFO', 'проверка пройдена'),
    ({'ok': False, 'error': 'private'}, 'ERROR', 'с ошибкой'),
    (ValueError('private'), 'ERROR', 'отклонён'),
    (RuntimeError('private'), 'ERROR', 'ошибка выполнения'),
])
def test_backup_check_posts_one_result_without_profile_or_path(tmp_path, monkeypatch, result, level, expected):
    adapter = ProjectAdapter(tmp_path)
    adapter.create_profile('private')
    handler = local_handler(adapter, monkeypatch, '/api/validate-auth-backup',
                            {'bot_profile_key': 'private', 'name': 'private'})

    def validate(**kwargs):
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(adapter, 'validate_auth_backup', validate)
    handler.do_POST()
    line, = adapter.launcher_log_path.read_text('utf8').splitlines()
    assert f'[{level}] Проверка копии входа' in line and expected in line
    assert 'private' not in line and str(tmp_path) not in line


def local_handler(adapter, monkeypatch, path, payload):
    handler = object.__new__(server.AppShellHandler)
    handler.adapter = adapter
    handler.path = path
    body = json.dumps(payload).encode()
    handler.headers = {'Content-Length': str(len(body))}
    handler.rfile = io.BytesIO(body)
    handler.wfile = io.BytesIO()
    handler.send_response = lambda status: None
    handler.send_header = lambda *args: None
    handler.end_headers = lambda: None
    monkeypatch.setattr(server, 'append_perf_log', lambda *args: None)
    return handler


@pytest.mark.parametrize('action', ['stop_all', 'restart_all'])
def test_stop_errors_match_window_without_duplicate_events(tmp_path, monkeypatch, action):
    adapter = ProjectAdapter(tmp_path)
    payload = {'action': action}
    if action == 'restart_all':
        adapter.ensure_runtime_files()
        adapter.add_target('default', 'Friend', '@test_friend')
        monkeypatch.setattr(adapter, 'profile_login_confirmed', lambda key: True)
        preview = adapter.get_profile_overview('default', compact=True)
        payload.update(profile_key='default', dry_run=preview['dry_run'], launch_revision=preview['launch_revision'])
    handler = local_handler(adapter, monkeypatch, '/api/action', payload)

    def fail():
        raise OSError('private')

    monkeypatch.setattr(adapter, '_cancel_schedule_wait', fail)
    monkeypatch.setattr(adapter, 'stop_worker', fail)
    monkeypatch.setattr(adapter, 'stop_telegram_bot', fail)
    monkeypatch.setattr(adapter, 'start_all', lambda: pytest.fail('must not restart'))
    handler.do_POST()
    result = json.loads(handler.wfile.getvalue())
    line, = adapter.launcher_log_path.read_text('utf8').splitlines()
    assert result['ok'] is False and result['error'] in line
    assert 'private' not in line and '[ERROR]' in line
    assert 'ожидание расписания, отправку, управление Telegram' in line


@pytest.mark.parametrize(('path', 'payload', 'label'), [
    ('/api/target-action', {'action': 'add', 'profile_key': 'hidden', 'target_name': 'private',
                            'profile_url': '@private'}, 'Добавление адресата'),
    ('/api/action', {'action': 'set_dry_run', 'enabled': False}, 'Режим запуска'),
    ('/api/profile-action', {'action': 'create', 'profile_key': 'hidden'}, 'Создание профиля'),
])
def test_busy_run_records_one_actionable_warning(tmp_path, monkeypatch, path, payload, label):
    adapter = ProjectAdapter(tmp_path)
    monkeypatch.setattr(adapter, 'get_worker_status', lambda: WorkerStatus(True, 987654))
    handler = local_handler(adapter, monkeypatch, path, payload)
    statuses = []
    handler.send_response = statuses.append
    handler.do_POST()
    result = json.loads(handler.wfile.getvalue())
    line, = adapter.launcher_log_path.read_text('utf8').splitlines()
    assert statuses == [409]
    assert result['ok'] is False and 'Дождитесь' in result['error']
    assert '[WARNING]' in line and label in line and 'идёт отправка или проверка' in line
    assert all(term not in line + result['error'] for term in ('private', 'hidden', '987654', 'worker'))


@pytest.mark.parametrize('action', ['restart_worker', 'restart_all'])
@pytest.mark.parametrize('change', ['missing', 'mode', 'profile', 'after_stop', 'unchanged'])
def test_desktop_restart_rechecks_consent(tmp_path, monkeypatch, action, change):
    adapter = ProjectAdapter(tmp_path)
    adapter.ensure_runtime_files()
    adapter.add_target('default', 'Friend', '@test_friend')
    adapter.set_dry_run(True)
    monkeypatch.setattr(adapter, 'profile_login_confirmed', lambda key: True)
    preview = adapter.get_profile_overview('default', compact=True)
    payload = {'action': action}
    if change != 'missing':
        payload.update(profile_key='default', dry_run=True, launch_revision=preview['launch_revision'])
    if change == 'mode':
        adapter.set_dry_run(False)
    if change == 'profile':
        adapter.create_profile('second')
        adapter.set_active_profile_key('second')
    calls = []

    def stop():
        calls.append('stop')
        if change == 'after_stop':
            adapter.set_dry_run(False)

    def start():
        calls.append('start')
        assert adapter.get_control_state()['dry_run'] is True
        return WorkerStatus(True, 12)

    monkeypatch.setattr(adapter, 'stop_all' if action == 'restart_all' else 'stop_worker', stop)
    monkeypatch.setattr(adapter, 'start_worker', start)
    monkeypatch.setattr(adapter, 'telegram_bot_ready', lambda: (False, ''))
    monkeypatch.setattr('yara_app.project_adapter.time.sleep', lambda _seconds: None)
    handler = local_handler(adapter, monkeypatch, '/api/action', payload)
    handler.do_POST()
    result = json.loads(handler.wfile.getvalue())
    assert result['ok'] is (change == 'unchanged')
    assert calls == {'unchanged': ['stop', 'start'], 'after_stop': ['stop']}.get(change, [])


@pytest.mark.parametrize('outcome', ['running', 'queued', 'missing', 'error'])
def test_launch_receipt_cannot_start_twice_or_repeat_log(tmp_path, monkeypatch, outcome):
    adapter = ProjectAdapter(tmp_path)
    calls = []

    def launch(*args):
        calls.append(args)
        if outcome == 'error':
            raise RuntimeError('private')
        return WorkerStatus(outcome == 'running', 987654, command=['private'],
                            queued=outcome == 'queued', queue_position=2 if outcome == 'queued' else None)

    monkeypatch.setattr(adapter, 'start_displayed_profile', launch)
    local_server = type('LocalServer', (), {})()
    request_id = 'c0d710576ff342d7ae526949368da6b6'

    def post(check=False):
        path = '/api/launch-result' if check else '/api/profile-action'
        payload = {} if check else {'action': 'start', 'profile_key': 'private', 'launch_revision': 'rev'}
        handler = local_handler(adapter, monkeypatch, path, payload)
        handler.server = local_server
        handler.headers['X-Launch-Id'] = request_id
        handler.do_POST()
        return json.loads(handler.wfile.getvalue())

    if outcome != 'missing':
        first = post()
        assert first['ok'] is (outcome != 'error')
    receipt = post(check=True)
    assert receipt['ok']
    assert receipt['data']['status'] == {'error': 'unknown', 'missing': 'unknown'}.get(outcome, outcome)
    if outcome == 'queued':
        assert receipt['data']['queue_position'] == 2
    assert not any(term in str(receipt) for term in ('private', '987654', request_id))
    assert not post()['ok']
    assert post(check=True) == receipt
    assert len(calls) == int(outcome != 'missing')
    lines = adapter.launcher_log_path.read_text('utf8').splitlines() if adapter.launcher_log_path.exists() else []
    assert len(lines) == int(outcome in {'running', 'error'})
    assert request_id not in str(lines)


@pytest.mark.parametrize('change', ['missing', 'changed', 'valid', 'queue_locked'])
def test_switch_to_shared_uses_preview_and_logs_only_safe_result(tmp_path, monkeypatch, change):
    adapter = ProjectAdapter(tmp_path)
    adapter.ensure_runtime_files()
    personal = adapter.save_profile_messages('default', 'Private text')
    shared = adapter.get_message_pool_snapshot()
    payload = {'profile_key': 'default', 'use_shared': True, 'revision': personal['revision']}
    if change != 'missing':
        payload['shared_revision'] = shared['revision']
    if change == 'changed':
        adapter.save_message_pool_text_raw('Other text')
    if change == 'queue_locked':
        def locked(*args):
            raise PermissionError('private path')
        monkeypatch.setattr(type(adapter.worker_queue()), 'cancel', locked)
    handler = local_handler(adapter, monkeypatch, '/api/profile-messages', payload)
    handler.do_POST()
    result = json.loads(handler.wfile.getvalue())
    accepted = change in {'valid', 'queue_locked'}
    assert result['ok'] is accepted
    assert adapter.get_profile_messages('default')['source'] == ('shared' if accepted else 'personal')
    line, = adapter.launcher_log_path.read_text('utf8').splitlines()
    assert 'Private text' not in line and 'private path' not in line and 'Other text' not in line
    if change == 'valid':
        assert 'общий набор' in line and '[INFO]' in line
    if change == 'queue_locked':
        assert 'очередь' in line and '[WARNING]' in line


@pytest.mark.parametrize('action', ['stop_worker', 'restart_worker', 'restart_all'])
@pytest.mark.parametrize('change', ['ended', 'same_pid', 'new_pid', 'missing_time', 'unchanged', 'another_after_stop'])
def test_control_actions_only_interrupt_the_run_in_the_dialog(tmp_path, monkeypatch, action, change):
    adapter = ProjectAdapter(tmp_path)
    adapter.ensure_runtime_files()
    adapter.add_target('default', 'Friend', '@test_friend')
    monkeypatch.setattr(adapter, 'profile_login_confirmed', lambda key: True)
    preview = adapter.get_profile_overview('default', compact=True)
    payload = {'action': action, 'profile_key': 'default', 'launch_revision': preview['launch_revision'],
               'dry_run': preview['dry_run'], 'worker': {'pid': 42, 'started_at': 10.25}}
    current = {'ended': None, 'same_pid': (42, 30), 'new_pid': (43, 30)}.get(change, (42, 10.25))
    if change == 'missing_time':
        current = (42, None)
        payload['worker']['started_at'] = None
    calls = []

    def status():
        return WorkerStatus(True, current[0], started_at=current[1]) if current else WorkerStatus(False, None)

    def stop():
        nonlocal current
        calls.append('stop')
        current = (77, 50) if change == 'another_after_stop' else None
        return WorkerStatus(False, None)

    def start():
        calls.append('start')
        return WorkerStatus(True, 55)

    monkeypatch.setattr(adapter, 'get_worker_status', status)
    monkeypatch.setattr(adapter, 'stop_all', stop)
    monkeypatch.setattr(adapter, 'stop_worker', stop)
    monkeypatch.setattr(adapter, 'start_worker', start)
    monkeypatch.setattr(adapter, 'telegram_bot_ready', lambda: (False, ''))
    monkeypatch.setattr('yara_app.project_adapter.time.sleep', lambda _seconds: None)
    handler = local_handler(adapter, monkeypatch, '/api/action', payload)
    handler.do_POST()
    result = json.loads(handler.wfile.getvalue())
    expected = []
    if change in {'unchanged', 'another_after_stop'}:
        expected.append('stop')
        if action != 'stop_worker' and change == 'unchanged':
            expected.append('start')
    assert calls == expected
    assert result['ok'] is (change == 'unchanged' or change == 'another_after_stop' and action == 'stop_worker')
    if not result['ok']:
        assert 'запуск' in result['error'].lower()
        assert '[WARNING]' in adapter.launcher_log_path.read_text('utf8')


def test_schedule_selection_uses_profile_key_even_if_labels_match(tmp_path, monkeypatch):
    adapter = ProjectAdapter(tmp_path)
    adapter.control_dir.mkdir(exist_ok=True)
    adapter.profiles_path.write_text('{"beta": {"name": "Same"}, "alpha": {"name": "Same"}}')
    adapter.control_state_path.write_text('{"active_profile": "beta"}')
    request = {"action": "set_active", "profile_key": "alpha", "index": 0}
    handler = local_handler(adapter, monkeypatch, "/api/profile-action", request)
    handler.do_POST()
    assert json.loads(handler.wfile.getvalue())["ok"] is True
    assert adapter.get_control_state()["active_profile"] == "alpha"


@pytest.mark.parametrize("request_data", [
    {"action": "set_active", "index": 1},
    {"action": "toggle", "index": 0},
    {"action": "toggle", "profile_key": "alpha"},
])
def test_old_profile_buttons_cannot_change_reordered_list(tmp_path, monkeypatch, request_data):
    adapter = ProjectAdapter(tmp_path)
    adapter.control_dir.mkdir(exist_ok=True)
    adapter.profiles_path.write_text('{"beta": [], "alpha": []}')
    adapter.control_state_path.write_text('{"active_profile": "beta"}')
    handler = local_handler(adapter, monkeypatch, "/api/profile-action", request_data)
    handler.do_POST()
    result = json.loads(handler.wfile.getvalue())
    assert result["ok"] is False and "профиль" in result["error"]
    assert adapter.get_control_state()["active_profile"] == "beta"
    assert all(profile.enabled for profile in adapter.get_profiles())


def test_pause_request_is_explicit_and_never_toggles_a_newer_pause(tmp_path, monkeypatch):
    adapter = ProjectAdapter(tmp_path)
    adapter.ensure_runtime_files()
    resumes = []
    monkeypatch.setattr(adapter, 'resume_worker_queue', lambda: resumes.append(True) or True)
    adapter.set_paused(True)
    for payload in [{'action': 'set_pause', 'paused': True}, {'action': 'toggle_pause'},
                    {'action': 'set_pause', 'paused': 'false'}]:
        handler = local_handler(adapter, monkeypatch, '/api/action', payload)
        handler.do_POST()
        result = json.loads(handler.wfile.getvalue())
        assert result['ok'] is (payload.get('paused') is True)
        assert adapter.get_control_state()['paused'] and not resumes
    handler = local_handler(adapter, monkeypatch, '/api/action', {'action': 'set_pause', 'paused': False})
    handler.do_POST()
    assert json.loads(handler.wfile.getvalue()) == {'ok': True, 'data': {'paused': False, 'stop_requested': False}}
    assert not adapter.get_control_state()['paused'] and resumes == [True]


@pytest.mark.parametrize('case', ['broken', 'modified', 'fixed', 'profiles', 'missing', 'backup_denied', 'wrong_token'])
def test_rebuild_damaged_controls_preserves_original_and_checks_preview(tmp_path, monkeypatch, case):
    adapter = ProjectAdapter(tmp_path)
    adapter.ensure_runtime_files()
    adapter.add_target('default', 'Friend', '@test_friend')
    profile_bytes = adapter.profiles_path.read_bytes()
    adapter.update_control_state({'paused': False, 'dry_run': False})
    healthy = adapter.control_state_path.read_bytes()
    malformed = b'\xff{private-marker'
    adapter.control_state_path.write_bytes(malformed)
    preview = local_handler(adapter, monkeypatch, '/api/live?fresh=1', {})
    preview.do_GET()
    detail = json.loads(preview.wfile.getvalue())
    assert detail['type'] == 'DamagedSettings' and detail['settings_file'] == 'control'
    assert 'private-marker' not in str(detail)
    token = detail['settings_revision']
    assert token
    if case == 'modified':
        adapter.control_state_path.write_bytes(b'{other-invalid')
    elif case == 'fixed':
        adapter.control_state_path.write_bytes(healthy)
    elif case == 'missing':
        adapter.control_state_path.unlink()
    elif case == 'profiles':
        adapter.profiles_path.write_text('{bad')
    elif case == 'backup_denied':
        (tmp_path / 'backups').write_text('occupied')
    elif case == 'wrong_token':
        token = ''
    before = adapter.control_state_path.read_bytes() if adapter.control_state_path.exists() else None
    handler = local_handler(adapter, monkeypatch, '/api/recover-controls', {'revision': token})
    handler.do_POST()
    result = json.loads(handler.wfile.getvalue())
    assert 'private-marker' not in str(result) and str(tmp_path) not in str(result)
    if case != 'broken':
        assert not result['ok']
        if before is None:
            assert not adapter.control_state_path.exists()
        else:
            assert adapter.control_state_path.read_bytes() == before
        return
    assert result['ok']
    saved, = (tmp_path / 'backups').glob('control_state_damaged_*.json')
    assert saved.read_bytes() == malformed and adapter.profiles_path.read_bytes() == profile_bytes
    restored = adapter.get_control_state()
    assert restored['paused'] and restored['dry_run'] and restored['settings_recovered_at']
    assert 'Исходный файл сохранён' in adapter.launcher_log_path.read_text('utf8')
    again = local_handler(adapter, monkeypatch, '/api/recover-controls', {'revision': token})
    again.do_POST()
    assert not json.loads(again.wfile.getvalue())['ok']
    assert adapter.get_control_state() == restored


@pytest.mark.parametrize('change', ['missing', 'before', 'during', 'unconfirmed', 'success'])
def test_manual_telegram_test_respects_confirmed_recipients(tmp_path, monkeypatch, change):
    adapter = ProjectAdapter(tmp_path)
    config = adapter.telegram_config_path
    config.parent.mkdir(parents=True, exist_ok=True)
    data = {'token': '123456:' + 'example_' * 4, 'allowed_chat_ids': [10101, 20202, 30303]}
    config.write_text(json.dumps(data), 'utf8')
    revision = server.TelegramSetup(adapter).public_settings()['revision']
    calls = []

    def replace_access():
        config.write_text(json.dumps(dict(data, allowed_chat_ids=[10101, 40404])), 'utf8')

    def fake_call(self, method, payload, token=''):
        assert method == 'sendMessage'
        calls.append(payload['chat_id'])
        if change == 'during':
            replace_access()
        if change == 'unconfirmed' and len(calls) == 2:
            raise ValueError('Telegram не подтвердил доставку теста.')
        return {'message_id': 1}

    monkeypatch.setattr(server.TelegramSetup, '_call', fake_call)
    if change == 'before':
        replace_access()
    payload = {} if change == 'missing' else {'revision': revision}
    handler = local_handler(adapter, monkeypatch, '/api/telegram/test', payload)
    handler.do_POST()
    result = json.loads(handler.wfile.getvalue())
    line, = adapter.launcher_log_path.read_text('utf8').splitlines()
    assert all(value not in line for value in (data['token'], '10101', '20202', revision))
    if change in ('before', 'missing'):
        assert calls == [] and not result['ok']
        assert 'заново' in result['error'] and '[ERROR]' in line
    elif change == 'success':
        assert calls == data['allowed_chat_ids'] and result['data']['delivered_count'] == 3
        assert '[INFO]' in line
    else:
        assert calls == ([10101] if change == 'during' else [10101, 20202])
        assert result['data'] == {'delivered_count': 1, 'total_count': 3,
                                  'interrupted': 'settings_changed' if change == 'during' else 'unconfirmed'}
        assert '[WARNING]' in line and '1 из 3' in line


def test_manual_telegram_test_rejects_an_overlapping_request(tmp_path, monkeypatch):
    adapter = ProjectAdapter(tmp_path)
    config = adapter.telegram_config_path
    config.parent.mkdir(parents=True, exist_ok=True)
    data = {'token': '123456:' + 'example_' * 4, 'allowed_chat_ids': [10101, 20202]}
    config.write_text(json.dumps(data), 'utf8')
    payload = {'revision': server.TelegramSetup(adapter).public_settings()['revision']}
    calls, overlap = [], []

    def submit():
        handler = local_handler(adapter, monkeypatch, '/api/telegram/test', payload)
        handler.do_POST()
        return json.loads(handler.wfile.getvalue())

    def send(self, method, body, token):
        calls.append(body['chat_id'])
        if len(calls) == 1:
            overlap.append(submit())
        return {'message_id': 1}

    monkeypatch.setattr(server.TelegramSetup, '_call', send)
    assert submit()['data'] == {'delivered_count': 2}
    assert calls == data['allowed_chat_ids']
    assert not overlap[0]['ok'] and 'уже' in overlap[0]['error']
    assert submit()['data'] == {'delivered_count': 2}
    assert calls == data['allowed_chat_ids'] * 2
