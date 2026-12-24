"""Offline release checks. No system installation, registry edits or live profiles."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from scripts.build_update_manifest import build_manifest
from scripts.build_windows_zip import DOCS, LAUNCHERS, SHELL, package
from tests import ROOT
from yara_app import source_updates as updates


def put(root, name, data=b'file'):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_packaged_help_has_all_linked_documents():
    for name in DOCS:
        for link in re.findall(r'\]\(([^)]+)\)', (ROOT / name).read_text('utf-8-sig')):
            target = link.split('#')[0]
            if target and ':' not in target:
                assert (Path(name).parent / target).as_posix() in DOCS, (name, link)


def test_packaged_frontend_contains_every_stylesheet_and_script(tmp_path):
    project = tmp_path / 'project'
    for name in (*updates._ANCHORS, *LAUNCHERS, *DOCS):
        put(project, name)
    put(project, 'BUILD_INFO.json', b'{"version":"2.3.1"}')
    index = (ROOT / 'app_shell/web/index.html').read_text('utf-8')
    put(project, 'app_shell/web/index.html', index.encode())
    names = re.findall(r'<(?:script|link)\b[^>]*\b(?:src|href)="/([^"?]+)', index)
    assert {'app.js', 'home.js', 'styles.css', 'browser.js', 'messages.js', 'queue.js', 'telegram.js'} <= set(names)
    assert len(set(names)) == len(names)
    assert names[-1] == 'app.js'
    for name in names:
        assert Path(name).name == name
        path = 'app_shell/web/' + name
        put(project, path, (ROOT / path).read_bytes())
    put(project, updates.MANIFEST, build_manifest(project))
    destination = tmp_path / 'setup.zip'
    package(project, put(project, SHELL, b'MZ-test'), destination)
    with zipfile.ZipFile(destination) as archive:
        for name in names:
            path = 'app_shell/web/' + name
            assert archive.read('TikTok Heart/' + path) == (ROOT / path).read_bytes()


def test_setup_zip_never_picks_runtime_or_profile_data(tmp_path):
    project = tmp_path / 'project'
    for name in (*updates._ANCHORS, *LAUNCHERS, *DOCS):
        put(project, name)
    put(project, 'BUILD_INFO.json', b'{"version":"2.3.0"}')
    put(project, 'scripts/windows/install.ps1', b'\xef\xbb\xbf# setup\n')
    for name in ('profiles/alpha/Cookies', 'control/telegram_bot_v2.json', 'logs/install.log',
                 '.runtime/session.txt', 'backups/data.zip', 'message_pool.txt', '.env', 'release/private.bat'):
        put(project, name, b'user-data')
    shell = put(project, SHELL, b'MZ-test')
    put(project, updates.MANIFEST, build_manifest(project))
    dest = tmp_path / 'setup.zip'
    package(project, shell, dest)
    with zipfile.ZipFile(dest) as archive:
        assert archive.testzip() is None
        assert 'TikTok Heart/' + SHELL in archive.namelist()
        assert 'TikTok Heart/Install.bat' in archive.namelist()
        assert all('TikTok Heart/' + name in archive.namelist() for name in DOCS)
        assert archive.read('TikTok Heart/scripts/windows/install.ps1') == b'\xef\xbb\xbf# setup\r\n'
        assert all(b'user-data' not in archive.read(name) for name in archive.namelist())
    with pytest.raises(FileExistsError):
        package(project, shell, dest)
    put(project, 'app_shell/server.py', b'new')
    with pytest.raises(ValueError, match='UPDATE_MANIFEST'):
        package(project, shell, tmp_path / 'modified.zip')


def test_packaging_uses_only_runtime_scripts_and_keeps_source_updates_working(tmp_path, monkeypatch):
    project = tmp_path / 'source'
    for name in (*updates._ANCHORS, *LAUNCHERS, *DOCS):
        put(project, name)
    put(project, 'BUILD_INFO.json', b'{"version":"2.3.1"}')
    put(project, 'app_shell/web/diagnostics.js', b'new-ui')
    put(project, 'yara_app/journal_reader.py', b'new-reader')
    shell = put(project, SHELL, b'MZ-test')
    manifest = build_manifest(project)
    put(project, updates.MANIFEST, manifest)
    for name in ('scripts/build_update_manifest.py', 'scripts/build_windows_zip.py',
                 'scripts/security_scan.py', 'scripts/windows/check_project.bat',
                 'scripts/local_test.py', 'scripts/windows/old.ps1',
                 'scripts/windows/scratch.bat', 'scripts/windows/temp.vbs'):
        put(project, name, b'not-for-release')
    assert build_manifest(project) == manifest
    destination = tmp_path / 'app.zip'
    package(project, shell, destination)
    with zipfile.ZipFile(destination) as archive:
        assert all(b'not-for-release' not in archive.read(name) for name in archive.namelist())
        assert archive.read('TikTok Heart/app_shell/web/diagnostics.js') == b'new-ui'
        assert archive.read('TikTok Heart/yara_app/journal_reader.py') == b'new-reader'
        assert 'TikTok Heart/scripts/recover_profiles.py' in archive.namelist()
        assert 'TikTok Heart/recover_profiles.vbs' in archive.namelist()
        assert 'TikTok Heart/scripts/session_access.py' in archive.namelist()
        assert 'TikTok Heart/session_access.bat' in archive.namelist()
        archive.extractall(tmp_path / 'installed')
    installed = tmp_path / 'installed/TikTok Heart'
    assert updates.update_status(installed)['current_version'] == '2.3.1'
    assert updates._read_sources(installed, updates._parse(manifest)) == updates._read_sources(
        project, updates._parse(manifest))
    # Treat a second local tree as the remote release. A packaged installation
    # has no development files or Rust sources, only the matching platform ID.
    put(project, 'BUILD_INFO.json', b'{"version":"2.3.2"}')
    put(project, 'scripts/worker_queue_runner.py', b'next-worker')
    put(project, 'scripts/build_windows_zip.py', b'new-developer-script')
    put(project, updates.MANIFEST, build_manifest(project))
    monkeypatch.setattr(updates, '_download', lambda name, limit: (project / name).read_bytes())
    check = updates.check_update(installed)
    assert check['install_token']
    try:
        updates.install_update(installed, check['install_token'])
        assert (installed / 'scripts/worker_queue_runner.py').read_bytes() == b'next-worker'
        assert not (installed / 'scripts/build_windows_zip.py').exists()
        updates._restart.discard(installed.resolve())
        updates.rollback_update(installed, updates.update_status(installed)['rollback_token'])
        assert (installed / updates.MANIFEST).read_bytes() == manifest
        assert (installed / 'scripts/worker_queue_runner.py').read_bytes() == b'file'
    finally:
        updates._restart.discard(installed.resolve())


def test_package_rejects_missing_worker_even_after_regenerating_manifest(tmp_path):
    project = tmp_path / 'source'
    for name in (*updates._ANCHORS, *LAUNCHERS, *DOCS):
        if name != 'scripts/worker_queue_runner.py':
            put(project, name)
    put(project, 'BUILD_INFO.json', b'{"version":"2.3.1"}')
    put(project, updates.MANIFEST, build_manifest(project))
    shell = put(project, SHELL, b'MZ-test')
    with pytest.raises(ValueError, match='Не хватает файлов установки'):
        package(project, shell, tmp_path / 'incomplete.zip')


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows PowerShell')
def test_incomplete_install_reports_error_and_preserves_data(tmp_path):
    root = tmp_path / 'С пробелом'
    script = put(root, 'scripts/windows/install.ps1', (ROOT / 'scripts/windows/install.ps1').read_bytes())
    profile = put(root, 'control/profiles.json', json.dumps({'demo': []}).encode())
    env = put(root, '.env', b'test-private-marker')
    result = subprocess.run([shutil.which('powershell.exe'), '-NoProfile', '-ExecutionPolicy', 'Bypass',
                             '-File', str(script), '-NoLaunch'], capture_output=True, timeout=15,
                            creationflags=subprocess.CREATE_NO_WINDOW)
    assert result.returncode == 1
    log = (root / 'logs/install.log').read_text(encoding='utf-8')
    assert '[ERROR]' in log and 'Распакуйте' in log
    assert 'test-private-marker' not in log and env.read_bytes() == b'test-private-marker'
    assert json.loads(profile.read_bytes()) == {'demo': []}
    assert not (root / '.runtime').exists()


def test_windows_package_pins_every_runtime_library():
    pins = (ROOT / 'scripts/windows/runtime.lock').read_text(encoding='ascii').splitlines()
    for line in pins:
        version, digest = line.split(' --hash=sha256:')
        assert '==' in version and len(digest) == 64 and int(digest, 16)
    assert {'playwright', 'psutil', 'cryptography', 'certifi'} <= {p.split('==')[0] for p in pins}
    assert (ROOT / 'scripts/windows/install.ps1').read_bytes().startswith(b'\xef\xbb\xbf')


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows PowerShell')
def test_setup_retries_bad_download_without_unpacking(tmp_path):
    root = tmp_path / 'Недокачанный архив'
    for name in ('scripts/check_runtime.py', 'app_shell/server.py', 'app_shell/web/index.html', 'start_app.vbs',
                 'yara_app/project_adapter.py', 'scripts/windows/runtime.lock'):
        put(root, name)
    script = put(root, 'scripts/windows/install.ps1', (ROOT / 'scripts/windows/install.ps1').read_bytes())
    stub = put(root, 'mock.ps1', b"""
function Invoke-WebRequest {
    param([switch]$UseBasicParsing, $Uri, $OutFile, $TimeoutSec)
    [IO.File]::WriteAllText($OutFile, 'incomplete')
}
function Start-Sleep { param($Seconds) }
& "$PSScriptRoot\\scripts\\windows\\install.ps1" -NoLaunch
exit $LASTEXITCODE
""")
    result = subprocess.run([shutil.which('powershell.exe'), '-NoProfile', '-ExecutionPolicy', 'Bypass',
                             '-File', str(stub)], capture_output=True, timeout=15,
                            creationflags=subprocess.CREATE_NO_WINDOW)
    assert script.exists() and result.returncode == 1
    log = (root / 'logs/install.log').read_text(encoding='utf-8')
    assert log.count('[WARNING]') == 2 and log.count('[ERROR]') == 1
    assert 'Получено 10 байт' in log and '2/3  Устанавливаем' not in log
    assert not (root / '.runtime').exists() and not list(root.glob('.heart-setup-*'))


def test_launcher_rejects_stale_runtime_marker_and_wrong_versions(tmp_path, monkeypatch):
    import hashlib

    from scripts import check_runtime

    runtime = tmp_path / '.runtime'
    lock = put(tmp_path, 'scripts/windows/runtime.lock', b'testlib==1.0 --hash=sha256:unused\n')
    marker = put(runtime, 'heart-ready', b'stale')
    monkeypatch.setattr(check_runtime, 'version', lambda _: pytest.fail('must check the marker first'))
    assert not check_runtime.ready(tmp_path, runtime)
    marker.write_text(hashlib.sha256(lock.read_bytes()).hexdigest().upper(), encoding='ascii')
    monkeypatch.setattr(check_runtime, 'version', lambda _: '0.9')
    assert not check_runtime.ready(tmp_path, runtime)
    assert not check_runtime.ready(tmp_path, runtime, setup=True)
    marker.unlink()
    assert not check_runtime.ready(tmp_path, runtime, verify_install=True)


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows PowerShell')
def test_failed_repair_offline_keeps_existing_runtime_and_profile(tmp_path):
    root = tmp_path / 'Проект'
    for name in ('scripts/check_runtime.py', 'app_shell/server.py', 'app_shell/web/index.html', 'start_app.vbs',
                 'yara_app/project_adapter.py', 'scripts/windows/runtime.lock'):
        put(root, name)
    put(root, 'scripts/windows/install.ps1', (ROOT / 'scripts/windows/install.ps1').read_bytes())
    marker = put(root, '.runtime/keep.txt', b'previous-runtime')
    profile = put(root, 'control/profiles.json', b'{"test":[]}')
    stub = put(root, 'offline.ps1', b"""
function Invoke-WebRequest {
    param([switch]$UseBasicParsing, $Uri, $OutFile, $TimeoutSec)
    throw 'offline-private-marker'
}
function Start-Sleep { param($Seconds) }
& "$PSScriptRoot\\scripts\\windows\\install.ps1" -NoLaunch
exit $LASTEXITCODE
""")
    result = subprocess.run([shutil.which('powershell.exe'), '-NoProfile', '-ExecutionPolicy', 'Bypass',
                             '-File', str(stub)], capture_output=True, timeout=15,
                            creationflags=subprocess.CREATE_NO_WINDOW)
    assert result.returncode == 1
    assert marker.read_bytes() == b'previous-runtime' and profile.read_bytes() == b'{"test":[]}'
    assert not list(root.glob('.heart-setup-*')) and not list(root.glob('.heart-previous-*'))
    log = (root / 'logs/install.log').read_text('utf8')
    assert '[ERROR]' in log and 'Проверьте подключение' in log and 'offline-private-marker' not in log


@pytest.mark.parametrize('missing', ['event_scroll.js', 'styles.css', 'app.js', 'app_icon.png', 'index.html'])
def test_launch_detects_incomplete_frontend_before_showing_window(tmp_path, missing):
    from scripts.check_runtime import frontend_ready

    web = tmp_path / 'app_shell/web'
    index = (ROOT / 'app_shell/web/index.html').read_bytes()
    put(web, 'index.html', index)
    for asset in re.findall(rb'<(?:script|link)\b[^>]*\b(?:src|href)="/([^"?]+)', index):
        put(web, asset.decode())
    assert frontend_ready(tmp_path)
    (web / missing).write_bytes(b'')
    assert not frontend_ready(tmp_path)
    (web / missing).unlink()
    assert not frontend_ready(tmp_path)
    if missing == 'index.html':
        put(web, 'index.html', index.split(b'</body>')[0])
        assert not frontend_ready(tmp_path)


@pytest.mark.parametrize('marker', ['installing.json', 'rolling_back.json'])
def test_recovery_can_start_before_missing_assets_are_restored(tmp_path, marker):
    from scripts.check_runtime import frontend_ready

    pending = put(tmp_path, 'release/source_updates/' + marker)
    assert frontend_ready(tmp_path)
    pending.unlink()
    assert not frontend_ready(tmp_path)


@pytest.fixture
def offline_setup(tmp_path):
    """Drive the real PowerShell installer with a tiny archive and no network."""
    if sys.platform != 'win32':
        pytest.skip('Windows PowerShell')
    import hashlib
    import tarfile

    root = tmp_path / 'Первый запуск'
    for name in ('scripts/check_runtime.py', 'app_shell/server.py', 'app_shell/web/index.html', 'start_app.vbs',
                 'yara_app/project_adapter.py', 'scripts/windows/runtime.lock'):
        put(root, name)
    # A local executable stand-in implements pip, the browser probe and the
    # marker-only Playwright success case. No Python or browser is downloaded.
    stub = put(tmp_path, 'python.cmd', br"""@echo off
if "%~4"=="pip" (
  if exist "%YARA_BASE_DIR%\pip-down" exit /b 1
)
if "%~4"=="playwright" (
  if exist "%PLAYWRIGHT_BROWSERS_PATH%\broken-install" (
    echo partial>"%PLAYWRIGHT_BROWSERS_PATH%\partial"
    exit /b 1
  )
  if exist "%PLAYWRIGHT_BROWSERS_PATH%\INSTALLATION_COMPLETE" exit /b 0
  if exist "%YARA_BASE_DIR%\cdn-down" exit /b 1
  if not exist "%PLAYWRIGHT_BROWSERS_PATH%" mkdir "%PLAYWRIGHT_BROWSERS_PATH%"
  echo ready>"%PLAYWRIGHT_BROWSERS_PATH%\chrome.exe"
)
if "%~3"=="-c" if not exist "%PLAYWRIGHT_BROWSERS_PATH%\chrome.exe" exit /b 1
if "%~3"=="-c" if exist "%PLAYWRIGHT_BROWSERS_PATH%\broken-launch" exit /b 1
if "%~4"=="--verify-install" if exist "%YARA_BASE_DIR%\check-down" exit /b 1
exit /b 0
""")
    archive = root / 'fixture.tar.gz'
    with tarfile.open(archive, 'w:gz') as package_file:
        package_file.add(stub, arcname='python/python.cmd')
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    script = (ROOT / 'scripts/windows/install.ps1').read_text('utf-8-sig')
    script = re.sub(r"\$fingerprint = '[a-f0-9]+'", f"$fingerprint = '{digest}'", script)
    # Exit the isolated installer before pip, without running catch or finally.
    script = script.replace('& $exe -I -B -m pip', r"""
        if ([IO.File]::Exists("$base\interrupt")) { [Environment]::Exit(57) }
        & $exe -I -B -m pip""")
    put(root, 'scripts/windows/install.ps1', script.replace('python.exe', 'python.cmd').encode('utf-8-sig'))
    put(root, 'offline.ps1', br"""
function Invoke-WebRequest {
    param([switch]$UseBasicParsing, $Uri, $OutFile, $TimeoutSec)
    [IO.File]::AppendAllText("$PSScriptRoot\requests", 'x')
    if ([IO.File]::Exists("$PSScriptRoot\offline")) { throw 'offline' }
    [IO.File]::Copy("$PSScriptRoot\fixture.tar.gz", $OutFile, $true)
}
function Start-Sleep { param($Seconds) }
& "$PSScriptRoot\scripts\windows\install.ps1" -NoLaunch
exit $LASTEXITCODE
""")
    put(root, 'control/profiles.json', b'{"qa":[]}')
    put(root, 'profiles/qa/state/test', b'keep')

    def run(root=root):
        existing = set(root.glob('.heart-setup-*'))
        profiles = (root / 'control/profiles.json').read_bytes()
        result = subprocess.run([shutil.which('powershell.exe'), '-NoProfile', '-ExecutionPolicy', 'Bypass',
                                 '-File', str(root / 'offline.ps1')], cwd=root, capture_output=True, timeout=15,
                                creationflags=subprocess.CREATE_NO_WINDOW)
        if result.returncode != 57:
            assert set(root.glob('.heart-setup-*')) == existing
        assert (root / 'control/profiles.json').read_bytes() == profiles
        assert (root / 'profiles/qa/state/test').read_bytes() == b'keep'
        return result.returncode, (root / 'logs/install.log').read_text('utf8')

    return root, run


@pytest.mark.parametrize('failure', ['cdn-down', 'check-down'])
def test_full_upgrade_in_moved_folder_only_marks_ready_after_success(offline_setup, monkeypatch, failure):
    from yara_app.project_adapter import ProjectAdapter, WorkerStatus

    original, run = offline_setup
    assert run()[0] == 0
    app = ProjectAdapter(original)
    monkeypatch.setattr(app, 'get_profile_worker_status', lambda _: WorkerStatus(False, None))
    app.update_control_state({'paused': True, 'dry_run': True})
    app.save_profile_messages('qa', 'Личный текст')
    data = {
        'control/worker_queue.json': b'{"waiting":[],"current":null,"awaiting_login":[],"history":[]}',
        'profiles/qa/state/session_validation.json': b'{"valid":false}',
        'profiles/qa/artifacts/run_history.jsonl': b'{"run_id":"old"}\n',
        'backups/qa/copy.zip': b'previous copy',
        'message_pool.txt': 'Привет'.encode(),
        'profiles/qa/logs/tiktok_worker.out.log': b'old worker log\n',
    }
    for path, content in data.items():
        put(original, path, content)
    for path in ('control/control_state.json', 'control/profiles.json'):
        data[path] = (original / path).read_bytes()
    # Overlay only application files, as with a full archive extracted to a
    # separate directory and copied over an existing installation.
    moved = shutil.copytree(original, original.parent / 'Обновление [2] & копия')
    with zipfile.ZipFile(original.parent / 'upgrade.zip', 'w') as archive:
        for path in ('scripts/check_runtime.py', 'scripts/windows/install.ps1', 'scripts/windows/runtime.lock',
                     'app_shell/server.py', 'start_app.vbs', 'yara_app/project_adapter.py'):
            archive.write(original / path, path)
        archive.writestr('app_shell/web/index.html', b'new version')
    with zipfile.ZipFile(original.parent / 'upgrade.zip') as archive:
        archive.extractall(moved)
    monkeypatch.setenv('YARA_BASE_DIR', str(original))
    monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(original / '.playwright-browsers'))
    put(moved, 'offline')
    if failure == 'cdn-down':
        put(moved, '.playwright-browsers/broken-launch')
    outage = put(moved, failure)
    code, log = run(moved)
    assert code == 1 and ('подготовить Chromium' if failure == 'cdn-down' else 'не пройдена') in log
    assert not (moved / '.runtime/heart-ready').exists()
    outage.unlink()
    code, log = run(moved)
    assert code == 0, log
    assert (moved / '.runtime/heart-ready').is_file()
    assert (moved / 'requests').read_text() == 'x'
    assert (moved / 'app_shell/web/index.html').read_bytes() == b'new version'
    assert (original / 'app_shell/web/index.html').read_bytes() == b'file'
    for root in (original, moved):
        assert {path: (root / path).read_bytes() for path in data} == data
    reopened = ProjectAdapter(moved)
    assert reopened.active_profile_logs_dir == moved / 'profiles/qa/logs'
    assert reopened.get_control_state()['paused'] is True
    assert reopened.get_profile_messages('qa')['text'] == 'Личный текст'
    assert reopened.get_message_pool_text() == 'Привет'


def test_install_interrupted_before_pip_reuses_checked_archive_offline(offline_setup):
    root, run = offline_setup
    interrupt = put(root, 'interrupt')
    assert run()[0] == 57
    assert not (root / '.runtime/heart-ready').exists()
    interrupt.unlink()
    put(root, 'offline')
    code, log = run()
    assert code == 0, log
    assert (root / 'requests').read_text() == 'x'
    assert (root / '.runtime/heart-ready').is_file()
    assert not list(root.glob('.heart-python-*.tar.gz'))


def test_locked_runtime_can_be_replaced_after_unlock_without_redownload(offline_setup):
    root, run = offline_setup
    previous = put(root, '.runtime/previous', b'old')
    with previous.open('rb'):
        code, log = run()
    assert code == 1 and 'заменить Python' in log
    assert previous.read_bytes() == b'old'
    put(root, 'offline')
    code, log = run()
    assert code == 0, log
    assert (root / 'requests').read_text() == 'x'
    backup, = root.glob('.heart-previous-*/previous')
    assert backup.read_bytes() == b'old'


def test_broken_browser_directory_does_not_block_repair(offline_setup):
    root, run = offline_setup
    previous = put(root, '.playwright-browsers/broken-install', b'old')
    outage = put(root, 'cdn-down')
    assert run()[0] == 1
    assert previous.read_bytes() == b'old'
    assert not (previous.parent / 'partial').exists()
    outage.unlink()
    code, log = run()
    assert code == 0, log
    assert (root / '.playwright-browsers/chrome.exe').is_file()
    backup, = root.glob('.heart-previous-*/broken-install')
    assert backup.read_bytes() == b'old'


@pytest.mark.parametrize('damaged', [False, True])
def test_resume_setup_after_library_download_failure(offline_setup, damaged):
    root, run = offline_setup
    unavailable = put(root, 'pip-down')
    code, log = run()
    assert code == 1 and 'установить библиотеки' in log
    assert not (root / '.runtime').exists()
    cache, = root.glob('.heart-python-*.tar.gz')
    assert cache.read_bytes() == (root / 'fixture.tar.gz').read_bytes()
    if damaged:
        cache.write_bytes(b'bad archive')
    unavailable.unlink()
    code, log = run()
    assert code == 0 and 'Установка завершена' in log
    assert (root / 'requests').read_text() == ('xx' if damaged else 'x')
    assert (root / '.runtime/heart-ready').is_file() and not cache.exists()


def test_browser_marker_without_executable_recovers_after_cdn_outage(offline_setup):
    root, run = offline_setup
    previous = put(root, '.playwright-browsers/INSTALLATION_COMPLETE', b'broken')
    outage = put(root, 'cdn-down')
    code, log = run()
    assert code == 1 and 'Chromium' in log
    assert previous.read_bytes() == b'broken' and not (root / '.runtime/heart-ready').exists()
    outage.unlink()
    code, log = run()
    assert code == 0, log
    assert (root / '.playwright-browsers/chrome.exe').is_file() and (root / '.runtime/heart-ready').is_file()
    assert (root / 'requests').read_text() == 'x'
    backup, = root.glob('.heart-previous-*/INSTALLATION_COMPLETE')
    assert backup.read_bytes() == b'broken'


def test_locked_install_log_does_not_block_setup(offline_setup):
    root, run = offline_setup
    log = put(root, 'logs/install.log', b'previous')
    log.chmod(0o444)
    try:
        code, content = run()
        assert code == 0 and content == 'previous'
        assert (root / '.runtime/heart-ready').is_file()
    finally:
        log.chmod(0o666)


@pytest.mark.parametrize('missing', ['yara_app/log_events.py', 'app_shell/web/events.js', 'scripts/start_worker_once.py'])
def test_partial_archive_stops_before_downloading_components(offline_setup, missing):
    root, run = offline_setup
    manifest = json.dumps({'schema': 1, 'files': {missing: 'a' * 64}})
    put(root, 'UPDATE_MANIFEST.json', manifest.encode())
    put(root, missing, b'')
    code, log = run()
    assert code == 1 and missing in log
    assert not (root / 'requests').exists()
    (root / missing).unlink()
    code, log = run()
    assert code == 1 and log.count(missing) == 2
    assert not (root / 'requests').exists()
    put(root, missing)
    assert run()[0] == 0


@pytest.mark.parametrize('marker', ['installing.json', 'rolling_back.json'])
def test_repair_does_not_prevent_pending_update_recovery(offline_setup, marker):
    root, run = offline_setup
    manifest = json.dumps({'schema': 1, 'files': {'yara_app/log_events.py': 'a' * 64}})
    put(root, 'UPDATE_MANIFEST.json', manifest.encode())
    put(root, 'release/source_updates/' + marker)
    (root / 'app_shell/web/index.html').unlink()
    (root / 'yara_app/project_adapter.py').unlink()
    assert run()[0] == 0


def test_window_checks_packaged_modules_before_startup(tmp_path):
    from scripts.check_runtime import frontend_ready

    put(tmp_path, 'app_shell/web/index.html', b'<script src="/app.js"></script><link href="/styles.css"></html>')
    for asset in ('app.js', 'styles.css'):
        put(tmp_path, 'app_shell/web/' + asset)
    names = ('yara_app/ttbot/access.py', 'yara_app/desktop_commands.py', 'yara_app/log_events.py',
             'scripts/start_worker_once.py', 'app_shell/server.py')
    files = {path: 'a' * 64 for path in (*names, '../profiles/ignored.py', 'scripts/../ignored.py')}
    manifest = put(tmp_path, 'UPDATE_MANIFEST.json', json.dumps({'files': files}).encode())
    for name in names:
        put(tmp_path, name)
    assert frontend_ready(tmp_path)
    for name in names:
        path = put(tmp_path, name, b'')
        assert not frontend_ready(tmp_path)
        path.unlink()
        assert not frontend_ready(tmp_path)
        put(tmp_path, name)
    manifest.write_bytes(b'{')
    assert frontend_ready(tmp_path)
