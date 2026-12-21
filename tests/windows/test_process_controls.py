from __future__ import annotations

from pathlib import Path

import yara_app.project_adapter as project_adapter
from tests.support.project import setup_project, write_json
from yara_app.project_adapter import ProjectAdapter, WorkerStatus


def test_start_worker_hides_console_on_windows(tmp_path: Path, monkeypatch) -> None:
    adapter = setup_project(tmp_path, 'alpha')
    captured: dict[str, object] = {}

    class DummyProcess:
        pid = 501

    def fake_popen(cmd, **kwargs):
        captured['cmd'] = cmd
        captured['kwargs'] = kwargs
        return DummyProcess()

    monkeypatch.setattr(project_adapter.os, 'name', 'nt', raising=False)
    monkeypatch.setattr(project_adapter.subprocess, 'CREATE_NEW_PROCESS_GROUP', 0x200, raising=False)
    monkeypatch.setattr(project_adapter.subprocess, 'CREATE_NO_WINDOW', 0x8000000, raising=False)
    monkeypatch.setattr(project_adapter.subprocess, 'Popen', fake_popen)

    status = adapter.start_worker()

    assert status.running is True
    assert status.pid == 501
    assert captured['kwargs']['creationflags'] == 0x200 | 0x8000000


def test_start_telegram_bot_tracks_pid_without_locking_log(tmp_path: Path, monkeypatch) -> None:
    adapter = setup_project(tmp_path, 'alpha')
    write_json(tmp_path / 'control' / 'telegram_bot_v2.json', {'token': 'abc123', 'allowed_chat_ids': [12345]})
    captured: dict[str, object] = {}

    class DummyProcess:
        pid = 777

    def fake_popen(cmd, **kwargs):
        captured['cmd'] = cmd
        captured['kwargs'] = kwargs
        return DummyProcess()

    monkeypatch.setattr(project_adapter.subprocess, 'Popen', fake_popen)

    status = adapter.start_telegram_bot()

    assert status.running is True
    assert status.pid == 777
    assert captured['cmd'][2].endswith('telegram_control_bot.py')
    state = adapter.get_control_state()
    assert state['telegram_bot_pid'] == 777
    # The bot's JournalHandler opens the log per event so Windows can rotate it.
    assert captured['kwargs']['stdout'] == project_adapter.subprocess.DEVNULL
    assert captured['kwargs']['stderr'] == project_adapter.subprocess.STDOUT
    assert 'YARA_WORKER_CAPTURED' not in captured['kwargs']['env']
    assert adapter.telegram_log_path.name == 'telegram_control_bot_v2.log'


def test_start_all_skips_telegram_when_not_ready(tmp_path: Path, monkeypatch) -> None:
    adapter = setup_project(tmp_path, 'alpha')
    monkeypatch.setattr(ProjectAdapter, 'start_worker', lambda self: WorkerStatus(running=True, pid=321))

    result = adapter.start_all()

    assert result['worker'].pid == 321
    assert result['telegram'] is None
