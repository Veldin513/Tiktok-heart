from __future__ import annotations

from pathlib import Path

import yara_app.project_adapter as project_adapter
from tests.support.project import setup_project, write_json


def test_profile_worker_logs_live_under_profiles_logs(tmp_path: Path, monkeypatch) -> None:
    adapter = setup_project(tmp_path, 'alpha')
    captured: dict[str, object] = {}

    class DummyProcess:
        pid = 321

    def fake_popen(cmd, **kwargs):
        captured['cmd'] = cmd
        captured['kwargs'] = kwargs
        return DummyProcess()

    monkeypatch.setattr(project_adapter.subprocess, 'Popen', fake_popen)

    adapter.start_worker()

    stdout_name = Path(captured['kwargs']['stdout'].name)
    assert stdout_name.name == 'tiktok_worker.out.log'
    assert stdout_name.parent == tmp_path / 'profiles' / 'alpha' / 'logs'


def test_one_off_worker_uses_its_own_stdout_without_switching_schedule(tmp_path, monkeypatch):
    adapter = setup_project(tmp_path, 'alpha')
    write_json(adapter.profiles_path, {'alpha': [], 'beta': [{'name': 'demo'}]})
    captured = []
    monkeypatch.setattr(adapter, '_launch_python_process', lambda **kwargs: captured.append(kwargs))
    adapter.start_profile_worker('beta')
    assert captured[0]['extra_args'] == ['beta']
    assert captured[0]['stdout_path'] == tmp_path / 'profiles/beta/logs/tiktok_worker.out.log'
    assert adapter.get_control_state()['active_profile'] == 'alpha'
    assert adapter.log_files()['worker_stdout'].parent == tmp_path / 'profiles/alpha/logs'


def test_legacy_log_uses_selected_profile_even_if_it_is_not_first(tmp_path):
    adapter = setup_project(tmp_path, 'beta')
    write_json(adapter.profiles_path, {'alpha': [], 'beta': []})
    (tmp_path / 'tiktok_worker.out.log').write_text('legacy', encoding='utf-8')
    adapter.ensure_runtime_files()
    assert adapter.log_files()['worker_stdout'].read_text() == 'legacy'
    assert not (tmp_path / 'profiles/alpha/logs/tiktok_worker.out.log').exists()


def test_legacy_root_logs_are_migrated_to_runtime_log_folders(tmp_path: Path) -> None:
    adapter = setup_project(tmp_path, 'alpha')
    legacy_worker = tmp_path / 'tiktok_worker.out.log'
    legacy_launcher = tmp_path / 'launcher.log'
    legacy_worker.write_text('worker legacy\n', encoding='utf-8')
    legacy_launcher.write_text('launcher legacy\n', encoding='utf-8')

    adapter.ensure_runtime_files()

    assert not legacy_worker.exists()
    assert not legacy_launcher.exists()
    assert (tmp_path / 'profiles' / 'alpha' / 'logs' / 'tiktok_worker.out.log').read_text(encoding='utf-8') == 'worker legacy\n'
    assert (tmp_path / 'logs' / 'launcher.log').read_text(encoding='utf-8') == 'launcher legacy\n'


def test_locked_cleanup_cannot_append_legacy_log_on_every_refresh(tmp_path, monkeypatch):
    adapter = setup_project(tmp_path)
    adapter.ensure_runtime_files()
    dst = adapter.worker_stdout_path
    dst.write_bytes(b'current\r\n')
    src = tmp_path / dst.name
    src.write_bytes(b'old\r\n')
    unlink = Path.unlink

    def busy(path, *args, **kwargs):
        if path in (src, dst.with_name(dst.name + '.legacy')):
            raise PermissionError
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'unlink', busy)
    for _ in range(3):
        adapter.get_profiles()
    assert dst.read_bytes() == b'current\r\nold\r\n'
    assert not src.exists()
    assert dst.with_name(dst.name + '.legacy').read_bytes() == b'old\r\n'
