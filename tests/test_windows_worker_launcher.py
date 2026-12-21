from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest


@pytest.mark.skipif(os.name != 'nt', reason='Windows Script Host launcher')
@pytest.mark.parametrize('name', ['start_worker.vbs', 'run_bot.bat', 'start_worker.bat'])
def test_scheduled_launcher_translates_startup_and_self_test_switches(tmp_path: Path, name: str) -> None:
    script_dir = tmp_path / 'приложение & тест' / 'scripts' / 'windows'
    script_dir.mkdir(parents=True)
    source = Path(__file__).resolve().parents[1] / 'scripts' / 'windows' / 'start_worker.vbs'
    launcher = script_dir / 'start_worker.vbs'
    shutil.copy2(source, launcher)
    (script_dir / 'start_worker.ps1').write_text(
        'param([switch]$BootForce, [switch]$SelfTest, [switch]$NoBrowser)\n'
        '@{ boot = [bool]$BootForce; self_test = [bool]$SelfTest; no_browser = [bool]$NoBrowser } | '
        'ConvertTo-Json | Set-Content -LiteralPath (Join-Path $PSScriptRoot "pending.json") -Encoding UTF8\n'
        'Rename-Item -LiteralPath (Join-Path $PSScriptRoot "pending.json") -NewName "received.json"\n',
        encoding='utf-8',
    )

    if name.endswith('.bat'):
        shutil.copy2(source.with_name(name), script_dir / name)
        command = ['cmd.exe', '/d', '/c', name]
    else:
        command = ['cscript.exe', '//B', '//Nologo', name]
    result = subprocess.run(
        [*command, '--boot-force', '--self-test', '--no-browser'], cwd=script_dir,
        capture_output=True,
        timeout=20,
        check=False,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )

    assert result.returncode == 0
    received = script_dir / 'received.json'
    # start_worker.bat returns while its hidden launcher is still running.
    deadline = time.monotonic() + 10
    while not received.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert json.loads(received.read_text(encoding='utf-8-sig')) == {
        'boot': True, 'self_test': True, 'no_browser': True,
    }


@pytest.mark.skipif(os.name != 'nt', reason='Windows Script Host launcher')
def test_worker_launcher_refuses_mistyped_check_switch_before_starting_any_job(tmp_path):
    source = Path(__file__).resolve().parents[1] / 'scripts/windows/start_worker.vbs'
    shutil.copy2(source, tmp_path / source.name)
    (tmp_path / 'start_worker.ps1').write_text(
        'Set-Content -LiteralPath (Join-Path $PSScriptRoot "started") -Value "unexpected"\n', encoding='ascii')
    result = subprocess.run(
        ['cscript.exe', '//B', '//Nologo', source.name, '--self-tset'], cwd=tmp_path, timeout=10,
        capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
    assert result.returncode != 0 and not (tmp_path / 'started').exists()
