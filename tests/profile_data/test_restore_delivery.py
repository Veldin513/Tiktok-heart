"""Restore only synthetic local profiles. No browser, worker or network required."""
from __future__ import annotations

import json
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from yara_app.fileio import file_lock
from yara_app.project_adapter import ProjectAdapter, WorkerStatus
from yara_app.run_activity import profile_activity
from yara_app.ttbot.models import safe_name_key


def write(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value if isinstance(value, str) else json.dumps(value), encoding='utf-8')


@pytest.fixture
def app(tmp_path, monkeypatch):
    adapter = ProjectAdapter(tmp_path)
    adapter.ensure_runtime_files()
    write(adapter.profiles_path, {key: [{'name': 'Alice', 'url': '@alice'}] for key in ('alpha', 'beta')})
    adapter.update_control_state({'active_profile': 'beta'})
    monkeypatch.setattr(ProjectAdapter, 'get_worker_status', lambda _: WorkerStatus(running=False, pid=None))
    monkeypatch.setattr(ProjectAdapter, 'get_telegram_bot_status', lambda _: WorkerStatus(running=False, pid=None))
    monkeypatch.setattr('yara_app.project_adapter.chrome_profile_running', lambda _: False)
    return adapter


def record(root, run_id, at, status):
    item = {'profile_name': 'alpha', 'run_id': run_id, 'timestamp': at,
            'completed_at': at, 'status': status, 'event': 'run_finished'}
    write(root / 'artifacts/run_state.json', item)
    write(root / 'artifacts/run_summary.json', item)
    write(root / 'artifacts/run_history.jsonl', json.dumps(item) + '\n')
    write(root / 'logs/last-event.txt', run_id)


def test_old_login_backup_keeps_current_delivery_and_history(app):
    root = app._bot_profile_root('alpha')
    other = app._bot_profile_root('beta')
    name = safe_name_key('Alice')
    browser = root / 'browser/user_data/Local State'
    stamp = root / 'state' / f'last_send_{name}.txt'
    streak = root / 'state' / f'stats_{name}.txt'
    guard = root / 'state/target_send_guards' / (name + '.json')
    hold = app._recipient_hold_path('alpha', {'url': '@alice'})
    now = time.time()
    write(browser, 'old login')
    write(stamp, str(now - 100000))
    write(streak, '1|2026-01-01')
    write(guard, {'status': 'sent', 'sent_at': now - 100000})
    write(root / 'state/session_validation.json', {'valid': True})
    record(root, 'a' * 32, now - 100000, 'skipped')
    backup = app.create_auth_backup('alpha')
    write(browser, 'current login')
    write(stamp, str(now))
    write(streak, '9|2026-01-09')
    write(guard, {'status': 'unconfirmed', 'started_at': now})
    write(hold, {'status': 'unconfirmed'})
    write(root / 'state/session_import_required.json', {'required': True})
    record(root, 'b' * 32, now, 'stopped')
    write(other / 'state' / f'last_send_{name}.txt', str(now - 12))
    write(other / 'artifacts/run_history.jsonl', 'beta history')
    protected = [stamp, streak, guard, hold, root / 'artifacts/run_history.jsonl',
                 root / 'artifacts/run_state.json', root / 'artifacts/run_summary.json',
                 root / 'logs/last-event.txt', other / 'state' / f'last_send_{name}.txt',
                 other / 'artifacts/run_history.jsonl', app.profiles_path]
    original = {path: path.read_bytes() for path in protected}
    result = app.restore_auth_backup('alpha', backup['name'])
    assert result['ok'] and browser.read_text() == 'old login'
    assert not (root / 'state/session_import_required.json').exists()
    assert app.get_target_state('Alice', 'alpha')['delivery_unconfirmed']
    assert app.get_target_state('Alice', 'alpha')['streak_count'] == 9
    for path, data in original.items():
        assert path.read_bytes() == data, path.name
    latest, = profile_activity(app, 'alpha')['runs']
    assert latest['run_id'] == app.get_current_run_snapshot('alpha')['run_id'] == 'b' * 32
    assert app.get_control_state()['active_profile'] == 'beta'
    assert result['preserved_count'] >= 7
    assert app.validate_auth_backup('alpha', result['pre_restore_backup']['name'], deep=True)['ok']


def test_restore_does_not_revive_cleared_guard_or_old_summary(app):
    root = app._bot_profile_root('alpha')
    guard = root / 'state/target_send_guards/old.json'
    write(guard, {'status': 'unconfirmed'})
    write(root / 'browser/user_data/Local State', 'backup')
    write(root / 'artifacts/run_summary.json', {'run_id': 'a' * 32})
    backup = app.create_auth_backup('alpha')
    guard.unlink()
    write(root / 'artifacts/run_state.json', {'run_id': 'b' * 32, 'status': 'stopped'})
    (root / 'artifacts/run_summary.json').unlink()
    app.restore_auth_backup('alpha', backup['name'])
    assert not guard.exists()
    assert not (root / 'artifacts/run_summary.json').exists()


def test_restore_into_empty_profile_recovers_delivery_records(app):
    root = app._bot_profile_root('alpha')
    key = safe_name_key('Alice')
    write(root / 'state/target_send_guards' / (key + '.json'), {'status': 'unconfirmed'})
    write(root / 'state' / f'stats_{key}.txt', '7|2026-01-07')
    record(root, 'a' * 32, time.time(), 'stopped')
    backup = app.create_auth_backup('alpha')
    empty = ProjectAdapter(app.base_dir / 'empty')
    empty.ensure_runtime_files()
    write(empty.profiles_path, {'alpha': [{'name': 'Alice', 'url': '@alice'}]})
    folder = empty.base_dir / 'backups/auth'
    folder.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(backup['path'], folder / backup['name'])
    assert empty.restore_auth_backup('alpha', backup['name'])['ok']
    assert empty.get_target_state('Alice', 'alpha')['delivery_unconfirmed']
    assert empty.get_target_state('Alice', 'alpha')['streak_count'] == 7
    assert profile_activity(empty, 'alpha')['runs'][0]['run_id'] == 'a' * 32


def test_restore_reserves_launch_slot_until_files_are_in_place(app, monkeypatch):
    root = app._bot_profile_root('alpha')
    write(root / 'browser/user_data/Local State', 'old')
    backup = app.create_auth_backup('alpha')
    validate = app.backups.validate_auth_backup
    def available():
        try:
            with file_lock(app.control_dir / 'worker_launch', timeout=0):
                return True
        except TimeoutError:
            return False
    def observe(*args, **kwargs):
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert not pool.submit(available).result(timeout=3)
        return validate(*args, **kwargs)
    monkeypatch.setattr(app.backups, 'validate_auth_backup', observe)
    app.restore_auth_backup('alpha', backup['name'])
    assert available()


def test_replaced_archive_cannot_be_restored_or_deleted_from_a_stale_dialog(app):
    from app_shell.server import AppShellHandler

    root = app._bot_profile_root('alpha')
    login = root / 'browser/user_data/Local State'
    write(login, 'snapshot')
    backup = app.create_auth_backup('alpha')
    item, = app.browser_profile_summary('alpha')['latest_auth_backups']
    assert item['revision']
    write(login, 'current')
    path = Path(backup['path'])
    with path.open('ab') as stream:
        stream.write(b'updated')
    handler = object.__new__(AppShellHandler)
    handler.adapter = app
    handler._send_json = lambda *_: pytest.fail('A stale request should be rejected')
    payload = {'name': item['name'], 'revision': item['revision'], 'bot_profile_key': 'alpha'}
    with pytest.raises(ValueError, match='изменилась'):
        handler._dispatch_command("/api/restore-auth-backup", payload)
    with pytest.raises(ValueError, match='общие настройки'):
        handler._dispatch_command("/api/restore-auth-backup", {**payload, 'include_global': 'false'})
    result = app.delete_selected_backups('alpha', [item])
    assert result['removed_count'] == 0 and result['skipped'][0]['reason'] == 'changed'
    assert path.is_file() and login.read_text() == 'current'
    assert len(app.backups.auth_backup_files('alpha')) == 1


def test_restore_failure_rolls_back_and_removes_unpacked_files(app, monkeypatch):
    root = app._bot_profile_root('alpha')
    browser = root / 'browser/user_data/Local State'
    validation = root / 'state/session_validation.json'
    write(browser, 'old')
    write(validation, {'valid': True})
    backup = app.create_auth_backup('alpha')
    write(browser, 'new')
    write(validation, {'valid': False})
    guard = root / 'state/target_send_guards/one.json'
    write(guard, {'status': 'unconfirmed'})
    rename = Path.rename
    def fail_install(path, target):
        if path.name == validation.name and target == validation and 'new' in path.parts:
            raise OSError('storage unavailable')
        return rename(path, target)
    monkeypatch.setattr(Path, 'rename', fail_install)
    with pytest.raises(RuntimeError, match='отменено'):
        app.restore_auth_backup('alpha', backup['name'])
    assert browser.read_text() == 'new' and json.loads(validation.read_text()) == {'valid': False}
    assert guard.exists()
    assert not list((app.base_dir / 'backups').glob('auth_restore_*'))
    log = (root / 'logs/auth_debug.log').read_text(encoding='utf-8')
    assert log.count('Не удалось восстановить копию') == 1 and 'storage unavailable' not in log


def test_failed_rollback_retains_the_original_files(app, monkeypatch):
    root = app._bot_profile_root('alpha')
    login = root / 'browser/user_data/Local State'
    write(login, 'old')
    backup = app.create_auth_backup('alpha')
    write(login, 'new')
    rename = Path.rename
    def fail_swap(path, target):
        if target == login.parent:
            raise PermissionError('occupied')
        return rename(path, target)
    monkeypatch.setattr(Path, 'rename', fail_swap)
    with pytest.raises(RuntimeError, match='завершить откат'):
        app.restore_auth_backup('alpha', backup['name'])
    original, = (app.base_dir / 'backups').glob('auth_restore_*/previous_*/Local State')
    assert original.read_text() == 'new'


def test_browser_only_restore_clears_stale_login_checks_but_keeps_review(app):
    root = app._bot_profile_root('alpha')
    write(root / 'browser/user_data/Local State', 'snapshot')
    backup = app.create_auth_backup('alpha')
    write(root / 'state/session_validation.json', {'valid': True})
    write(root / 'state/auth_backoff.json', {'required': True})
    guard = root / 'state/target_send_guards' / (safe_name_key('Alice') + '.json')
    now = time.time()
    write(guard, {'status': 'reviewed', 'reviewed_at': now, 'until': now + 5000})
    result = app.restore_auth_backup('alpha', backup['name'])
    assert result['browser_restored']
    assert not (root / 'state/session_validation.json').exists()
    assert not (root / 'state/auth_backoff.json').exists()
    assert app.get_target_state('Alice', 'alpha')['reviewed_pause']
    assert (root / 'logs/auth_debug.log').read_text(encoding='utf-8').count('Восстановление из резервной копии') == 1


def test_old_pending_log_is_not_replayed_into_current_journal(app):
    from yara_app.journal_writer import append_event

    root = app._bot_profile_root('alpha')
    log = root / 'logs/tiktok_bot.log'
    write(root / 'browser/user_data/Local State', 'snapshot')
    write(log, 'old history\n')
    pending = log.with_name(log.name + '.pending')
    write(pending, 'pending event\n')
    backup = app.create_auth_backup('alpha')
    pending.unlink()
    write(log, 'old history\npending event\nnewer event\n')
    app.restore_auth_backup('alpha', backup['name'])
    append_event(log, 'after restore')
    contents = log.read_text(encoding='utf-8')
    assert contents.count('pending event') == 1
    assert 'newer event' in contents and 'after restore' in contents


def test_private_backup_recovers_missing_profile_logs_without_browser_debug(app):
    root = app._bot_profile_root('alpha')
    log = root / 'logs/tiktok_bot.log'
    write(log, 'local event\n')
    write(root / 'browser/user_data/Local State', 'snapshot')
    browser_log = root / 'browser/user_data/Default/debug.log'
    write(browser_log, 'irrelevant browser output')
    backup = app.create_auth_backup('alpha')
    log.unlink()
    result = app.restore_auth_backup('alpha', backup['name'])
    assert result['ok'] and log.read_text() == 'local event\n'
    assert not browser_log.exists()


def test_missing_delivery_folder_can_be_recovered_without_replacing_live_history(app):
    root = app._bot_profile_root('alpha')
    guard = root / 'state/target_send_guards' / (safe_name_key('Alice') + '.json')
    write(guard, {'status': 'unconfirmed'})
    record(root, 'a' * 32, time.time() - 1500, 'failed')
    backup = app.create_auth_backup('alpha')
    guard.unlink()
    guard.parent.rmdir()
    record(root, 'b' * 32, time.time(), 'skipped')
    app.restore_auth_backup('alpha', backup['name'])
    assert app.get_target_state('Alice', 'alpha')['delivery_unconfirmed']
    latest, = profile_activity(app, 'alpha')['runs']
    assert latest['run_id'] == 'b' * 32


@pytest.mark.parametrize('interrupted', [False, True])
def test_retry_after_interrupted_data_restore_does_not_skip_unconfirmed_delivery(app, monkeypatch, interrupted):
    class PowerLoss(BaseException):
        pass

    root = app._bot_profile_root('alpha')
    guard = root / 'state/target_send_guards' / (safe_name_key('Alice') + '.json')
    hold = root / 'state/recipient_holds/kept.json'
    write(guard, {'status': 'unconfirmed'})
    write(hold, {'status': 'unconfirmed'})
    backup = app.create_auth_backup('alpha')
    for path in (guard, hold):
        path.unlink()
        path.parent.rmdir()
    validation = root / 'state/session_validation.json'
    write(validation, {'valid': False})
    other = app._bot_profile_root('beta') / 'state/session_validation.json'
    write(other, {'valid': True})
    settings = {path: path.read_bytes() for path in (validation, other, app.control_state_path, app.profiles_path)}
    original = Path.rename

    def fail_install(path, target):
        result = original(path, target)
        if 'new' in path.parts and root / 'state' in target.parents:
            raise PowerLoss if interrupted else OSError('storage unavailable')
        return result

    with monkeypatch.context() as patch:
        patch.setattr(Path, 'rename', fail_install)
        with pytest.raises(PowerLoss if interrupted else RuntimeError):
            app.restore_auth_backup('alpha', backup['name'])
    restarted = ProjectAdapter(app.base_dir)
    assert not guard.exists() and not hold.exists()
    assert restarted.restore_auth_backup('alpha', backup['name'])['ok']
    assert restarted.get_target_state('Alice', 'alpha')['delivery_unconfirmed']
    assert json.loads(hold.read_text()) == {'status': 'unconfirmed'}
    assert {path: path.read_bytes() for path in settings} == settings


def test_restoring_browser_does_not_remove_unrelated_profile_state(app):
    root = app._bot_profile_root('alpha')
    write(root / 'browser/user_data/Local State', 'snapshot')
    write(root / 'state/session_validation.json', {'valid': True})
    backup = app.create_auth_backup('alpha')
    kept = root / 'state/profile_option.json'
    write(kept, {'keep': True})
    write(root / 'state/session_validation.json', {'valid': False})
    app.restore_auth_backup('alpha', backup['name'])
    assert json.loads(kept.read_text()) == {'keep': True}
    assert json.loads((root / 'state/session_validation.json').read_text()) == {'valid': True}


def test_interrupted_global_restore_recovers_settings_before_reading_active_profile(app, monkeypatch):
    class PowerLoss(BaseException):
        pass

    root = app._bot_profile_root('alpha')
    login = root / 'browser/user_data/Local State'
    other = app._bot_profile_root('beta') / 'browser/user_data/Local State'
    write(login, 'snapshot')
    app.update_control_state({'active_profile': 'alpha', 'paused': False})
    backup = app.create_auth_backup('alpha')
    write(login, 'current')
    write(other, 'separate')
    write(app.profiles_path, {'alpha': [], 'beta': [{'name': 'New', 'url': '@new'}]})
    app.update_control_state({'active_profile': 'beta', 'paused': True})
    saved = {path: path.read_bytes() for path in (login, other, app.control_state_path, app.profiles_path)}
    original = Path.rename

    def interrupt(path, target):
        result = original(path, target)
        if target == app.control_state_path and 'new' in path.parts:
            raise PowerLoss
        return result

    with monkeypatch.context() as patch:
        patch.setattr(Path, 'rename', interrupt)
        with pytest.raises(PowerLoss):
            app.restore_auth_backup('alpha', backup['name'], include_global=True)
    assert app.control_state_path.read_bytes() != saved[app.control_state_path]
    restored = ProjectAdapter(app.base_dir)
    assert {path: path.read_bytes() for path in saved} == saved
    assert restored.get_control_state()['active_profile'] == 'beta'
    assert restored.get_control_state()['paused']


def test_data_only_archive_cannot_confirm_a_different_browser_session(app):
    root = app._bot_profile_root('alpha')
    login = root / 'browser/user_data/Local State'
    validation = root / 'state/session_validation.json'
    write(validation, {'valid': True})
    write(root / 'state/stats_sample.txt', '7|2026-01-07')
    backup = app.create_auth_backup('alpha')
    write(validation, {'valid': False})
    write(login, 'current')
    required = root / 'state/session_import_required.json'
    write(required, {'required': True})
    result = app.restore_auth_backup('alpha', backup['name'])
    assert not result['browser_restored']
    assert login.read_text() == 'current'
    assert required.exists() and json.loads(validation.read_text()) == {'valid': False}


def test_restore_never_replays_archive_pending_rows_over_current_runs(app):
    root = app._bot_profile_root('alpha')
    write(root / 'browser/user_data/Local State', 'snapshot')
    pending = root / 'artifacts/run_history.jsonl.pending'
    write(pending, '{"event":"run_finished","status":"failed"}\n')
    backup = app.create_auth_backup('alpha')
    pending.unlink()
    record(root, 'a' * 32, 500, 'skipped')
    app.restore_auth_backup('alpha', backup['name'])
    assert not pending.exists()
