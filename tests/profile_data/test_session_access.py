"""Synthetic Windows profile migration. Never open a live browser or send a request."""
import json
import os
from pathlib import Path

import pytest

from scripts import session_access as access
from tests import ROOT
from tests.support.legacy_profiles import legacy_installation
from yara_app import profile_keys as keys
from yara_app.fileio import atomic_write_text, read_json
from yara_app.profile_vault import browser_vault_status, is_encrypted, vault_path
from yara_app.project_adapter import ProjectAdapter

pytestmark = pytest.mark.skipif(os.name != 'nt', reason='Windows machine-scoped DPAPI')


@pytest.fixture
def old_install(tmp_path, monkeypatch):
    monkeypatch.setenv('HEART_KEYS_DIR', str(tmp_path / 'old-user'))
    monkeypatch.setattr(Path, 'home', lambda: tmp_path / 'test-home')
    monkeypatch.setattr('yara_app.native_login.chrome_profile_running', lambda *_: False)
    monkeypatch.setattr(access, 'chrome_profile_running', lambda *_: False)
    monkeypatch.setattr(keys, 'SCRYPT_N', 1024)
    app = ProjectAdapter(tmp_path / 'app')
    app.ensure_runtime_files()
    browser = app._bot_profile_root('default') / 'browser'
    sample = browser / 'user_data/Default/Preferences'
    sample.parent.mkdir(parents=True, exist_ok=True)
    sample.write_text('simulated-session')
    legacy_installation(app)
    assert is_encrypted(vault_path(browser)) and not sample.exists()
    return app, browser, sample


def test_machine_migration_only_rewrites_settings_and_never_uses_old_account_afterward(old_install, monkeypatch, tmp_path):
    app, browser, sample = old_install
    manager = keys.ProfileProtection(app.base_dir)
    key = manager.key()
    saved = vault_path(browser).read_bytes()
    settings = read_json(app.profiles_path, {})
    original = app.profiles_path.read_bytes()
    assert json.loads(original)['format'] == keys.CONFIG_FORMAT
    access.migrate_settings(app.base_dir)
    (backup,) = (app.base_dir / 'backups').glob('session-migration-*')
    assert (backup / 'profiles.encrypted').read_bytes() == original
    assert json.loads(app.profiles_path.read_bytes()) == settings
    assert saved == vault_path(browser).read_bytes()
    monkeypatch.setenv('HEART_KEYS_DIR', str(tmp_path / 'other-user'))
    assert manager.key() == key and manager.status()['automatic']
    assert 'уже перенесены' in access.migrate_settings(app.base_dir)
    atomic_write_text(app.profiles_path, json.dumps(settings))
    assert json.loads(app.profiles_path.read_bytes()) == settings
    values = iter(['1', 'no'])
    with pytest.raises(keys.ProtectionError):
        access.access_session(app.base_dir, lambda prompt: next(values))
    assert not sample.exists()

    answers = iter(['1', 'veldin'])

    def maintenance(_):
        answer = next(answers, None)
        if answer is None:
            assert sample.read_text() == 'simulated-session'
            sample.write_text('updated')
        return answer

    access.access_session(app.base_dir, maintenance)
    assert not sample.exists() and browser_vault_status(browser)['sealed']
    assert vault_path(browser).read_bytes() != saved
    log = (browser.parent / 'logs/auth_debug.log').read_text('utf8')
    assert 'veldin' not in log and 'simulated-session' not in log


def test_other_binding_cannot_open_vault_even_with_confirmation_word(old_install, monkeypatch):
    app, browser, sample = old_install
    saved = vault_path(browser).read_bytes()
    monkeypatch.setattr(keys, '_device_binding', lambda: b'first')
    access.migrate_settings(app.base_dir, require_tpm=True)
    monkeypatch.setattr(keys, '_device_binding', lambda: b'second')
    values = iter(['1', 'veldin'])
    with pytest.raises(keys.ProtectionError):
        access.access_session(app.base_dir, lambda prompt: next(values))
    assert not sample.exists() and vault_path(browser).read_bytes() == saved


def test_interactive_migration_resumes_after_interruption_only_with_consent(old_install, monkeypatch):
    app, browser, _ = old_install
    manager = keys.ProfileProtection(app.base_dir)
    initial = read_json(app.profiles_path)
    original = app.profiles_path.read_bytes()
    sealed = vault_path(browser).read_bytes()
    write = access.atomic_write_text

    def interrupt(path, text):
        if path == app.profiles_path:
            raise KeyboardInterrupt
        write(path, text)

    monkeypatch.setattr(access, 'ROOT', app.base_dir)
    monkeypatch.setattr(access.sys, 'argv', ['session_access.py'])
    monkeypatch.setattr(access, 'access_session', lambda *_: pytest.fail('must complete pending migration first'))
    monkeypatch.setattr(access, 'atomic_write_text', interrupt)
    answers = iter(['ДА', '', 'ДА'])
    monkeypatch.setattr('builtins.input', lambda _: next(answers))
    assert access.main() == 1
    assert manager.config()['version'] == 2 and app.profiles_path.read_bytes() == original
    assert read_json(app.profiles_path) == initial
    monkeypatch.setattr(access, 'atomic_write_text', write)
    assert access.main() == 0
    assert app.profiles_path.read_bytes() == original
    assert access.main() == 0
    assert json.loads(app.profiles_path.read_bytes()) == initial
    assert vault_path(browser).read_bytes() == sealed


def test_transfer_keeps_legacy_profile_sequence_and_message_settings(old_install):
    app, browser, _ = old_install
    records = [
        {'id': 'first', 'name': 'Alice', 'enabled': False, 'targets': []},
        {'key': 'second', 'name': 'Bob', 'targets': [{'name': 'Demo', 'url': '@demo'}],
         'message_settings': {'source': 'personal', 'messages': ['Hi']}},
    ]
    atomic_write_text(app.profiles_path, json.dumps(records))
    assert json.loads(app.profiles_path.read_bytes())['format'] == keys.CONFIG_FORMAT
    sealed = vault_path(browser).read_bytes()
    access.migrate_settings(app.base_dir)
    assert json.loads(app.profiles_path.read_bytes()) == records
    assert [profile.key for profile in app.get_profiles()] == ['first', 'second']
    assert app.get_profile_messages('second')['text'] == 'Hi'
    assert 'уже перенесены' in access.migrate_settings(app.base_dir)
    assert vault_path(browser).read_bytes() == sealed


def test_failed_settings_write_rolls_back_without_touching_sessions(old_install, monkeypatch):
    app, browser, _ = old_install
    manager = keys.ProfileProtection(app.base_dir)
    paths = [manager.path, app.profiles_path, vault_path(browser)]
    saved = [p.read_bytes() for p in paths]
    write = access.atomic_write_text

    def full(path, text):
        if path == app.profiles_path:
            raise OSError('disk full')
        write(path, text)

    monkeypatch.setattr(access, 'atomic_write_text', full)
    with pytest.raises(OSError):
        access.migrate_settings(app.base_dir)
    assert saved == [p.read_bytes() for p in paths]
    assert manager.key() and 'default' in read_json(app.profiles_path, {})


def test_device_unavailable_does_not_replace_preexisting_key(old_install, monkeypatch):
    app, browser, _ = old_install
    saved = vault_path(browser).read_bytes()
    manager = keys.ProfileProtection(app.base_dir)

    def missing():
        raise keys.ProtectionError('TPM unavailable')

    monkeypatch.setattr(keys, '_device_binding', missing)
    with pytest.raises(keys.ProtectionError):
        access.migrate_settings(app.base_dir, require_tpm=True)
    assert manager.config()['version'] == 1
    assert vault_path(browser).read_bytes() == saved


@pytest.mark.parametrize('startup', [
    'ready', 'delayed', 'permanent', 'pause', 'missing', 'profile', 'mode', 'stop',
])
def test_windows_sign_in_task_reopens_session_without_previous_user_store(old_install, tmp_path, startup):
    """Run the actual PS entry point in a new process. No real task, web request, or Chrome."""
    import shutil
    import subprocess
    import sys

    app, browser, sample = old_install
    root = app.base_dir
    atomic_write_text(app.profiles_path, json.dumps({'default': [{'name': 'demo', 'url': '@demo'}]}))
    if startup == 'profile':
        app.create_profile('beta')
    app.update_control_state({'dry_run': True, 'active_profile': 'default'})
    access.migrate_settings(root)
    manager = keys.ProfileProtection(root)
    if startup == 'missing':
        manager.path.rename(root / 'saved-settings')
    saved = vault_path(browser).read_bytes()
    source = ROOT
    launcher = root / 'scripts/windows/start_worker.ps1'
    launcher.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source / 'scripts/windows/start_worker.ps1', launcher)
    (root / 'scripts/start_worker_once.py').write_text(f'import sys\nsys.path.insert(0, {str(source)!r})\n' + """
import os
from pathlib import Path
from scripts import start_worker_once as starter
from yara_app import native_login, profile_keys as keys
from yara_app.project_adapter import ProjectAdapter, WorkerStatus
root = Path.cwd()
assert root == Path(os.environ['YARA_BASE_DIR'])
starter.PROJECT_ROOT = root
kind = os.environ['SIMULATED_STARTUP']
real_key = keys.ProfileProtection.key
sleeps = []
def restricted(event, args):
    if event in ('socket.connect', 'subprocess.Popen'):
        raise AssertionError('external call')
sys.addaudithook(restricted)
def key(self):
    if kind == 'permanent' or (kind in ('delayed', 'pause', 'profile', 'mode', 'stop') and len(sleeps) < 2):
        raise keys.ProtectionError('private failure')
    return real_key(self)
def advance(seconds):
    sleeps.append(seconds)
    if kind == 'pause':
        ProjectAdapter(root).update_control_state({'paused': True})
    elif kind == 'profile':
        ProjectAdapter(root).set_active_profile_key('beta')
    elif kind == 'mode':
        ProjectAdapter(root).update_control_state({'dry_run': False})
    elif kind == 'stop':
        ProjectAdapter(root).update_control_state({'stop_requested': True})
def launch(self, chosen):
    assert self.get_control_state()['dry_run'] and chosen == 'default'
    browser = self._bot_profile_root(chosen) / 'browser'
    with native_login.browser_lease(browser):
        assert (browser / 'user_data/Default/Preferences').read_text() == 'simulated-session'
        with (root / 'simulated-launch').open('x') as out:
            out.write(chosen)
    return WorkerStatus(True, 123)
native_login.chrome_profile_running = lambda path: False
keys.ProfileProtection.key = key
def no_user_store(*args):
    raise AssertionError('attempted to access a Windows account store after migration')
keys.KeyStore = no_user_store
ProjectAdapter.get_worker_status = lambda self: WorkerStatus(False, None)
ProjectAdapter.start_profile_worker = launch
ProjectAdapter.resume_worker_queue = lambda self: True
starter.system_uptime_seconds = lambda: 25
starter.time.sleep = advance
result = starter.main()
(root / 'waits').write_text(str(sleeps))
raise SystemExit(result)
""", encoding='utf8')
    isolated = tmp_path / 'new-shell'
    isolated.mkdir()
    env = {**os.environ, 'TG_TOKEN': '', 'TG_CHAT_IDS': '', 'TG_DISABLE_NOTIFICATIONS': '1',
           'YARA_PYTHON': sys.executable, 'USERPROFILE': str(isolated), 'LOCALAPPDATA': str(isolated),
           'APPDATA': str(isolated), 'YARA_BASE_DIR': str(root), 'HEART_KEYS_DIR': str(isolated / 'no-keys'),
           'SIMULATED_STARTUP': startup, 'PYTHONDONTWRITEBYTECODE': '1'}
    def sign_in(kind):
        env["SIMULATED_STARTUP"] = kind
        return subprocess.run(
            ['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', str(launcher), '-BootForce'],
            cwd=root, env=env, capture_output=True, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW,
        )

    result = sign_in(startup)
    log = (app.common_logs_dir / 'worker_scheduler.log').read_text('utf8')
    assert result.returncode == (3 if startup in ('permanent', 'missing') else 0), log
    assert 'private failure' not in log and 'simulated-session' not in log
    waits = json.loads((root / 'waits').read_text())
    cancelled = startup in ('pause', 'profile', 'mode', 'stop')
    assert waits == ([4] if cancelled else {'delayed': [4, 12], 'permanent': [4, 12, 30]}.get(startup, []))
    assert not (isolated / 'no-keys').exists()
    assert not (browser.parent / 'state/session_import_required.json').exists()
    assert not sample.exists()
    started = startup in ('ready', 'delayed')
    assert (root / 'simulated-launch').exists() == started
    assert (browser.parent / 'state/boot_force_startup.json').exists() == started
    if started:
        assert browser_vault_status(browser)['sealed'] and log.count('Задание запущено') == 1
        from yara_app.native_login import browser_lease
        with browser_lease(browser):
            assert sample.read_text() == 'simulated-session'
    else:
        assert vault_path(browser).read_bytes() == saved
        if not cancelled:
            assert log.count('Сеанс на этом ПК недоступен') == 1
        if startup == 'missing':
            assert not manager.path.exists()
        if startup == 'permanent':
            # A second sign-in process on the same PC can open the original
            # session without resetting the profile or entering a password.
            assert sign_in('ready').returncode == 0
            assert (root / 'simulated-launch').read_text() == 'default'
            assert browser_vault_status(browser)['sealed'] and not sample.exists()
            assert not (browser.parent / 'state/session_import_required.json').exists()
            assert (app.common_logs_dir / 'worker_scheduler.log').read_text('utf8').count('Задание запущено') == 1
