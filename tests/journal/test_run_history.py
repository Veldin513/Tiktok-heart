from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.support.project import write_json
from yara_app.project_adapter import ProjectAdapter
from yara_app.run_history import trim_run_history


@pytest.mark.parametrize(('initial', 'later', 'reason', 'check'), [
    ('paused', None, 'paused', False),
    ('paused', None, 'paused', True),
    (None, 'paused', 'paused', True),
    (None, 'stop_requested', 'stop_requested', True),
])
def test_early_stop_is_consistent_across_overview_and_journal(tmp_path, monkeypatch, initial, later, reason, check):
    import yara_app.tiktok_checker as checker
    from yara_app.run_activity import profile_activity

    write_json(tmp_path / 'control/profiles.json', {'alpha': []})
    write_json(tmp_path / 'control/control_state.json', {'active_profile': 'alpha'})
    artifacts = tmp_path / 'profiles/alpha/artifacts'
    artifacts.mkdir(parents=True)
    state = SimpleNamespace(paused=initial == 'paused', stop_requested=False, dry_run=check, last_run_pid=None)
    released = []

    def update(**fields):
        vars(state).update(fields)
        if fields.get('last_run_pid') and later:
            setattr(state, later, True)

    monkeypatch.setattr(checker, 'ACTIVE_PROFILE', 'alpha')
    monkeypatch.setattr(checker, 'RUN_ID', None)
    monkeypatch.setattr(checker.sys, 'argv', ['worker.py', 'alpha', '--queue-run-id=' + 'a' * 32])
    monkeypatch.setattr(checker, 'RUN_STATE_FILE', artifacts / 'run_state.json')
    monkeypatch.setattr(checker, 'RUN_HISTORY_FILE', artifacts / 'run_history.jsonl')
    monkeypatch.setattr(checker, 'run_lock', SimpleNamespace(acquire=lambda: True, release=lambda: released.append(True)))
    monkeypatch.setattr(checker.atexit, 'register', lambda *_a: None)
    monkeypatch.setattr(checker, 'control_store', SimpleNamespace(load_state=lambda: state, update_state=update,
                        load_profiles=lambda: pytest.fail('A stopped worker must not reach profile loading')))
    monkeypatch.setattr(checker, 'log_lifecycle', lambda *_a, **_kw: None)
    checker.check_tiktok_streak()
    assert released == [True]
    adapter = ProjectAdapter(tmp_path)
    current = adapter.get_current_run_snapshot('alpha')
    row, = profile_activity(adapter, 'alpha')['runs']
    assert current['run_id'] == row['run_id']
    assert current['reason'] == reason and current['completed_at']
    assert current['run_id'] == 'a' * 32
    assert current['outcome'] == row['outcome']
    assert row['check'] is check and row['outcome']['code'] == 'stopped'
    assert ('Проверка' in row['outcome']['label']) is check


@pytest.mark.parametrize('sent', [False, True])
def test_late_check_is_not_confused_with_mixed_delivery(tmp_path, sent):
    results = [{'success': False, 'skipped': True, 'reason': 'dry_run'}]
    if sent:
        results.append({'success': True, 'confirmation': 'server_ack'})
    write_json(tmp_path / 'profiles/alpha/artifacts/run_summary.json', {
        'status': 'partial' if sent else 'skipped', 'dry_run': False,
        'success_count': int(sent), 'skipped_count': 1, 'results': results,
    })
    current = ProjectAdapter(tmp_path).get_current_run_snapshot('alpha')
    assert current['dry_run'] is (not sent)
    if sent:
        assert current['outcome']['code'] == 'partial'
        assert current['outcome']['confirmed_count'] == 1
    else:
        assert current['outcome']['label'] == 'Проверка без отправки'


def test_unknown_target_is_preserved_when_run_fails_offline(tmp_path, monkeypatch):
    import yara_app.tiktok_checker as checker
    from yara_app.notifications import report_text

    adapter = ProjectAdapter(tmp_path)
    profiles = {'alpha': [{'name': 'alice'}, {'name': 'bob'}]}
    write_json(tmp_path / 'control/profiles.json', profiles)
    write_json(tmp_path / 'control/control_state.json', {'active_profile': 'alpha'})
    artifacts = tmp_path / 'profiles/alpha/artifacts'
    artifacts.mkdir(parents=True)
    reports = []
    state = SimpleNamespace(paused=False, dry_run=False, stop_requested=False, last_run_pid=None)
    monkeypatch.setattr(checker, 'ACTIVE_PROFILE', 'alpha')
    monkeypatch.setattr(checker, 'RUN_ID', None)
    monkeypatch.setattr(checker, 'PATHS', SimpleNamespace(artifacts_dir=artifacts))
    monkeypatch.setattr(checker, 'RUN_STATE_FILE', artifacts / 'run_state.json')
    monkeypatch.setattr(checker, 'RUN_HISTORY_FILE', artifacts / 'run_history.jsonl')
    monkeypatch.setattr(checker, 'run_lock', SimpleNamespace(acquire=lambda: True, release=lambda: None))
    monkeypatch.setattr(checker.atexit, 'register', lambda *_a: None)
    monkeypatch.setattr(checker, 'control_store', SimpleNamespace(load_state=lambda: state,
        update_state=lambda **_k: None, load_profiles=lambda: profiles))
    monkeypatch.setattr(checker, 'log_lifecycle', lambda *_a, **_kw: None)
    monkeypatch.setattr(checker, 'save_run_summary', lambda _summary: None)
    monkeypatch.setattr(checker, 'wait_for_internet', lambda: False)
    monkeypatch.setattr(checker, 'notify_worker_result', lambda _a, summary, **kw: reports.append(report_text(summary, **kw)))
    monkeypatch.setattr(checker, 'auth_coord_adapter', SimpleNamespace(base_dir=tmp_path,
        scheduler=SimpleNamespace(reanchor_from_queue=lambda: {}), resume_worker_queue=lambda: None))

    def ready(targets, summary):
        summary.add_result(target=targets[0].name, success=False, skipped=True, reason='delivery_unconfirmed')
        return targets[1:]

    monkeypatch.setattr(checker, 'ready_targets_for_run', ready)
    checker.check_tiktok_streak()
    current = adapter.get_current_run_snapshot()
    finished = next(entry for entry in adapter.get_run_history() if entry['event'] == 'run_finished')
    assert current['outcome']['code'] == finished['outcome']['code'] == 'unknown'
    assert current['reason'] == finished['reason'] == 'offline'
    assert finished['total_targets'] == 2 and finished['unconfirmed_count'] == 1
    assert finished['dry_run'] is current['summary']['dry_run'] is False
    assert 'требует проверки' in reports[0] and 'Нет соединения' in reports[0]


def test_get_run_history_reads_recent_jsonl_entries(tmp_path: Path) -> None:
    write_json(tmp_path / "control" / "profiles.json", {"alpha": []})
    write_json(tmp_path / "control" / "control_state.json", {"active_profile": "alpha"})
    history = tmp_path / "profiles" / "alpha" / "artifacts" / "run_history.jsonl"
    history.parent.mkdir(parents=True)
    history.write_text(
        "\n".join(
            [
                json.dumps({"event": "run_started", "time": "2026-05-02 01:00:00"}),
                "not-json",
                json.dumps({"event": "target_result", "target": "alice", "success": True}),
            ]
        ),
        encoding="utf-8",
    )

    items = ProjectAdapter(tmp_path).get_run_history(limit=5)

    assert [item["event"] for item in items] == ["run_started", "target_result"]
    assert items[1]["target"] == "alice"
    assert items[1]["profile_name"] == "alpha"


def test_current_run_snapshot_exposes_terminal_result_metadata(tmp_path: Path) -> None:
    write_json(tmp_path / "control" / "profiles.json", {"alpha": []})
    write_json(tmp_path / "control" / "control_state.json", {"active_profile": "alpha"})
    artifacts = tmp_path / "profiles" / "alpha" / "artifacts"
    write_json(
        artifacts / "run_state.json",
        {
            "status": "success",
            "timestamp": 1000.0,
            "completed_at": 999.0,
            "reason": "",
            "total_targets": 1,
        },
    )
    write_json(
        artifacts / "run_summary.json",
        {
            "total_targets": 1,
            "success_count": 1,
            "skipped_count": 0,
            "failed_count": 0,
            "duration_seconds": 12.5,
            "results": [],
        },
    )

    run = ProjectAdapter(tmp_path).get_current_run_snapshot()

    assert run["status"] == "success"
    assert run["updated_at"] == 999.0
    assert run["completed_at"] == 999.0
    assert run["is_active"] is False
    assert run["success_count"] == 1
    assert run['delivery_verified'] is False


def test_current_run_snapshot_upgrades_legacy_idle_summary(tmp_path: Path) -> None:
    write_json(tmp_path / "control" / "profiles.json", {"alpha": []})
    write_json(tmp_path / "control" / "control_state.json", {"active_profile": "alpha"})
    artifacts = tmp_path / "profiles" / "alpha" / "artifacts"
    write_json(artifacts / "run_state.json", {"status": "idle", "timestamp": 1000.0})
    write_json(
        artifacts / "run_summary.json",
        {
            "total_targets": 2,
            "success_count": 1,
            "skipped_count": 0,
            "failed_count": 1,
            "results": [],
        },
    )

    run = ProjectAdapter(tmp_path).get_current_run_snapshot()

    assert run["status"] == "partial"


def test_trim_run_history_keeps_complete_recent_json_records(tmp_path: Path) -> None:
    history = tmp_path / "run_history.jsonl"
    rows = [
        json.dumps({"event": "phase_timing", "index": index, "detail": "x" * 80})
        for index in range(80)
    ]
    history.write_text("\n".join(rows) + "\n", encoding="utf-8")

    trim_run_history(history, max_bytes=1_000, keep_bytes=600)

    kept = [json.loads(line) for line in history.read_text(encoding="utf-8").splitlines()]
    assert history.stat().st_size < 1_000
    assert kept
    assert kept[-1]["index"] == 79


def test_get_run_history_reads_recent_tail_without_partial_json_record(tmp_path: Path) -> None:
    write_json(tmp_path / "control" / "profiles.json", {"alpha": []})
    write_json(tmp_path / "control" / "control_state.json", {"active_profile": "alpha"})
    history = tmp_path / "profiles" / "alpha" / "artifacts" / "run_history.jsonl"
    history.parent.mkdir(parents=True)
    rows = [
        json.dumps({"event": "phase_timing", "index": index, "detail": "x" * 2_000})
        for index in range(300)
    ]
    history.write_text("\n".join(rows) + "\n", encoding="utf-8")

    items = ProjectAdapter(tmp_path).get_run_history(limit=3)

    assert [item["index"] for item in items] == [297, 298, 299]


def test_history_accepts_blank_lines_and_bom_between_legacy_records(tmp_path):
    from codecs import BOM_UTF8

    path = tmp_path / 'profiles/alpha/artifacts/run_history.jsonl'
    path.parent.mkdir(parents=True)
    path.write_bytes(BOM_UTF8 + b'{"event":"legacy"}\r\n\n \t\r\n' +
                     BOM_UTF8 + b'{"event":"start"}\r{"event":"end","profile_name":"alpha"}\n\n')
    history = ProjectAdapter(tmp_path).get_run_history_snapshot('alpha')
    assert history['status'] == 'ok' and history['damaged_records'] == 0
    assert [row['event'] for row in history['items']] == ['legacy', 'start', 'end']


def test_blank_lines_do_not_hide_invalid_utf8_or_truncated_history(tmp_path):
    path = tmp_path / 'profiles/alpha/artifacts/run_history.jsonl'
    path.parent.mkdir(parents=True)
    path.write_bytes(b'\n{"event":"ok"}\n{"event":"bad\xff"}\r\n \n{"event":')
    history = ProjectAdapter(tmp_path).get_run_history_snapshot('alpha')
    assert history['status'] == 'partial' and history['message']
    assert history['damaged_records'] == 2
    assert [row['event'] for row in history['items']] == ['ok']


def test_running_legacy_summary_is_not_verified_as_current_delivery(tmp_path: Path) -> None:
    write_json(tmp_path / 'control/profiles.json', {'alpha': []})
    write_json(tmp_path / 'control/control_state.json', {'active_profile': 'alpha'})
    artifacts = tmp_path / 'profiles/alpha/artifacts'
    write_json(artifacts / 'run_state.json', {'status': 'running'})
    write_json(artifacts / 'run_summary.json', {
        'success_count': 1, 'results': [{'success': True, 'confirmation': 'server_ack'}]})
    run = ProjectAdapter(tmp_path).get_current_run_snapshot()
    assert run['success_count'] == 1  # Keep legacy progress fields compatible.
    assert run['delivery_verified'] is False
    assert run['outcome']['code'] == 'running'


def test_new_run_cannot_inherit_previous_success_or_telegram_report(tmp_path):
    write_json(tmp_path / 'control/profiles.json', {'alpha': []})
    write_json(tmp_path / 'control/control_state.json', {'active_profile': 'alpha'})
    artifacts = tmp_path / 'profiles/alpha/artifacts'
    write_json(artifacts / 'run_state.json', {'run_id': 'a' * 32, 'status': 'starting'})
    write_json(artifacts / 'run_summary.json', {'run_id': 'b' * 32, 'success_count': 1,
        'results': [{'success': True, 'confirmation': 'server_ack'}]})
    write_json(artifacts / ('notification_' + 'b' * 32 + '.json'), {'run_id': 'b' * 32, 'notification': {'ok': True}})
    run = ProjectAdapter(tmp_path).get_current_run_snapshot()
    assert run['success_count'] == 0 and not run['delivery_verified']
    assert run['notification'] is None
    write_json(artifacts / ('notification_' + 'a' * 32 + '.json'), {'run_id': 'a' * 32, 'notification': {'ok': False}})
    assert ProjectAdapter(tmp_path).get_current_run_snapshot()['notification'] == {'ok': False}


def test_summary_alone_keeps_matching_notification_and_reason(tmp_path):
    artifacts = tmp_path / 'profiles/alpha/artifacts'
    run_id = 'a' * 32
    write_json(artifacts / 'run_summary.json', {
        'run_id': run_id, 'profile_name': 'alpha', 'reason': 'send_rejected',
        'failed_count': 1, 'results': [{'success': False, 'reason': 'send_rejected'}],
    })
    write_json(artifacts / f'notification_{run_id}.json', {'run_id': run_id, 'notification': {'ok': True}})
    run = ProjectAdapter(tmp_path).get_current_run_snapshot('alpha')
    assert run['notification'] == {'ok': True}
    assert run['reason'] == 'send_rejected' and run['outcome']['code'] == 'rejected'


@pytest.mark.parametrize(('skip_reason', 'status'), [('cooldown', 'partial'), ('stop_requested', 'stopped')])
def test_summary_alone_respects_skipped_targets_and_stop(tmp_path, skip_reason, status):
    artifacts = tmp_path / 'profiles/alpha/artifacts'
    write_json(artifacts / 'run_summary.json', {
        'profile_name': 'alpha', 'success_count': 1, 'skipped_count': 1, 'total_targets': 2,
        'results': [{'success': True, 'confirmation': 'server_ack'},
                    {'success': False, 'skipped': True, 'reason': skip_reason}],
    })
    run = ProjectAdapter(tmp_path).get_current_run_snapshot('alpha')
    assert run['status'] == status
    assert run['outcome']['code'] == 'partial'


def test_missing_receipts_do_not_turn_success_into_empty_history(tmp_path):
    artifacts = tmp_path / 'profiles/alpha/artifacts'
    write_json(artifacts / 'run_state.json', {'run_id': 'a' * 32, 'status': 'success'})
    write_json(artifacts / 'run_summary.json', {'run_id': 'b' * 32, 'success_count': 1})
    run = ProjectAdapter(tmp_path).get_current_run_snapshot('alpha')
    assert run['outcome']['code'] == 'unknown'
    assert not run['delivery_verified']


@pytest.mark.parametrize('inline', [True, False])
@pytest.mark.parametrize(('profile', 'state_id', 'summary_id'), [
    ('alpha', 'a' * 32, 'b' * 32),
    ('beta', 'a' * 32, 'a' * 32),
    ('alpha', None, 'b' * 32),
    ('alpha', 'broken', 'broken'),
])
def test_mismatched_results_never_appear_as_accepted(tmp_path, inline, profile, state_id, summary_id):
    artifacts = tmp_path / 'profiles/alpha/artifacts'
    state = {'profile_name': 'alpha', 'status': 'success', 'run_id': state_id}
    summary = {'profile_name': profile, 'run_id': summary_id, 'success_count': 1, 'notification': {'ok': True},
               'results': [{'target': 'someone', 'success': True, 'confirmation': 'server_ack'}]}
    if inline:
        state['summary'] = summary
    else:
        write_json(artifacts / 'run_summary.json', summary)
    write_json(artifacts / 'run_state.json', state)
    run = ProjectAdapter(tmp_path).get_current_run_snapshot('alpha')
    assert run['summary'] == {} and run['notification'] is None
    assert not run['delivery_verified'] and run['outcome']['code'] != 'accepted'


def test_foreign_state_and_history_entries_are_not_exposed(tmp_path):
    artifacts = tmp_path / 'profiles/alpha/artifacts'
    write_json(artifacts / 'run_state.json', {'profile_name': 'beta', 'status': 'running', 'current_target': 'other'})
    events = [{'profile_name': 'alpha', 'event': 'run_started'}, {'event': 'legacy'},
              {'profile_name': 'beta', 'event': 'target_result', 'target': 'other'}]
    (artifacts / 'run_history.jsonl').write_text('\n'.join(map(json.dumps, events)), encoding='utf-8')
    adapter = ProjectAdapter(tmp_path)
    run = adapter.get_current_run_snapshot('alpha')
    assert not run['is_active'] and run['current_target'] is None
    history = adapter.get_run_history_snapshot('alpha', limit=2)
    assert [item['event'] for item in history['items']] == ['run_started', 'legacy']
    assert history['damaged_records'] == 1


def test_partial_summary_does_not_break_overview_or_mix_acknowledgements(tmp_path):
    artifacts = tmp_path / 'profiles/alpha/artifacts'
    write_json(artifacts / 'run_state.json', {'profile_name': 'alpha', 'run_id': 'a' * 32,
                                             'status': 'failed', 'timestamp': 'bad'})
    write_json(artifacts / 'run_summary.json', {'run_id': 'a' * 32, 'success_count': 'bad',
                                               'results': 42, 'failed_count': 1, 'duration_seconds': 'NaN'})
    run = ProjectAdapter(tmp_path).get_current_run_snapshot('alpha')
    assert run['outcome']['code'] == 'failed' and run['failed_count'] == 1
    assert not run['delivery_verified'] and run['results_count'] == 0
    assert run['summary']['results'] == [] and run['updated_at'] is None
    assert run['duration_seconds'] == 0
    json.dumps(run, allow_nan=False)


def test_history_append_after_torn_record_keeps_next_attempt_intact(tmp_path):
    from yara_app.run_history import append_run_event

    path = tmp_path / 'run_history.jsonl'
    path.write_bytes(b'{"event":"run_started"')
    append_run_event(path, {'event': 'run_failed', 'reason': 'queue_interrupted', 'password': 'private'})
    append_run_event(path, {'event': 'run_started', 'profile_name': 'alpha'})
    torn, failed, started = path.read_text(encoding='utf-8').splitlines()
    assert torn == '{"event":"run_started"'
    assert json.loads(failed)['password'] == '<redacted>'
    assert json.loads(started)['profile_name'] == 'alpha'


def test_locked_history_survives_reopen_without_duplicate_targets_or_secrets(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from yara_app.fileio import file_lock
    from yara_app.run_history import append_run_event

    path = tmp_path / 'run_history.jsonl'
    pending = path.with_name(path.name + '.pending')
    events = [{'event': 'run_started'}, {'event': 'target_result', 'password': 'private-marker'},
              {'event': 'run_finished', 'status': 'skipped'}]
    with file_lock(path), ThreadPoolExecutor(1) as pool:
        for i, event in enumerate(events):
            record = {'run_id': 'a' * 32, 'timestamp': i + 1, **event}
            pool.submit(append_run_event, path, record).result(timeout=3)
    assert b'private-marker' not in pending.read_bytes()
    # Process exit between copying part of the backlog and clearing it.
    saved = pending.read_bytes().splitlines(keepends=True)
    path.write_bytes(b''.join(saved[:2]) + saved[2][:3])
    append_run_event(path, {'event': 'run_started', 'run_id': 'b' * 32})
    append_run_event(path, {'event': 'run_finished', 'run_id': 'b' * 32})
    items = [json.loads(line) for line in path.read_bytes().splitlines()]
    assert [row['event'] for row in items] == ['run_started', 'target_result', 'run_finished', 'run_started', 'run_finished']
    assert [row['run_id'] for row in items] == ['a' * 32] * 3 + ['b' * 32] * 2
    assert b'private-marker' not in path.read_bytes() and not pending.stat().st_size


def test_history_replays_after_file_itself_is_locked(tmp_path):
    from yara_app.run_history import append_run_event

    path = tmp_path / 'run_history.jsonl'
    path.mkdir()
    append_run_event(path, {'event': 'run_finished', 'run_id': 'a' * 32})
    path.rmdir()
    append_run_event(path, {'event': 'run_started', 'run_id': 'b' * 32})
    assert [json.loads(line)['run_id'] for line in path.read_bytes().splitlines()] == ['a' * 32, 'b' * 32]


@pytest.mark.parametrize('oversized', [False, True])
def test_bad_backlog_cannot_block_writable_history(tmp_path, monkeypatch, oversized):
    from yara_app import run_history

    path = tmp_path / 'run_history.jsonl'
    pending = path.with_name(path.name + '.pending')
    if oversized:
        monkeypatch.setattr(run_history, 'RUN_HISTORY_MAX_BYTES', 512)
        pending.write_bytes(b'X' * 513)
    else:
        pending.mkdir()
    run_history.append_run_event(path, {'event': 'run_started', 'run_id': 'a' * 32})
    assert json.loads(path.read_bytes())['event'] == 'run_started'
    assert pending.exists()


@pytest.mark.parametrize('transfer', ['missing', 'none', 'prefix', 'torn', 'all'])
def test_deferred_events_visible_once_before_during_and_after_replay(tmp_path, transfer):
    from yara_app.run_history import append_run_event

    adapter = ProjectAdapter(tmp_path)
    path = tmp_path / 'profiles/alpha/artifacts/run_history.jsonl'
    path.parent.mkdir(parents=True)
    pending = path.with_suffix('.jsonl.pending')
    rows = [json.dumps({'profile_name': 'alpha', 'run_id': 'a' * 32, 'event': event}).encode() + b'\n'
            for event in ('run_started', 'target_result', 'run_finished')]
    pending.write_bytes(b''.join(rows))
    old = b'{"event":"older"}\n'
    if transfer != 'missing':
        copied = {'none': b'', 'prefix': rows[0], 'torn': rows[0] + rows[1][:20], 'all': b''.join(rows)}
        path.write_bytes(old + copied[transfer])
    expected = ([] if transfer == 'missing' else ['older']) + ['run_started', 'target_result', 'run_finished']
    originals = [(p, p.read_bytes(), p.stat().st_mtime_ns) for p in (path, pending) if p.exists()]
    for _ in range(2):
        history = adapter.get_run_history_snapshot('alpha')
        assert [row['event'] for row in history['items']] == expected
        assert history['status'] == 'ok'
    assert all(p.read_bytes() == data and p.stat().st_mtime_ns == stamp for p, data, stamp in originals)
    assert path.exists() == (transfer != 'missing')
    append_run_event(path, {'event': 'later'})
    assert [row['event'] for row in adapter.get_run_history('alpha')] == expected + ['later']
    assert not pending.stat().st_size


@pytest.mark.parametrize('fault', ['oversized', 'directory', 'link', 'wrong_profile'])
def test_broken_deferred_history_does_not_hide_recent_local_rows(tmp_path, monkeypatch, fault):
    import os

    path = tmp_path / 'profiles/alpha/artifacts/run_history.jsonl'
    path.parent.mkdir(parents=True)
    path.write_bytes(b'{"event":"own"}\n')
    pending = path.with_suffix('.jsonl.pending')
    if fault == 'directory':
        pending.mkdir()
    elif fault == 'link':
        other = tmp_path / 'unrelated'
        other.write_bytes(b'{"event":"other"}\n')
        os.link(other, pending)
    elif fault == 'oversized':
        monkeypatch.setattr('yara_app.run_history.RUN_HISTORY_MAX_BYTES', 30)
        pending.write_bytes(b'{"event":"other"}\n' * 3)
    else:
        pending.write_bytes(b'{"event":"other","profile_name":"beta"}\n')
    result = ProjectAdapter(tmp_path).get_run_history_snapshot('alpha')
    assert result['status'] == 'partial'
    assert [row['event'] for row in result['items']] == ['own']
    assert 'other' not in str(result)


def test_deferred_terminal_record_survives_exclusive_main_file_lock(tmp_path, monkeypatch):
    folder = tmp_path / 'profiles/alpha/artifacts'
    folder.mkdir(parents=True)
    path = folder / 'run_history.jsonl'
    path.write_bytes(b'{"event":"older"}\n')
    path.with_suffix('.jsonl.pending').write_bytes(b'{"event":"run_finished","status":"skipped"}\n')
    original = Path.open

    def locked(file, *args, **kwargs):
        if file == path:
            raise PermissionError('occupied')
        return original(file, *args, **kwargs)

    monkeypatch.setattr(Path, 'open', locked)
    result = ProjectAdapter(tmp_path).get_run_history_snapshot('alpha')
    assert result['status'] == 'partial'
    assert [row['event'] for row in result['items']] == ['run_finished']


def test_history_transfer_during_read_does_not_repeat_an_address(tmp_path, monkeypatch):
    from yara_app import run_history

    path = tmp_path / 'profiles/alpha/artifacts/run_history.jsonl'
    path.parent.mkdir(parents=True)
    pending = path.with_suffix('.jsonl.pending')
    pending.write_bytes(b'{"event":"target_result","target":"Alice"}\n')
    original = run_history._read_tail

    def finish_transfer(file, size, limit):
        rows = original(file, size, limit)
        if file == pending:
            run_history.append_run_event(path, {'event': 'run_finished', 'status': 'skipped'})
        return rows

    monkeypatch.setattr(run_history, '_read_tail', finish_transfer)
    result = ProjectAdapter(tmp_path).get_run_history_snapshot('alpha')
    assert [row['event'] for row in result['items']] == ['target_result', 'run_finished']


def test_history_limits_merged_tail_at_a_whole_record_and_keeps_unicode_separators(tmp_path):
    from yara_app.run_history import read_history_tail

    path = tmp_path / 'profiles/alpha/artifacts/run_history.jsonl'
    path.parent.mkdir(parents=True)
    second = json.dumps({'event': 'target_result', 'target': 'Алиса\u2028Тест'}, ensure_ascii=False).encode() + b'\n'
    third = b'{"event":"run_finished"}\n'
    path.write_bytes(b'{"event":"first"}\n' + second)
    path.with_suffix('.jsonl.pending').write_bytes(third)
    assert read_history_tail(path, limit=len(second + third)) == (second + third, True, False)
    assert read_history_tail(path, limit=len(second + third) - 1) == (third, True, False)
    rows = ProjectAdapter(tmp_path).get_run_history('alpha', limit=2)
    assert rows[0]['target'] == 'Алиса\u2028Тест'
