"""Offline release checks. No system installation, registry edits or live profiles."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from scripts.build_update_manifest import build_manifest
from scripts.build_windows_zip import LAUNCHERS, SHELL, package
from yara_app import source_updates as updates

ROOT = Path(__file__).resolve().parents[1]


def put(root, name, data=b'file'):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_setup_zip_never_picks_runtime_or_profile_data(tmp_path):
    project = tmp_path / 'project'
    for name in (*updates._ANCHORS, *LAUNCHERS, 'README.md', 'INSTALL.md', 'CHANGELOG.md', 'LICENSE'):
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
        assert archive.read('TikTok Heart/scripts/windows/install.ps1') == b'\xef\xbb\xbf# setup\r\n'
        assert all(b'user-data' not in archive.read(name) for name in archive.namelist())
    with pytest.raises(FileExistsError):
        package(project, shell, dest)
    put(project, 'app_shell/server.py', b'new')
    with pytest.raises(ValueError, match='UPDATE_MANIFEST'):
        package(project, shell, tmp_path / 'modified.zip')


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
    for name in ('app_shell/server.py', 'app_shell/web/index.html', 'start_app.vbs',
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
