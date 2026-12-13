from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from yara_app.project_adapter import ProjectAdapter
from yara_app.tiktok_checker import trim_run_history


def write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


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
