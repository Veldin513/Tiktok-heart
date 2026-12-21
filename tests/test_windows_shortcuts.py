"""Windows helper entry points using only disposable profiles and stub launchers."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from scripts import manual_tiktok_login as cli
from yara_app.native_login import LOGIN_PENDING, browser_lease
from yara_app.project_adapter import ProjectAdapter, WorkerStatus

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts/windows'


@pytest.fixture
def login(tmp_path, monkeypatch):
    root = tmp_path / 'тест входа'
    adapter = ProjectAdapter(root)
    adapter.create_profile('main')
    monkeypatch.setattr(cli, 'PROJECT_ROOT', root)
    monkeypatch.setattr(cli, 'ProjectAdapter', lambda path: adapter)
    monkeypatch.setattr(adapter, 'get_worker_status', lambda: WorkerStatus(running=False, pid=None))
    monkeypatch.setattr('yara_app.project_adapter.chrome_profile_running', lambda path: False)
    for var in ('PROGRAMFILES', 'PROGRAMFILES(X86)', 'LOCALAPPDATA'):
        monkeypatch.setenv(var, str(tmp_path / var))
    chrome = tmp_path / 'LOCALAPPDATA/Google/Chrome/Application/chrome.exe'
    chrome.parent.mkdir(parents=True)
    chrome.touch()
    calls = []
    monkeypatch.setattr('yara_app.project_adapter.subprocess.Popen', lambda cmd, **kwargs: calls.append(cmd))
    return adapter, chrome, calls


def test_shortcut_uses_local_chrome_and_staged_login(login, monkeypatch, capsys):
    adapter, chrome, calls = login
    monkeypatch.setenv('TIKTOK_BOT_PROFILE', 'main')
    assert cli.main(['--', '']) == 0
    browser = adapter.base_dir / 'profiles/main/browser'
    assert calls[0][0] == str(chrome)
    assert f'--user-data-dir={browser / "dedicated_login/user_data"}' in calls[0]
    assert (browser / LOGIN_PENDING).exists()
    assert 'Я вошёл — проверить' in capsys.readouterr().out
    monkeypatch.setattr('yara_app.project_adapter.chrome_profile_running', lambda path: True)
    assert cli.main(['main']) == 0
    assert len(calls) == 1


def test_shortcut_refuses_unknown_and_busy_profiles(login, monkeypatch):
    adapter, _, calls = login
    monkeypatch.setenv('TIKTOK_BOT_PROFILE', 'main')
    assert cli.main(['removed']) == 1
    assert cli.main(['../other']) == 1
    browser = adapter.base_dir / 'profiles/main/browser'
    with browser_lease(browser):
        assert cli.main(['main']) == 1
    monkeypatch.setattr(adapter, 'get_worker_status', lambda: WorkerStatus(running=True, pid=123))
    assert cli.main(['main']) == 1
    assert not calls and not (browser / LOGIN_PENDING).exists()


@pytest.fixture
def app_shortcut(tmp_path):
    """Run disposable launchers from another directory, with no executable app."""
    if os.name != 'nt':
        pytest.skip('Windows desktop launchers')
    root = tmp_path / 'Первый запуск & test'
    scripts = root / 'scripts/windows'
    scripts.mkdir(parents=True)
    shutil.copyfile(SCRIPTS / 'python_env.bat', scripts / 'python_env.bat')
    shutil.copyfile(SCRIPTS.parents[1] / 'start_app.bat', root / 'start_app.bat')
    vbs = (SCRIPTS.parents[1] / 'start_app.vbs').read_text('ascii')
    # Keep the substituted batch files hidden and wait for them during tests.
    vbs = vbs.replace('shell.Run command, 1, False', 'shell.Run command, 0, True')
    vbs = vbs.replace('shell.Run command, 0, False', 'shell.Run command, 0, True')
    (root / 'start_app.vbs').write_text(vbs, encoding='ascii')
    (scripts / 'start_app_shell.bat').write_text(
        '@echo shell>result\n@if /i "%YARA_BASE_DIR%"=="%CD%" echo local>>result\n@exit /b 0\n', encoding='ascii')
    (root / 'Install.bat').write_text('@echo install>result\n@exit /b 0\n', encoding='ascii')
    (tmp_path / 'Install.bat').write_text('@echo wrong>result\n@exit /b 0\n', encoding='ascii')
    system = Path(os.environ['SYSTEMROOT']) / 'System32'
    env = {**os.environ, 'PATH': os.pathsep.join((str(tmp_path), str(system))),
           'YARA_BASE_DIR': str(tmp_path), 'YARA_PYTHON': str(tmp_path / 'missing.exe'),
           'LOCALAPPDATA': str(tmp_path), 'PROGRAMFILES': str(tmp_path)}

    def run(kind, **overrides):
        command = ([str(system / 'cscript.exe'), '//B', '//NoLogo', str(root / 'start_app.vbs')]
                   if kind == 'vbs' else f'"{system / "cmd.exe"}" /d /s /c ""{root / "start_app.bat"}""')
        return subprocess.run(command, cwd=tmp_path, env={**env, **overrides}, stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW)

    return root, run


@pytest.mark.parametrize('kind', ['bat', 'vbs'])
@pytest.mark.parametrize('interpreter', ['unset', 'missing', 'directory'])
def test_missing_inherited_python_does_not_skip_first_install(app_shortcut, kind, interpreter):
    root, run = app_shortcut
    inherited = {'unset': '', 'missing': str(root / 'missing.exe'), 'directory': str(root.parent)}
    result = run(kind, YARA_PYTHON=inherited[interpreter])
    assert result.returncode == 0, result.stderr
    assert (root / 'result').read_text().strip() == 'install'


@pytest.mark.parametrize('kind', ['bat', 'vbs'])
def test_incomplete_runtime_never_uses_another_install_script(app_shortcut, kind):
    root, run = app_shortcut
    (root / '.runtime').mkdir()
    (root / 'Install.bat').unlink()
    result = run(kind)
    assert not (root / 'result').exists() and not (root.parent / 'result').exists()
    assert result.returncode != 0


@pytest.mark.parametrize('kind', ['bat', 'vbs'])
def test_app_shortcut_uses_its_own_data_folder(app_shortcut, kind):
    root, run = app_shortcut
    venv = root / '.venv/Scripts'
    venv.mkdir(parents=True)
    (venv / 'python.exe').touch()
    result = run(kind)
    assert result.returncode == 0, result.stderr
    assert (root / 'result').read_text().splitlines() == ['shell', 'local']


def test_batch_propagates_shell_start_failure(app_shortcut):
    root, run = app_shortcut
    (root / 'Install.bat').unlink()
    (root / 'scripts/windows/start_app_shell.bat').write_text('@exit /b 7\n', encoding='ascii')
    assert run('bat').returncode == 7


@pytest.mark.parametrize('kind', ['bat', 'vbs'])
@pytest.mark.parametrize('packaged', [False, True])
def test_desktop_window_gets_packaged_or_explicit_dev_python(app_shortcut, kind, packaged):
    root, run = app_shortcut
    expected = Path(sys.executable)
    if packaged:
        # Use the CPython redirector to run only our local readiness stub.
        tools = Path(sys.base_prefix) / 'Lib/venv/scripts/nt'
        launcher = tools / 'venvlauncher.exe'
        if not launcher.exists():
            launcher = tools / 'python.exe'
        if not launcher.exists():
            pytest.skip('no Windows venv launcher')
        expected = root / '.runtime/python.exe'
        expected.parent.mkdir()
        shutil.copyfile(launcher, expected)
        (expected.parent / 'pyvenv.cfg').write_text(f'home = {sys.base_prefix}\n', encoding='utf8')
        (root / 'scripts/check_runtime.py').write_text(
            "from pathlib import Path\n"
            "assert Path.cwd() == Path(__file__).parent.parent\n"
            "Path('verified').touch()\n", encoding='ascii')
    # Replace the compiled window with a synchronous environment recorder.
    for name in ('start_app.bat', 'start_app.vbs'):
        path = root / name
        text = path.read_text('ascii').replace('yara-control.exe', 'yara-control.cmd')
        text = text.replace('start "" ', 'call ').replace('& executable & Chr(34), 1, False',
                                                          '& executable & Chr(34), 0, True')
        path.write_text(text, encoding='ascii')
    shell = root / 'src-tauri/target/release/yara-control.cmd'
    shell.parent.mkdir(parents=True)
    shell.write_text(
        '@echo off\n'
        'if /i "%YARA_PYTHON%"=="%EXPECTED_PYTHON%" echo python>result\n'
        'if /i "%YARA_BASE_DIR%"=="%CD%" echo local>>result\n'
        'if /i "%PLAYWRIGHT_BROWSERS_PATH%"=="%CD%\\.playwright-browsers" echo browser>>result\n'
        'exit /b 0\n', encoding='ascii')
    result = run(kind, YARA_PYTHON=sys.executable, EXPECTED_PYTHON=str(expected), PLAYWRIGHT_BROWSERS_PATH='wrong')
    assert result.returncode == 0, result.stderr
    assert (root / 'verified').is_file() is packaged
    assert (root / 'result').read_text().splitlines() == ['python', 'local'] + (['browser'] if packaged else [])


@pytest.fixture
def shortcuts(tmp_path):
    if os.name != 'nt':
        pytest.skip('cmd.exe shortcuts')
    root = tmp_path / 'тест & test'
    scripts = root / 'scripts/windows'
    scripts.mkdir(parents=True)
    for name in ('manual_tiktok_login.bat', 'python_env.bat', 'start_yara_tauri.bat'):
        shutil.copyfile(SCRIPTS / name, scripts / name)
    system = Path(os.environ['SYSTEMROOT']) / 'System32'
    env = {**os.environ, 'PATH': str(system), 'YARA_PYTHON': sys.executable,
           'YARA_BASE_DIR': str(root / 'other'), 'PYTHONPATH': str(root), 'TG_DISABLE_NOTIFICATIONS': '1'}
    for key in ('PROGRAMFILES', 'CARGO_HOME', 'USERPROFILE', 'LOCALAPPDATA'):
        env[key] = str(root / key)

    def run(command):
        result = subprocess.run(f'"{system / "cmd.exe"}" /d /c {command}', cwd=root,
                                env=env, stdin=subprocess.DEVNULL, capture_output=True,
                                timeout=15, creationflags=subprocess.CREATE_NO_WINDOW)
        assert result.returncode == 0, (result.stdout, result.stderr)

    return root, run


def test_login_batch_passes_profile_to_project_script(shortcuts):
    root, run = shortcuts
    (root / 'scripts/manual_tiktok_login.py').write_text(
        "import sys,os,pathlib\n"
        "assert pathlib.Path(os.environ['YARA_BASE_DIR']) == pathlib.Path.cwd()\n"
        "assert sys.argv[1:] == ['--', 'test profile']\n"
        "pathlib.Path('login-ok').touch()\n", encoding='ascii')
    run(r'scripts\windows\manual_tiktok_login.bat "test profile"')
    assert (root / 'login-ok').exists()


@pytest.mark.parametrize(('command', 'expected'), [
    ('start_app_shell.bat', 'local-ui'),
    ('start_bot.bat', 'local-ui'),
    ('run_telegram_bot_background.bat', 'local-bot'),
])
def test_background_shortcuts_resolve_their_own_installation(shortcuts, command, expected):
    root, run = shortcuts
    for name in {command, 'start_app_shell.bat'}:
        shutil.copyfile(SCRIPTS / name, root / 'scripts/windows' / name)
    (root / 'app_shell').mkdir()
    (root / 'app_shell/server.py').write_text(
        "import pathlib, sys\n"
        "assert sys.argv[1:] == ['--open-browser']\n"
        "pathlib.Path('local-ui').touch()\n", encoding='ascii')
    (root / 'yara_app').mkdir()
    (root / 'yara_app/__init__.py').touch()
    (root / 'yara_app/telegram_control_bot.py').write_text(
        "import os, pathlib\n"
        "assert pathlib.Path(os.environ['YARA_BASE_DIR']) == pathlib.Path.cwd()\n"
        "pathlib.Path('local-bot').touch()\n", encoding='ascii')
    run('scripts\\windows\\' + command)
    deadline = time.monotonic() + 10
    while not (root / expected).exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert (root / expected).exists()


def test_tauri_shortcut_uses_available_dev_tools_or_browser(shortcuts):
    root, run = shortcuts
    shim = root / 'node_modules/.bin/tauri.cmd'
    shim.parent.mkdir(parents=True)
    shim.write_text('@echo %1>result\nexit /b 0\n', encoding='ascii')
    (root / 'scripts/windows/start_app_shell.bat').write_text('@echo browser>result\nexit /b 0\n', encoding='ascii')
    command = r'scripts\windows\start_yara_tauri.bat'
    run(command)
    assert (root / 'result').read_text().strip() == 'browser'
    for path in (root / 'ProgramFiles/nodejs/node.exe', root / 'CARGO_HOME/bin/cargo.exe'):
        path.parent.mkdir(parents=True)
        path.touch()
    run(command)
    assert (root / 'result').read_text().strip() == 'dev'
