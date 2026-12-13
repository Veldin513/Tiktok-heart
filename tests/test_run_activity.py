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
