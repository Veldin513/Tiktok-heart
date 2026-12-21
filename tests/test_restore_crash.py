"""Hard-stop only a disposable child using synthetic profile and scheduler data."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from legacy_profiles import legacy_installation

from yara_app.native_login import browser_lease
from yara_app.profile_vault import browser_vault_status
from yara_app.project_adapter import ProjectAdapter, WorkerStatus
from yara_app.restore_transaction import MARKER, RestorePending

_CHILD = """
import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from yara_app import native_login, project_adapter
from yara_app.project_adapter import ProjectAdapter, WorkerStatus
from yara_app.restore_transaction import RestoreTransaction

root = Path(os.environ['YARA_BASE_DIR'])
backup, point = sys.argv[2:]
ProjectAdapter.get_worker_status = ProjectAdapter.get_telegram_bot_status = lambda self: WorkerStatus(False, None)
project_adapter.chrome_profile_running = native_login.chrome_profile_running = lambda path: False
rename = Path.rename
record = RestoreTransaction._record

def interrupt(path, target):
    result = rename(path, target)
    if ((point == 'browser_off' and path.name == 'user_data' and target.name.startswith('previous_'))
        or (point == 'browser_new' and target.name == 'user_data' and 'new' in path.parts)
        or (point == 'state_new' and target.name == 'session_validation.json')
        or (point == 'global_off' and path == root / 'control/control_state.json')
        or (point == 'rollback' and target.name.startswith('failed_'))):
        os._exit(73)
    return result

def checkpoint(self, phase, items=None):
    record(self, phase, items)
    if phase == point:
        os._exit(73)

Path.rename = interrupt
RestoreTransaction._record = checkpoint
adapter = ProjectAdapter(root)
if point != 'rollback':
    adapter.restore_auth_backup('alpha', backup, include_global=point == 'global_off')
"""


def crash(app, backup, point):
    result = subprocess.run(
        [sys.executable, '-I', '-B', '-c', _CHILD, Path(__file__).resolve().parents[1], backup, point],
        env={**os.environ, 'YARA_BASE_DIR': str(app.base_dir), 'TG_DISABLE_NOTIFICATIONS': '1'},
        cwd=app.base_dir, capture_output=True, timeout=30, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
    )
    assert result.returncode == 73, result.stderr.decode(errors='replace')
    assert (app.control_dir / MARKER).is_file()


def put(root, name, value):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value, encoding='utf8')
    return path


@pytest.fixture
def prepared(tmp_path, monkeypatch):
    monkeypatch.setenv('HEART_KEYS_DIR', str(tmp_path / 'test_keys'))
    monkeypatch.setattr(Path, 'home', lambda: tmp_path / 'home')
    monkeypatch.setattr('yara_app.project_adapter.chrome_profile_running', lambda path: False)
    monkeypatch.setattr('yara_app.native_login.chrome_profile_running', lambda path: False)
    for name in ('get_worker_status', 'get_telegram_bot_status'):
        monkeypatch.setattr(ProjectAdapter, name, lambda self: WorkerStatus(False, None))
    app = ProjectAdapter(tmp_path / 'installed')
    app.ensure_runtime_files()
    put(app.control_dir, 'profiles.json', json.dumps({'alpha': [], 'beta': []}))
    app.update_control_state({'active_profile': 'alpha'})
    root = app._bot_profile_root('alpha')
    login = put(root, 'browser/user_data/Local State', 'old')
    check = put(root, 'state/session_validation.json', '{"valid":true}')
    put(root, 'state/last_send_a.txt', '100')
    put(root, 'artifacts/run_history.jsonl', '{"run_id":"old"}')
    put(root, 'state/only_in_backup.json', '{}')
    name = app.create_auth_backup('alpha')['name']
    (root / 'state/only_in_backup.json').unlink()
    login.write_text('current')
    check.write_text('{"valid":false}')
    app.update_control_state({'active_profile': 'beta'})
    keep = [
        put(root, 'state/last_send_a.txt', '5000'),
        put(root, 'state/stats_a.txt', '42'),
        put(root, 'state/target_send_guards/a.json', '{"status":"unconfirmed"}'),
        put(root, 'state/recipient_holds/a.json', '{"at":123}'),
        put(root, 'artifacts/run_history.jsonl', '{"run_id":"latest"}'),
        put(root, 'logs/worker.log', 'latest'),
        put(app._bot_profile_root('beta'), 'browser/user_data/Local State', 'other'),
        app.control_state_path,
    ]
    return app, name, root, {path: path.read_bytes() for path in keep}


@pytest.mark.parametrize('point', ['discard', 'swapping', 'browser_off', 'browser_new', 'state_new',
                                   'global_off', 'rollback', 'committed'])
def test_profile_restore_process_crash(prepared, point):
    app, name, root, keep = prepared
    crash(app, name, 'state_new' if point == 'rollback' else point)
    if point == 'rollback':
        crash(app, name, 'rollback')
    restarted = ProjectAdapter(app.base_dir)
    committed = point == 'committed'
    assert ('завершено' if committed else 'прервалось') in restarted.restore_notice
    assert (root / 'browser/user_data/Local State').read_text() == ('old' if committed else 'current')
    assert json.loads((root / 'state/session_validation.json').read_text())['valid'] is committed
    assert (root / 'state/only_in_backup.json').exists() == committed
    assert all(path.read_bytes() == value for path, value in keep.items())
    assert not list((app.base_dir / 'backups').glob('auth_restore_*'))
    assert not (app.control_dir / MARKER).exists()
    assert not ProjectAdapter(app.base_dir).restore_notice
    assert (root / 'logs/auth_debug.log').read_text('utf8').count(restarted.restore_notice) == 1


def test_recovery_stops_on_conflict_and_retries(prepared):
    app, name, root, _ = prepared
    crash(app, name, 'browser_off')
    replacement = put(root, 'browser/user_data/Local State', 'manual')
    with pytest.raises(RestorePending):
        ProjectAdapter(app.base_dir)
    with pytest.raises(RuntimeError, match='прервано'), browser_lease(root / 'browser'):
        pytest.fail('must not launch with a partial restore')
    assert replacement.read_text() == 'manual'
    original, = (app.base_dir / 'backups').glob('auth_restore_*/previous_*/Local State')
    assert original.read_text() == 'current'
    replacement.parent.rename(root / 'saved-manual')
    assert ProjectAdapter(app.base_dir).restore_notice
    assert replacement.read_text() == 'current'


@pytest.mark.skipif(os.name != 'nt', reason='Windows DPAPI')
@pytest.mark.parametrize('point', ['browser_off', 'browser_new', 'committed'])
def test_protected_restore_reseals_after_restart(prepared, point):
    app, name, root, _ = prepared
    legacy_installation(app)
    browser = root / 'browser'
    assert browser_vault_status(browser)['sealed']
    crash(app, name, point)
    assert ProjectAdapter(app.base_dir).restore_notice
    assert browser_vault_status(browser)['sealed']
    assert not (browser / 'user_data').exists()
    assert not list((app.base_dir / 'backups').glob('auth_restore_*'))
    with browser_lease(browser):
        assert (browser / 'user_data/Local State').read_text() == ('old' if point == 'committed' else 'current')


def test_interrupted_restore_keeps_manual_edits_inside_browser(prepared):
    app, name, root, _ = prepared
    crash(app, name, 'browser_new')
    changed = put(root, 'browser/user_data/Local State', 'manually changed after crash')
    with pytest.raises(RestorePending, match='изменились'):
        ProjectAdapter(app.base_dir)
    assert changed.read_text() == 'manually changed after crash'
    original, = (app.base_dir / 'backups').glob('auth_restore_*/previous_*/Local State')
    assert original.read_text() == 'current'


def test_corrupt_marker_never_discards_previous_login(prepared):
    app, name, _, _ = prepared
    crash(app, name, 'browser_off')
    marker = app.control_dir / MARKER
    original = marker.read_bytes()
    marker.write_bytes(original.replace(b'swapping', b'committed'))
    with pytest.raises(RestorePending):
        ProjectAdapter(app.base_dir)
    saved, = (app.base_dir / 'backups').glob('auth_restore_*/previous_*/Local State')
    assert saved.read_text() == 'current'
    marker.write_bytes(original)
    assert ProjectAdapter(app.base_dir).restore_notice


def scheduled_start(app, *options):
    project = Path(__file__).resolve().parents[1]
    scripts = app.base_dir / 'scripts'
    windows = scripts / 'windows'
    windows.mkdir(parents=True, exist_ok=True)
    launcher = windows / 'start_worker.ps1'
    launcher.write_bytes((project / 'scripts/windows/start_worker.ps1').read_bytes())
    put(scripts, 'start_worker_once.py', f"import sys\nsys.path.insert(0, {str(project)!r})\n" + """
from pathlib import Path
from scripts import start_worker_once as starter
from yara_app import native_login, project_adapter
from yara_app.project_adapter import ProjectAdapter, WorkerStatus

def offline(event, args):
    if event in ('subprocess.Popen', 'socket.connect'):
        raise AssertionError('no external calls')

def start(self, key):
    with (self.base_dir / 'launch.txt').open('x') as stream:
        stream.write(key)
    return WorkerStatus(True, 123)

sys.addaudithook(offline)
starter.PROJECT_ROOT = Path.cwd()
ProjectAdapter.get_worker_status = lambda self: WorkerStatus(False, None)
ProjectAdapter.start_profile_worker = start
project_adapter.chrome_profile_running = native_login.chrome_profile_running = lambda path: False
raise SystemExit(starter.main())
""")
    return subprocess.run(
        ['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', str(launcher), *options],
        cwd=app.base_dir, capture_output=True, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW,
        env={**os.environ, 'YARA_PYTHON': sys.executable, 'YARA_BASE_DIR': str(app.base_dir),
             'TG_DISABLE_NOTIFICATIONS': '1', 'TG_TOKEN': '', 'TG_CHAT_IDS': ''},
    )


@pytest.mark.skipif(os.name != 'nt', reason='PowerShell startup wrapper')
@pytest.mark.parametrize('bad_file', ['lost', 'corrupt'])
def test_windows_recovery_keeps_settings_safe_until_selected(tmp_path, bad_file):
    app = ProjectAdapter(tmp_path)
    app.ensure_runtime_files()
    put(app.control_dir, 'profiles.json', json.dumps({
        key: [{'name': 'Alice', 'url': '@alice'}] for key in ('alpha', 'beta')
    }))
    app.update_control_state({'active_profile': 'beta', 'dry_run': True})
    original = app.control_state_path.read_bytes()
    if bad_file == 'lost':
        app.control_state_path.unlink()
    else:
        app.control_state_path.write_text('{private-marker')
    result = scheduled_start(app, '-BootForce')
    launch = tmp_path / 'launch.txt'
    assert not launch.exists()
    log = app.common_logs_dir / 'worker_scheduler.log'
    first, = log.read_text('utf8').splitlines()
    assert 'При входе в Windows' in first and 'private-marker' not in first
    if bad_file == 'lost':
        assert result.returncode == 0 and 'пауз' in first
        assert app.get_control_state()['dry_run']
        old = app.worker_queue().snapshot()['resume_token']
        app.set_active_profile_key('beta')
        with pytest.raises(ValueError, match='настройки'):
            app.set_paused(False, expected_token=old)
        app.set_paused(False, expected_token=app.worker_queue().snapshot()['resume_token'])
    else:
        assert result.returncode == 3 and '[ERROR]' in first and 'настройки' in first
        assert app.control_state_path.read_text() == '{private-marker'
        app.control_state_path.write_bytes(original)
    assert scheduled_start(app).returncode == 0
    assert launch.read_text() == 'beta'
    before, after = log.read_text('utf8').splitlines()
    assert before == first and 'По расписанию · beta · Проверка без отправки · Задание запущено' in after


@pytest.mark.skipif(os.name != 'nt', reason='PowerShell startup wrapper')
@pytest.mark.parametrize('point', ['global_off', 'browser_off', 'committed', 'conflict', 'invalid'])
def test_first_scheduled_start_after_restore_crash(prepared, point):
    """Use the Windows entry point, without registering a task or starting any worker."""
    app, name, root, _ = prepared
    put(app.control_dir, 'profiles.json', json.dumps({
        key: [{'name': 'Alice', 'url': '@alice'}] for key in ('alpha', 'beta')
    }))
    app.update_control_state({'active_profile': 'beta', 'dry_run': True})
    crash(app, name, 'browser_off' if point in {'conflict', 'invalid'} else point)
    if point == 'conflict':
        put(root, 'browser/user_data/Local State', 'manual')

    if point == 'invalid':
        (app.control_dir / MARKER).write_text('private-invalid')
    result = scheduled_start(app)
    launch = app.base_dir / 'launch.txt'
    log = (app.common_logs_dir / 'worker_scheduler.log').read_text('utf-8').splitlines()
    assert len(log) == 1
    marker = app.control_dir / MARKER
    if point == 'invalid':
        assert result.returncode == 3 and not launch.exists() and marker.is_file()
        assert log[0].count('Восстановление профиля не завершено') == 1
        assert 'private-invalid' not in log[0]
        return
    if point == 'conflict':
        assert result.returncode != 0 and not launch.exists() and marker.is_file()
        assert (root / 'browser/user_data/Local State').read_text() == 'manual'
        assert '[ERROR]' in log[0] and 'восстановлен' in log[0].lower()
        return
    assert result.returncode == 0 and not marker.exists()
    assert launch.read_text() == 'beta'
    assert 'beta · Проверка без отправки · Задание запущено' in log[0]
    assert (root / 'browser/user_data/Local State').read_text() == ('old' if point == 'committed' else 'current')
    assert (root / 'state/target_send_guards/a.json').read_text() == '{"status":"unconfirmed"}'


@pytest.mark.skipif(os.name != 'nt', reason='legacy Windows protection')
@pytest.mark.parametrize('case', ['healthy', 'unavailable', 'damaged'])
def test_profile_list_repair_from_legacy_encrypted_archive(prepared, monkeypatch, tmp_path, case):
    from yara_app.profile_vault import is_encrypted
    from yara_app.project_adapter import DamagedSettings

    app, _, _, _ = prepared
    app.add_target('alpha', 'Example', '@test_alpha')
    legacy_installation(app)
    original = app._read_json(app.profiles_path, {})
    archive = Path(app.create_auth_backup('alpha')['path'])
    assert is_encrypted(archive)
    if case == 'unavailable':
        monkeypatch.setenv('HEART_KEYS_DIR', str(tmp_path / 'empty_test_keys'))
    elif case == 'damaged':
        with archive.open('r+b') as handle:
            handle.truncate(archive.stat().st_size - 10)
    stored = archive.read_bytes()
    app.profiles_path.write_bytes(b'{damaged-test')
    control = app.control_state_path.read_bytes()
    with pytest.raises(DamagedSettings) as issue:
        app.ensure_runtime_files()
    copy = next(c for c in app.backups.profile_recovery_choices() if c['created'] == archive.stat().st_mtime)
    if case == 'healthy':
        app.recover_damaged_settings(issue.value.revision, profile_copy=copy['id'])
        assert app._read_json(app.profiles_path, {}) == original
        assert b'test_alpha' not in app.profiles_path.read_bytes()
        assert app.get_control_state()['dry_run'] and app.get_control_state()['paused']
    else:
        with pytest.raises(ValueError, match='зашифрованную копию'):
            app.recover_damaged_settings(issue.value.revision, profile_copy=copy['id'])
        assert app.profiles_path.read_bytes() == b'{damaged-test'
        assert app.control_state_path.read_bytes() == control
    assert archive.read_bytes() == stored
