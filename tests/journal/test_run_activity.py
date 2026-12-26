"""Use only synthetic histories and temporary profile state."""
from __future__ import annotations

import json
import time

import pytest

from yara_app.project_adapter import ProjectAdapter
from yara_app.run_activity import profile_activity

A, B = 'a' * 32, 'b' * 32


@pytest.fixture
def adapter(tmp_path):
    app = ProjectAdapter(tmp_path)
    app.ensure_runtime_files()
    app.profiles_path.write_text(json.dumps({
        'alpha': [{'name': 'Alice'}, {'name': 'Bob'}, {'name': 'Charlie'}],
        'beta': [{'name': 'Alice'}],
    }), encoding='utf-8')
    return app


def _write(app, *events, key='alpha'):
    path = app._bot_profile_root(key) / 'artifacts' / 'run_history.jsonl'
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('w', encoding='utf-8') as stream:
        for n, event in enumerate(events, 1):
            row = {'profile_name': key, 'timestamp': n, 'run_id': A, **event}
            stream.write(json.dumps(row) + '\n')
    return path


def test_events_are_grouped_by_attempt_even_when_notification_arrives_late(adapter):
    _write(adapter,
           {'event': 'run_started', 'total_targets': 2},
           {'event': 'target_result', 'target': 'Alice', 'success': True, 'confirmation': 'server_ack',
            'server_message_id': 'private-id', 'message': 'private-message'},
           {'event': 'target_result', 'target': 'Bob', 'success': False, 'reason': 'cooldown', 'skipped': True},
           {'event': 'run_finished', 'status': 'partial', 'success_count': 1, 'confirmed_count': 1,
            'skipped_count': 1, 'total_targets': 2, 'duration_seconds': 4.25},
           {'event': 'run_started', 'run_id': B, 'total_targets': 1},
           {'event': 'run_skipped', 'run_id': B, 'reason': 'cooldown'},
           {'event': 'run_finished', 'run_id': B, 'status': 'skipped', 'reason': 'cooldown'},
           {'event': 'notification_result', 'notification': {'sent_count': 1, 'failed_count': 2,
                                                            'error': 'private-detail'}})
    result = profile_activity(adapter, 'alpha')
    newest, earlier = result['runs']
    assert newest['run_id'] == B and newest['at'] == 7
    assert newest['outcome']['code'] == 'skipped' and 'пауза' in newest['reason']
    assert newest['reports']['sent_count'] is None
    assert earlier['reports'] == {'sent_count': 1, 'failed_count': 2}
    assert earlier['total'] == 2 and earlier['duration'] == 4.25
    assert earlier['outcome']['code'] == 'partial'
    assert earlier['outcome']['confirmed_count'] == 1
    assert [row['name'] for row in earlier['targets']] == ['Alice', 'Bob']
    assert 'private-' not in json.dumps(result)


@pytest.mark.parametrize(('event', 'reason', 'status', 'label'), [
    ('run_failed', 'offline', 'failed', 'соединения'),
    ('run_failed', 'session_import_required', 'failed', 'Войдите'),
    ('run_skipped', 'no_targets', 'skipped', 'нет адресатов'),
    ('run_skipped', 'cooldown', 'skipped', 'пауза'),
    ('run_stopped', 'stop_requested', 'stopped', 'пользователем'),
])
def test_summary_without_reason_keeps_the_matching_terminal_marker(adapter, event, reason, status, label):
    _write(adapter, {'event': 'run_started', 'total_targets': 0 if reason == 'no_targets' else 2},
           {'event': event, 'reason': reason, 'error': 'private'},
           {'event': 'run_finished', 'reason': None, 'duration_seconds': 0.6})
    result, = profile_activity(adapter, 'alpha')['runs']
    assert result['outcome']['code'] == status
    assert label in result['reason'] and 'private' not in str(result)
    assert result['at'] == 3 and result['duration'] == 0.6
    assert result['targets'] == []


def test_final_reason_wins_and_unrelated_older_markers_do_not_override_it(adapter):
    _write(adapter, {'event': 'run_skipped', 'reason': 'cooldown'},
           {'event': 'run_failed', 'reason': 'offline'},
           {'event': 'run_finished', 'reason': 'auth_failed', 'status': 'failed'},
           {'event': 'run_finished', 'run_id': B, 'status': 'failed'})
    other, failed = profile_activity(adapter, 'alpha')['runs']
    assert 'вход' in failed['reason'] and 'пауза' not in failed['reason']
    assert not other['reason']


def test_summary_explicit_status_only_inherits_compatible_marker(adapter):
    _write(adapter, {'event': 'run_failed', 'reason': 'unhandled_exception', 'error': 'private'},
           {'event': 'run_finished', 'status': 'failed', 'reason': ''},
           {'event': 'run_skipped', 'reason': 'cooldown', 'run_id': B},
           {'event': 'run_finished', 'run_id': B, 'status': 'failed'})
    incompatible, failed = profile_activity(adapter, 'alpha')['runs']
    assert failed['outcome']['code'] == 'failed' and 'ошибка' in failed['reason']
    assert 'private' not in str(failed)
    assert incompatible['outcome']['code'] == 'failed' and not incompatible['reason']


def test_legacy_skip_summary_without_target_events_does_not_invent_recipients(adapter):
    _write(adapter, {'event': 'run_finished', 'skipped_count': 2, 'success_count': 0, 'failed_count': 0},
           {'event': 'run_finished', 'run_id': B, 'skipped_count': 1, 'failed_count': 1})
    failed, skipped = profile_activity(adapter, 'alpha')['runs']
    assert failed['outcome']['code'] == 'failed'
    assert skipped['outcome']['code'] == 'skipped'
    assert not skipped['targets'] and not skipped['reason']


def test_dry_run_enabled_after_start_is_distinguished_from_a_real_mixed_run(adapter):
    _write(adapter, {'event': 'run_started', 'dry_run': False},
           {'event': 'target_result', 'target': 'Alice', 'reason': 'dry_run',
            'dry_run': True, 'success': False, 'skipped': True},
           {'event': 'run_finished', 'status': 'skipped', 'dry_run': False, 'skipped_count': 1},
           {'event': 'target_result', 'target': 'Bob', 'run_id': B, 'reason': 'dry_run',
            'dry_run': True, 'success': False, 'skipped': True},
           {'event': 'run_finished', 'run_id': B, 'status': 'partial', 'confirmed_count': 1,
            'dry_run': False, 'skipped_count': 1})
    mixed, check = profile_activity(adapter, 'alpha')['runs']
    assert check['check'] and 'Проверка' in check['outcome']['label']
    assert not mixed['check'] and mixed['outcome']['code'] == 'partial'


def test_history_is_profile_local_and_malformed_records_are_reported(adapter):
    _write(adapter, {'event': 'run_finished', 'reason': 'offline', 'status': 'failed'})
    path = _write(adapter, {'event': 'run_finished', 'status': 'skipped', 'dry_run': True},
                  {'profile_name': 'alpha', 'event': 'target_result', 'target': 'private'},
                  {'event': 'run_started', 'run_id': B}, key='beta')
    with path.open('ab') as stream:
        stream.write(b'broken\n')
    beta = profile_activity(adapter, 'beta')
    assert beta['profile_key'] == 'beta' and beta['notice']
    assert len(beta['runs']) == 1 and beta['runs'][0]['check']
    assert not beta['runs'][0]['targets']
    assert profile_activity(adapter, 'alpha')['runs'][0]['outcome']['code'] == 'failed'
    for key in ('', 'deleted', '../alpha'):
        with pytest.raises(ValueError):
            profile_activity(adapter, key)


def test_unconfirmed_claims_never_count_as_delivered_and_legacy_rows_do_not_mix(adapter):
    _write(adapter, {'event': 'target_result', 'run_id': None, 'target': 'unrelated'},
           {'event': 'run_finished', 'run_id': None, 'status': 'success', 'success_count': 1},
           {'event': 'run_finished', 'run_id': None, 'status': 'stopped'},
           {'event': 'target_result', 'success': True, 'target': 'Alice'},
           {'event': 'run_finished', 'status': 'success', 'success_count': 1})
    newest, stopped, old = profile_activity(adapter, 'alpha')['runs']
    assert not stopped['targets'] and not old['targets']
    assert stopped['outcome']['code'] == 'stopped'
    for run in (newest, old):
        assert run['outcome']['code'] == 'unknown'
        assert run['outcome']['confirmed_count'] == 0
        assert 'чат' in run['reason']


def test_terminal_event_before_interrupted_summary_keeps_receipts_and_check_mode(adapter):
    _write(adapter, {'event': 'run_started', 'total_targets': 2},
           {'event': 'target_result', 'success': True, 'confirmation': 'server_ack', 'target': 'Alice'},
           {'event': 'run_failed', 'reason': 'unhandled_exception'},
           {'event': 'run_started', 'run_id': B, 'dry_run': True},
           {'event': 'run_failed', 'run_id': B, 'reason': 'offline'})
    check, interrupted = profile_activity(adapter, 'alpha')['runs']
    assert check['check'] and 'Проверка' in check['outcome']['label']
    assert interrupted['outcome']['code'] == 'partial'
    assert interrupted['outcome']['confirmed_count'] == 1 and interrupted['total'] == 2


def test_offline_failure_keeps_both_the_cause_and_warning_for_unconfirmed_targets(adapter):
    _write(adapter, {'event': 'target_result', 'target': 'Alice', 'success': False, 'skipped': True,
                     'reason': 'delivery_unconfirmed'},
           {'event': 'run_failed', 'reason': 'offline'},
           {'event': 'run_finished', 'status': 'failed', 'reason': 'offline', 'total_targets': 2,
            'confirmed_count': 0, 'unconfirmed_count': 1})
    row, = profile_activity(adapter, 'alpha')['runs']
    assert row['outcome']['code'] == 'unknown'
    assert 'соединения' in row['reason'] and 'проверьте чат' in row['reason']


def test_limited_history_does_not_replace_aggregate_with_remaining_entries(adapter):
    _write(adapter, {'event': 'target_result', 'target': 'older', 'success': True, 'confirmation': 'server_ack'},
           *([{'event': 'phase_timing'}] * 298),
           {'event': 'target_result', 'target': 'Alice', 'success': True, 'confirmation': 'server_ack'},
           {'event': 'run_finished', 'status': 'success', 'success_count': 2,
            'confirmed_count': 2, 'total_targets': 2})
    result = profile_activity(adapter, 'alpha')
    assert result['limited'] and len(result['runs'][0]['targets']) == 1
    assert result['runs'][0]['outcome']['confirmed_count'] == 2


def test_missing_unreadable_and_corrupt_history(adapter):
    assert profile_activity(adapter, 'alpha') == {'profile_key': 'alpha', 'runs': [], 'limited': False, 'notice': ''}
    path = _write(adapter, {'event': 'target_result', 'target': {'raw': 'secret'}},
                  {'event': 'run_failed', 'timestamp': 'invalid', 'duration_seconds': -5})
    run = profile_activity(adapter, 'alpha')['runs'][0]
    assert run['at'] is None and run['duration'] is None
    assert 'secret' not in str(run)
    path.unlink()
    path.mkdir()
    result = profile_activity(adapter, 'alpha')
    assert result['notice'] and not result['runs']


def test_overview_exposes_only_selected_profile_times_and_history_version(adapter):
    paths = adapter._iter_target_state_paths('Alice', 'alpha')
    paths['last_send'][0].parent.mkdir(exist_ok=True, parents=True)
    paths['last_send'][0].write_text(str(time.time() - 10))
    paths['stats'][0].write_text('7|2026-01-01')
    adapter._iter_target_state_paths('Bob', 'alpha')['last_send'][0].write_text('bad')
    assert 'recipients' not in adapter.queue_snapshot('alpha')
    _write(adapter, {'event': 'run_stopped'})
    first = adapter.get_profile_overview('alpha', compact=True)
    queue = first['queue']
    alice, bob, charlie = queue['recipients']
    assert alice['streak'] == 7 and alice['next_send_at'] == queue['next_send_at'] > time.time()
    assert bob['unconfirmed'] and not bob['ready'] and charlie['ready']
    assert queue['ready_count'] == queue['cooldown_count'] == queue['unconfirmed_count'] == 1
    assert not first['history'] and first['history_revision'] not in ('empty', 'unavailable')
    second = adapter.get_profile_overview('beta', compact=True)
    assert second['history_revision'] == 'empty'
    assert second['queue']['recipients'][0]['ready']
    _write(adapter, {'event': 'run_finished', 'status': 'skipped', 'reason': 'cooldown'})
    assert adapter.get_profile_overview('alpha', compact=True)['history_revision'] != first['history_revision']


@pytest.mark.parametrize(('dry', 'finished', 'code'), [
    (False, False, 'unknown'), (True, False, 'failed'), (False, True, 'accepted'),
])
def test_stale_manual_run_agrees_on_home_in_archive_and_diagnostics(adapter, dry, finished, code):
    from yara_app.diagnostic_service import DiagnosticService

    events = [{'event': 'run_started', 'total_targets': 2, 'dry_run': dry}]
    if not dry:
        events.append({'event': 'target_result', 'target': 'Alice', 'success': True, 'confirmation': 'server_ack'})
    if finished:
        events.append({'event': 'run_finished', 'status': 'success', 'confirmed_count': 2,
                       'success_count': 2, 'total_targets': 2})
    path = _write(adapter, *events)
    state_path = path.with_name('run_state.json')
    state = json.dumps({'run_id': A, 'profile_name': 'alpha', 'status': 'running',
                        'total_targets': 2, 'dry_run': dry, 'timestamp': 2})
    state_path.write_text(state, encoding='utf8')
    for compact in (True, False):
        overview = adapter.get_profile_overview('alpha', compact=compact)
        assert not overview['worker_running']
        run = overview['run']
        assert not run['is_active'] and run['outcome']['code'] == code
    row, = profile_activity(adapter, 'alpha')['runs']
    assert row['outcome'] == run['outcome']
    assert row['outcome']['confirmed_count'] == (2 if finished else int(not dry))
    report = DiagnosticService(adapter).collect('alpha')
    delivery = next(check for check in report['checks'] if check['key'] == 'delivery')
    assert delivery['outcome'] == code
    if not finished:
        assert ('чат' in delivery['details']) != dry
        assert ('чат' in row['reason']) != dry
    assert state_path.read_text('utf8') == state
    assert len(path.read_text('utf8').splitlines()) == len(events)


def test_live_attempt_has_no_premature_interruption_and_never_uses_another_run(adapter, monkeypatch):
    from yara_app.project_adapter import WorkerStatus

    path = _write(adapter, {'event': 'run_started'}, {'event': 'run_finished', 'status': 'success',
                  'confirmed_count': 2, 'run_id': B})
    path.with_name('run_state.json').write_text(json.dumps({'run_id': A, 'status': 'running'}), encoding='utf8')
    monkeypatch.setattr(adapter, 'get_profile_worker_status', lambda key, **kw: WorkerStatus(running=True, pid=9999))
    assert adapter.get_profile_overview('alpha', compact=True)['run']['outcome']['code'] == 'running'
    assert [r['run_id'] for r in profile_activity(adapter, 'alpha')['runs']] == [B]
    monkeypatch.setattr(adapter, 'get_profile_worker_status', lambda key, **kw: WorkerStatus(running=False, pid=None))
    run = adapter.get_profile_overview('alpha', compact=True)['run']
    assert run['outcome']['code'] == 'unknown' and not run['outcome']['confirmed_count']


def test_missing_worker_reads_history_once_and_picks_up_late_result(adapter, monkeypatch):
    from unittest.mock import Mock

    path = _write(adapter, {'event': 'run_started', 'total_targets': 1})
    path.with_name('run_state.json').write_text(json.dumps({'run_id': A, 'status': 'starting'}), encoding='utf8')
    read = Mock(wraps=adapter.get_run_history_snapshot)
    monkeypatch.setattr(adapter, 'get_run_history_snapshot', read)
    for _ in range(3):
        data = adapter.get_profile_overview('alpha', compact=True)
        assert data['run']['outcome']['code'] == 'unknown'
    assert read.call_count == 1
    _write(adapter, {'event': 'run_finished', 'status': 'skipped', 'reason': 'cooldown', 'timestamp': 5})
    data = adapter.get_profile_overview('alpha', compact=True)
    assert data['run']['outcome']['code'] == 'skipped'
    assert data['run']['completed_at'] == 5 and read.call_count == 2


def test_previous_incomplete_attempt_survives_next_launch_and_uses_its_own_mode(adapter):
    path = _write(adapter, {'event': 'run_started', 'total_targets': 2, 'dry_run': True},
                  {'event': 'run_started', 'run_id': B, 'total_targets': 1})
    path.with_name('run_summary.json').write_text(json.dumps({
        'run_id': B, 'status': 'success', 'success_count': 1, 'completed_at': 3,
        'total_targets': 1, 'results': [{'success': True, 'confirmation': 'server_ack'}],
    }), encoding='utf8')
    newer, older = profile_activity(adapter, 'alpha')['runs']
    assert newer['run_id'] == B and newer['outcome']['code'] == 'accepted'
    assert older['run_id'] == A and older['check'] and older['outcome']['code'] == 'failed'
    assert 'чат' not in older['reason']
    with path.open('a', encoding='utf8') as stream:
        stream.write(json.dumps({'event': 'run_finished', 'run_id': B, 'status': 'success',
                                 'timestamp': 3, 'confirmed_count': 1}) + '\n')
    assert len(profile_activity(adapter, 'alpha')['runs']) == 2


@pytest.mark.parametrize('history', ['absent', 'busy', 'damaged', 'marker', 'started', 'finished'])
def test_saved_result_survives_incomplete_history_without_double_count(adapter, history):
    from yara_app.journal_feed import journal_feed
    from yara_app.run_activity import attempt_rows

    events = [{'event': 'run_started', 'total_targets': 2}]
    if history == 'marker':
        events.append({'event': 'run_failed', 'reason': 'offline'})
    if history == 'finished':
        events.append({'event': 'run_finished', 'status': 'partial', 'reason': 'offline',
                       'confirmed_count': 1, 'success_count': 1, 'total_targets': 2, 'timestamp': 23})
    path = _write(adapter, *events)
    if history in ('absent', 'busy'):
        path.unlink()
        if history == 'busy':
            path.mkdir()
    elif history == 'damaged':
        path.write_text('{broken', encoding='utf8')
    summary = {'profile_name': 'alpha', 'run_id': A, 'status': 'partial', 'completed_at': 23,
               'reason': 'offline', 'total_targets': 2, 'success_count': 1, 'failed_count': 1,
               'results': [{'target': 'Alice', 'success': True, 'confirmation': 'server_ack', 'message': 'private-text'},
                           {'target': '__run__', 'success': False, 'reason': 'offline', 'error': 'private-error'}]}
    path.with_name('run_summary.json').write_text(json.dumps(summary))
    path.with_name(f'notification_{A}.json').write_text(json.dumps({
        'run_id': A, 'notification': {'sent_count': 1, 'failed_count': 0, 'token': 'private-token'}}))
    overview = adapter.get_profile_overview('alpha', compact=True)
    view = overview['run']['outcome']
    assert view['code'] == 'partial'
    activity = profile_activity(adapter, 'alpha')
    row, = activity['runs']
    assert row['outcome'] == view and row['at'] == 23
    assert row['reports'] == {'sent_count': 1, 'failed_count': 0}
    assert [t['name'] for t in row['targets']] == ['Alice']
    assert 'private-' not in str(activity)
    assert bool(activity['notice']) == (history in {'busy', 'damaged'})
    assert overview['history_revision'] != 'empty'
    assert attempt_rows(adapter.get_run_history('alpha'), current=overview['run']) == [row]
    assert [item['run'] for item in journal_feed(adapter, 'alpha')['entries'] if item['source'] == 'runs'] == [row]
    assert not profile_activity(adapter, 'beta')['runs']
    if history == 'busy':
        assert path.is_dir()
        path.rmdir()
    if history == 'absent':
        assert not path.exists()
    _write(adapter, {'event': 'run_started'}, {'event': 'target_result', **summary['results'][0]},
           {'event': 'run_finished', 'timestamp': 23, 'status': 'partial', 'reason': 'offline',
            'success_count': 1, 'confirmed_count': 1, 'total_targets': 2},
           {'event': 'notification_result', 'notification': {'sent_count': 1, 'failed_count': 0}})
    assert profile_activity(adapter, 'alpha')['runs'] == [row]


def test_fallback_does_not_invent_or_import_an_attempt(adapter):
    path = _write(adapter, {'event': 'run_finished', 'run_id': B, 'status': 'skipped', 'reason': 'cooldown'})
    for extra in ({'profile_name': 'beta'}, {'run_id': None}, {'status': 'running'}, {'completed_at': 0}):
        summary = {'run_id': A, 'status': 'success', 'completed_at': 99, 'profile_name': 'alpha',
                   'results': [{'target': 'private-target', 'success': True, 'confirmation': 'server_ack'}], **extra}
        path.with_name('run_summary.json').write_text(json.dumps(summary))
        rows = profile_activity(adapter, 'alpha')['runs']
        assert [row['run_id'] for row in rows] == [B] and 'private-' not in str(rows)


@pytest.mark.parametrize('saved_marker', [False, True])
def test_interrupted_state_only_does_not_replace_a_saved_receipt(adapter, saved_marker):
    from yara_app.diagnostic_service import DiagnosticService

    marker = [{'event': 'run_failed', 'reason': 'queue_interrupted'}] if saved_marker else []
    path = _write(adapter, {'event': 'run_started', 'total_targets': 2},
                  {'event': 'target_result', 'target': 'Alice', 'success': True, 'confirmation': 'server_ack'},
                  *marker)
    path.with_name('run_state.json').write_text(json.dumps({
        'run_id': A, 'status': 'failed', 'reason': 'queue_interrupted', 'completed_at': 3}))
    row, = profile_activity(adapter, 'alpha')['runs']
    assert row['outcome']['code'] == 'unknown'
    assert row['outcome']['confirmed_count'] == 1 and row['total'] == 2
    assert row['outcome'] == adapter.get_profile_overview('alpha', compact=True)['run']['outcome']
    report = DiagnosticService(adapter).collect('alpha')
    delivery = next(check for check in report['checks'] if check['key'] == 'delivery')
    assert '1 из 2' in delivery['details'] and 'чат' in delivery['details']


def test_recovery_does_not_follow_links_to_other_profiles(adapter, monkeypatch):
    from pathlib import Path

    folder = adapter._bot_profile_root('alpha') / 'artifacts'
    folder.mkdir(parents=True, exist_ok=True)
    source = folder / 'run_summary.json'
    other = adapter._bot_profile_root('beta') / 'artifacts'
    other.mkdir(parents=True, exist_ok=True)
    data = other / source.name
    data.write_text(json.dumps({'run_id': A, 'completed_at': 23, 'status': 'success',
                                'results': [{'target': 'private', 'success': True, 'confirmation': 'server_ack'}]}))
    # A hard link is also available on Windows without enabling Developer Mode.
    source.hardlink_to(data)
    assert not profile_activity(adapter, 'alpha')['runs']
    resolve = Path.resolve
    profile = folder.parent
    monkeypatch.setattr(Path, 'resolve', lambda self, *a, **kw: other.parent if self == profile else resolve(self, *a, **kw))
    with pytest.raises(ValueError):
        adapter._bot_profile_root('alpha')


@pytest.mark.parametrize('damage', ['busy', 'damaged', 'other_profile'])
def test_bad_state_cannot_make_previous_success_look_current(adapter, damage):
    from yara_app.diagnostic_service import DiagnosticService

    path = _write(adapter, {'event': 'run_finished', 'status': 'success', 'confirmed_count': 1})
    path.with_name('run_summary.json').write_text(json.dumps({
        'run_id': A, 'status': 'success', 'completed_at': 10, 'profile_name': 'alpha',
        'results': [{'target': 'Alice', 'success': True, 'confirmation': 'server_ack'}]}))
    state = path.with_name('run_state.json')
    if damage == 'busy':
        state.mkdir()
    else:
        state.write_text('{' if damage == 'damaged' else json.dumps({'profile_name': 'beta', 'run_id': B}))
    current = adapter.get_profile_overview('alpha', compact=True)['run']
    assert current['outcome']['code'] == 'unknown'
    assert current['reason'] == 'run_unreadable' and not current['delivery_verified']
    assert not current['run_id'] and not current['summary']
    activity = profile_activity(adapter, 'alpha')
    assert activity['notice'] and activity['runs'][0]['outcome']['code'] == 'accepted'
    report = DiagnosticService(adapter).collect('alpha')
    delivery = next(check for check in report['checks'] if check['key'] == 'delivery')
    assert delivery['outcome'] == 'unknown' and 'журнал' in delivery['details']


def test_overview_and_activity_notice_a_deferred_result_without_another_run(adapter):
    path = _write(adapter, {'event': 'run_started', 'total_targets': 1})
    path.with_name('run_state.json').write_text(json.dumps({'run_id': A, 'status': 'starting'}), encoding='utf8')
    before = adapter.get_profile_overview('alpha', compact=True)
    assert before['run']['outcome']['code'] == 'unknown'
    pending = path.with_suffix('.jsonl.pending')
    result = {'profile_name': 'alpha', 'run_id': A, 'event': 'run_finished', 'status': 'skipped',
              'reason': 'cooldown', 'timestamp': 5}
    pending.write_bytes(json.dumps(result).encode() + b'\n')
    after = adapter.get_profile_overview('alpha', compact=True)
    assert after['history_revision'] != before['history_revision']
    assert after['run']['outcome']['code'] == 'skipped' and after['run']['completed_at'] == 5
    row, = profile_activity(adapter, 'alpha')['runs']
    assert row['at'] == 5 and row['outcome']['code'] == 'skipped'
    assert not profile_activity(adapter, 'beta')['runs']


@pytest.mark.parametrize('newer', ['started', 'broken', 'live', 'legacy', 'other_profile'])
def test_journal_only_never_substitutes_previous_delivery_for_an_unknown_run(adapter, newer, monkeypatch):
    from yara_app.project_adapter import WorkerStatus

    path = _write(adapter, {'event': 'run_finished', 'status': 'success', 'success_count': 1,
                            'confirmed_count': 1, 'timestamp': 10})
    original = adapter.get_profile_overview('alpha', compact=True)['run']
    assert original['run_id'] == A and original['outcome']['confirmed_count'] == 1
    if newer == 'live':
        monkeypatch.setattr(adapter, 'get_profile_worker_status', lambda _, **kw: WorkerStatus(True, 222))
    elif newer == 'broken':
        path.with_name('run_state.json').write_text('{')
    else:
        latest = {'event': 'run_started', 'profile_name': 'alpha', 'timestamp': 11, 'run_id': B}
        if newer == 'legacy':
            latest.update(event='run_finished', status='skipped', run_id=None)
        if newer == 'other_profile':
            latest.update(event='run_finished', status='skipped', profile_name='beta')
        with path.open('a', encoding='utf8') as stream:
            stream.write(json.dumps(latest) + '\n')
    current = adapter.get_profile_overview('alpha', compact=True)['run']
    assert current['run_id'] != A and not current['outcome']['confirmed_count']
