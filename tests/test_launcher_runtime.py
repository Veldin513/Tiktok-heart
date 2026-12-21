from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import check_runtime
from yara_app.project_adapter import ProjectAdapter


def write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')


@pytest.fixture
def driver_manifest(tmp_path):
    manifest = tmp_path / 'playwright/driver/package/browsers.json'
    write_json(manifest, {'browsers': [{'name': 'chromium', 'revision': '42'},
                                      {'name': 'chromium-headless-shell', 'revision': '42'}]})
    (manifest.parent / 'cli.js').write_bytes(b'cli')
    (manifest.parent.parent / 'node.exe').write_bytes(b'MZ')
    return manifest


@pytest.mark.parametrize('component', ['node.exe', 'package/cli.js', 'package/browsers.json'])
def test_setup_requires_driver_before_downloading_browsers(tmp_path, monkeypatch, driver_manifest, component):
    import playwright

    monkeypatch.setattr(playwright, '__file__', str(tmp_path / 'playwright/__init__.py'))
    monkeypatch.setitem(sys.modules, 'tkinter', SimpleNamespace(Tcl=lambda: None))
    monkeypatch.setattr(check_runtime, 'version', lambda _: '1.0')
    lock = tmp_path / 'scripts/windows/runtime.lock'
    lock.parent.mkdir(parents=True)
    lock.write_bytes(b'fake==1.0\n')
    runtime = tmp_path / '.runtime'
    assert check_runtime.ready(tmp_path, runtime, setup=True)
    path = driver_manifest.parent.parent / component
    path.write_bytes(b'')
    assert not check_runtime.ready(tmp_path, runtime, setup=True)
    path.unlink()
    assert not check_runtime.ready(tmp_path, runtime, setup=True)


@pytest.mark.parametrize('invalid', [
    None, {}, {'browsers': {}}, {'browsers': [None]}, {'browsers': [{'name': 'chromium', 'revision': '42'}]},
    {'browsers': [{'name': 'chromium', 'revision': '../42'}, {'name': 'chromium-headless-shell', 'revision': '42'}]},
    {'browsers': [{'name': 'chromium', 'revision': '42'}, {'name': 'chromium-headless-shell', 'revision': '42'},
                  {'name': 'chromium', 'revision': '43'}]},
])
def test_setup_rejects_invalid_browser_manifest(tmp_path, driver_manifest, invalid):
    write_json(driver_manifest, invalid)
    assert not check_runtime.browsers_ready(tmp_path, driver_manifest, setup=True)
    assert not check_runtime.browsers_ready(tmp_path, driver_manifest)


@pytest.mark.parametrize('missing', ['chromium', 'chromium-headless-shell'])
def test_empty_browser_executable_requires_repair(tmp_path, driver_manifest, missing):
    browsers = {'chromium': 'chrome.exe', 'chromium-headless-shell': 'chrome-headless-shell.exe'}
    manifest = driver_manifest
    binaries = {}
    for name, executable in browsers.items():
        path = tmp_path / '.playwright-browsers' / (name.replace('-', '_') + '-42') / 'win' / executable
        path.parent.mkdir(parents=True)
        path.write_bytes(b'MZ')
        binaries[name] = path
    assert check_runtime.browsers_ready(tmp_path, manifest)
    binaries[missing].write_bytes(b'')
    assert not check_runtime.browsers_ready(tmp_path, manifest)
    binaries[missing].unlink()
    assert not check_runtime.browsers_ready(tmp_path, manifest)


def test_start_worker_forces_utf8_output(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / 'tiktok_checker.py').write_text('print("ok")\n', encoding='utf-8')
    write_json(tmp_path / 'control' / 'profiles.json', {'alpha': []})
    write_json(tmp_path / 'control' / 'control_state.json', {'active_profile': 'alpha'})

    captured: dict[str, object] = {}

    class DummyProcess:
        pid = 987

    def fake_popen(cmd, **kwargs):
        captured['cmd'] = cmd
        captured['kwargs'] = kwargs
        return DummyProcess()

    monkeypatch.setattr('subprocess.Popen', fake_popen)

    adapter = ProjectAdapter(tmp_path)
    status = adapter.start_worker()

    env = captured['kwargs']['env']
    assert env['PYTHONIOENCODING'] == 'utf-8'
    assert env['PYTHONUTF8'] == '1'
    assert captured['kwargs']['stdout'].closed is True
    assert status.running is True
    assert status.pid == 987


def test_tail_file_returns_last_lines_only(tmp_path: Path) -> None:
    log_path = tmp_path / 'tiktok_bot.log'
    log_path.write_text('\n'.join(f'line-{idx}' for idx in range(10)), encoding='utf-8')

    adapter = ProjectAdapter(tmp_path)
    assert adapter.tail_file(log_path, lines=3) == ['line-7', 'line-8', 'line-9']
