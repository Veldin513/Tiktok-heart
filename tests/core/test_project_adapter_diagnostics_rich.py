from __future__ import annotations

import json
from pathlib import Path

import yara_app.project_adapter as project_adapter
from tests.support.project import write_json
from yara_app.project_adapter import ProjectAdapter


def test_dependency_report_tracks_runtime_packages(tmp_path: Path) -> None:
    report = ProjectAdapter(tmp_path).dependency_report()
    required = {item["module"] for item in report["modules"] if item["required"]}
    assert {"certifi", "cryptography", "psutil", "playwright"} <= required
    assert all(item["module"] != "requests" for item in report["modules"])
    assert "requirements.txt" in report["commands"]["runtime"]


def test_message_pool_normalization_and_stats(tmp_path: Path) -> None:
    (tmp_path / 'message_pool.txt').write_text('# comments\nhello\n\nhello\nworld\n', encoding='utf-8')
    adapter = ProjectAdapter(tmp_path)

    stats = adapter.get_message_pool_stats()
    assert stats['count'] == 2
    assert stats['comment_lines'] == 1
    assert stats['duplicate_count'] == 1

    normalized = adapter.normalize_message_pool_text('# comments\nhello\n\nhello\nworld\n')
    assert normalized == '# comments\nhello\nworld\n'


def test_diagnostics_explains_json_statuses(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path / 'local'))
    write_json(tmp_path / 'control' / 'profiles.json', {'alpha': []})
    write_json(tmp_path / 'control' / 'control_state.json', {'active_profile': 'alpha'})
    write_json(tmp_path / 'control' / 'telegram_bot_v2.json', {'token': 'abc'})
    (tmp_path / 'message_pool.txt').write_text('hello\nhello\n', encoding='utf-8')
    (tmp_path / 'tiktok_checker.py').write_text('print("ok")\n', encoding='utf-8')
    (tmp_path / 'telegram_control_bot.py').write_text('print("tg")\n', encoding='utf-8')
    (tmp_path / 'BUILD_INFO.json').write_text(json.dumps({'build': 'test-build'}, ensure_ascii=False), encoding='utf-8')

    adapter = ProjectAdapter(tmp_path)
    diag = adapter.diagnostics()

    assert 'health_score' in diag
    assert 'issues' in diag
    assert 'recommendations' in diag
    json_items = [
        item
        for item in diag['file_details']
        if item['kind'] == 'json' and item.get('file_kind') in {'profiles', 'control_state', 'telegram_config'}
    ]
    assert json_items
    assert all(item['valid'] is True for item in json_items)
    assert all('JSON' in item['status'] for item in json_items)
    assert all(item['meaning'] for item in json_items)


def test_start_worker_preserves_dry_run_before_launch(tmp_path: Path, monkeypatch) -> None:
    write_json(tmp_path / 'control' / 'profiles.json', {'alpha': []})
    write_json(tmp_path / 'control' / 'control_state.json', {'active_profile': 'alpha', 'dry_run': True})
    (tmp_path / 'tiktok_checker.py').write_text('print("ok")\n', encoding='utf-8')
    adapter = ProjectAdapter(tmp_path)

    class DummyProcess:
        pid = 1234

    monkeypatch.setattr(project_adapter.subprocess, 'Popen', lambda *args, **kwargs: DummyProcess())

    adapter.start_worker()

    state = adapter.get_control_state()
    assert state['dry_run'] is True


def test_reset_runtime_flags_preserves_dry_run(tmp_path: Path) -> None:
    write_json(tmp_path / 'control' / 'profiles.json', {'alpha': []})
    write_json(tmp_path / 'control' / 'control_state.json', {'active_profile': 'alpha', 'dry_run': True, 'paused': True, 'stop_requested': True})
    adapter = ProjectAdapter(tmp_path)

    state = adapter.reset_runtime_flags()

    assert state['dry_run'] is True
    assert state['paused'] is False
    assert state['stop_requested'] is False


def test_desktop_report_reads_shared_inputs_once_per_refresh(tmp_path, monkeypatch):
    from collections import Counter

    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path / 'local'))
    write_json(tmp_path / 'control/profiles.json', {'alpha': []})
    write_json(tmp_path / 'control/control_state.json', {'active_profile': 'alpha'})
    adapter = ProjectAdapter(tmp_path)
    adapter.ensure_runtime_files()
    monkeypatch.setattr(adapter, 'get_worker_schedule_status_cached', lambda: {})
    monkeypatch.setattr(adapter, 'list_google_chrome_profiles', lambda: [])
    calls = Counter()

    def tracked(name, method):
        def count(*args, **kwargs):
            calls[name, args[0] if args else None] += 1
            return method(*args, **kwargs)
        return count

    queue = adapter.worker_queue()
    monkeypatch.setattr(adapter, 'worker_queue', lambda: queue)
    monkeypatch.setattr(queue, 'read', tracked('queue', queue.read))
    write_json(adapter.telegram_config_path, {'token': 'only-test', 'allowed_chat_ids': [1]})
    monkeypatch.setattr(Path, 'open', tracked('open', Path.open))
    for name in ('tail_file', 'get_current_run_snapshot', 'get_run_history_snapshot'):
        monkeypatch.setattr(adapter, name, tracked(name, getattr(adapter, name)))
    old = '[ERROR] previous failure'
    start = '01.01.2026 10:00:00 [INFO] #abf00021 · Старт процесса · PID 1'
    adapter.worker_stdout_path.write_text(old + '\n' + start + '\n', encoding='utf8')
    history = tmp_path / 'profiles/alpha/artifacts/run_history.jsonl'
    history.parent.mkdir(exist_ok=True)
    # A missing state file invokes a separate recovery scan for a complete terminal record.
    write_json(history.with_name('run_state.json'), {'run_id': 'a' * 32, 'status': 'skipped', 'reason': 'cooldown'})
    state_path = history.with_name('run_state.json')
    summary_path = history.with_name('run_summary.json')
    write_json(summary_path, {'run_id': 'a' * 32, 'skipped_count': 1})
    write_json(tmp_path / 'BUILD_INFO.json', {'version': '2.6.1'})
    write_json(tmp_path / 'package.json', {'version': '2.6.0'})
    calls.clear()
    phase = json.dumps({'event': 'phase_timing', 'elapsed_ms': 6000})
    history.write_text((phase + '\n') * 50 + 'broken\n' + (phase + '\n') * 40, encoding='utf8')
    report = adapter.diagnostics()
    assert calls['queue', None] == 1
    assert report['telegram_ready'] and 'only-test' not in str(report)
    assert calls['get_run_history_snapshot', 'alpha'] == 1
    assert len(report['run_history']) == 40 and report['run_history_state']['status'] == 'ok'
    assert report['worker_lifecycle']['slow_count'] == 12
    assert report['performance']['worker']['warning_count'] == 90
    assert report['health']['log_summary']['worker']['errors'] == 0
    assert report['recent_worker_stdout'] == [old, start]
    assert calls['get_current_run_snapshot', 'alpha'] == 1
    assert sum(count for (name, _), count in calls.items() if name == 'get_current_run_snapshot') == 1
    for item in report['file_details']:
        kind = item.get('file_kind', item['kind'])
        if not kind.startswith('run_'):
            assert report['files'][kind] == item['exists']
    assert 'installation' in report['files'] and 'run_state' not in report['files']
    for path in (adapter.profiles_path, adapter.control_state_path, adapter.telegram_config_path,
                 state_path, summary_path, tmp_path / 'BUILD_INFO.json'):
        assert calls['open', path] == 1
    assert calls['open', tmp_path / 'package.json'] == 0
    assert report['app']['version'] == '2.6.1'
    assert report['run']['skipped_count'] == 1
    for path in (adapter.worker_stdout_path, adapter.launcher_log_path, adapter.telegram_log_path):
        assert calls['tail_file', path] == 1
    adapter.worker_stdout_path.write_text('[ERROR] new error', encoding='utf8')
    write_json(summary_path, {'run_id': 'a' * 32, 'skipped_count': 2})
    current = adapter.diagnostics()
    assert current['run']['skipped_count'] == 2
    assert current['recent_worker_stdout'] == ['[ERROR] new error']
    assert current['health']['log_summary']['worker']['errors'] == 1


def test_report_never_reopens_a_rejected_run_file(tmp_path, monkeypatch):
    from yara_app import run_overview

    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path / 'local'))
    write_json(tmp_path / 'control/profiles.json', {'alpha': []})
    state = tmp_path / 'profiles/alpha/artifacts/run_state.json'
    write_json(state, {'status': 'success'})
    adapter = ProjectAdapter(tmp_path)
    monkeypatch.setattr(adapter, 'get_worker_schedule_status_cached', lambda: {})
    monkeypatch.setattr(adapter, 'list_google_chrome_profiles', lambda: [])
    original = run_overview.run_file_stat

    def reject(path):
        if path == state:
            raise PermissionError
        return original(path)

    monkeypatch.setattr(run_overview, 'run_file_stat', reject)
    opened = Path.open

    def checked_open(path, *args, **kwargs):
        assert path != state
        return opened(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'open', checked_open)
    report = adapter.diagnostics()
    assert report['run']['reason'] == 'run_unreadable'
    details = {row.get('file_kind'): row for row in report['file_details']}
    assert not details['run_state']['valid'] and not details['run_summary']['exists']


def test_log_tail_reads_only_needed_suffix_on_utf8_boundary(tmp_path, monkeypatch):
    import io

    adapter = ProjectAdapter(tmp_path)
    path = tmp_path / 'worker.log'
    text = 'данные🦊' * 10000
    raw = ('old\r\n' * 40000 + text + '\r\n\r\nпоследняя').encode()

    class Counter(io.BytesIO):
        bytes_read = 0

        def read(self, n=-1):
            chunk = super().read(n)
            self.bytes_read += len(chunk)
            return chunk

    stream = Counter(raw)
    monkeypatch.setattr(Path, 'open', lambda *_args, **_kwargs: stream)
    assert adapter.tail_file(path, lines=3) == [text, '', 'последняя']
    assert stream.bytes_read < len(raw) // 2


def test_tail_skips_partial_records_at_byte_limit(tmp_path, monkeypatch):
    adapter = ProjectAdapter(tmp_path)
    path = tmp_path / 'worker.log'
    suffix = 'проверка\r\nготово'.encode()
    monkeypatch.setattr('yara_app.desktop_diagnostics.LOG_PAGE_BYTES', len(suffix))
    path.write_bytes(b'old\n' + suffix)
    assert adapter.tail_file(path) == ['проверка', 'готово']
    path.write_bytes(b'old' + suffix)
    assert adapter.tail_file(path) == ['готово']
    path.write_bytes(b'x' * 40000 + b'[ERROR]')
    assert adapter.tail_file(path) == []
