"""Open synthetic 2.3.0 data in place, without the release archive or its executables."""

import hashlib
import json
import time

import pytest

from yara_app.notifications import report_text
from yara_app.project_adapter import ProjectAdapter, WorkerStatus
from yara_app.run_activity import profile_activity
from yara_app.ttbot.models import StateStore


def _write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False, indent=2)
    path.write_text(value, encoding='utf-8')


def _install_230(root, sent_at):
    # Keep paths, keys and revisions independent of the current writers.
    control = root / 'control'
    targets = [{'name': 'Alice', 'url': '@alice'}, {'name': 'Bob', 'url': '@bob'}]
    messages = ['Привет!', 'Хорошего дня']
    _write(control / 'profiles.json', {
        'other': targets,
        'main': {'name': 'Личный', 'enabled': True, 'targets': targets,
                 'message_settings': {'source': 'personal', 'messages': messages}},
    })
    _write(root / 'message_pool.txt', 'Общий текст\n')
    _write(control / 'control_state.json', {
        'active_profile': 'main', 'cooldown_hours': 6, 'dry_run': True, 'paused': True,
        'stop_requested': False, 'last_run_pid': None, 'last_run_started_at': None,
        'telegram_bot_pid': None, 'telegram_bot_started_at': None,
    })
    _write(control / 'telegram_bot_v2.json', {
        'allowed_chat_ids': [100, 200], 'admin_chat_ids': [100], 'profile_owners': {'main': [200]},
    })
    # 2.3.0 WorkerQueue.enqueue_locked and profile_settings.messages_revision.
    job = {
        'id': 'a' * 24, 'profile': 'main', 'requester': 200, 'created_at': sent_at + 60,
        'ignore_cooldown': False, 'dry_run': True, 'boot_force': False,
        'fingerprint': hashlib.sha256(json.dumps(targets, sort_keys=True, ensure_ascii=False).encode()).hexdigest(),
        'message_revision': hashlib.sha256(json.dumps(['personal', messages], ensure_ascii=False).encode()).hexdigest(),
    }
    _write(control / 'worker_queue.json', {'waiting': [job], 'current': None, 'awaiting_login': [], 'history': []})

    profile = root / 'profiles' / 'main'
    state = profile / 'state'
    _write(state / 'last_send_alice_35318264c9.txt', str(sent_at))
    _write(state / 'stats_alice_35318264c9.txt', '17|2026-01-01')
    guard = {'profile_name': 'main', 'pid': 123, 'ttl_seconds': 300, 'started_at': sent_at - 10}
    _write(state / 'target_send_guards' / 'alice_35318264c9.json',
           {**guard, 'target': 'Alice', 'status': 'sent', 'sent_at': sent_at})
    _write(state / 'target_send_guards' / 'bob_da6645f6e2.json',
           {**guard, 'target': 'Bob', 'status': 'unconfirmed'})

    # A real-mode partial run preceded the switch to a paused check run.
    run = {'profile_name': 'main', 'run_id': 'b' * 32}
    results = [
        {'target': 'Bob', 'success': False, 'skipped': True, 'reason': 'delivery_unconfirmed'},
        {'target': 'Alice', 'success': True, 'confirmation': 'server_ack', 'streak_count': 17},
    ]
    summary = {**run, 'dry_run': False, 'total_targets': 2, 'success_count': 1,
               'failed_count': 0, 'skipped_count': 1, 'duration_seconds': 3.0}
    events = [
        {'event': 'run_started', 'total_targets': 2, 'dry_run': False},
        *({'event': 'target_result', **item} for item in results),
        {'event': 'run_finished', **summary, 'status': 'partial', 'reason': 'delivery_unconfirmed',
         'confirmed_count': 1, 'unconfirmed_count': 1},
    ]
    artifacts = profile / 'artifacts'
    _write(artifacts / 'run_history.jsonl', ''.join(
        json.dumps({**run, 'timestamp': stamp, 'time': time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(stamp)),
                    **event}) + '\n' for stamp, event in enumerate(events, sent_at - 2)
    ))
    _write(artifacts / 'run_summary.json', {**summary, 'results': results})
    _write(artifacts / 'run_state.json', {
        **run, 'status': 'partial', 'completed_at': sent_at + 1, 'timestamp': sent_at + 1,
        'total_targets': 2, 'current_target': None, 'summary': {**summary, 'results': results},
    })
    return job


def test_upgrade_from_230_keeps_paused_queue_history_and_recipient_limits(tmp_path, monkeypatch):
    sent_at = 1_767_268_800
    job = _install_230(tmp_path, sent_at)
    original = {p: p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
    monkeypatch.setattr(time, 'time', lambda: sent_at + 3600)
    monkeypatch.setenv('TIKTOK_TARGET_GUARD_SECONDS', '300')
    app = ProjectAdapter(tmp_path)
    monkeypatch.setattr(app, 'get_worker_status', lambda: WorkerStatus(False, None))
    monkeypatch.setattr(app, '_start_worker_profile', lambda *a, **kw: pytest.fail('paused job started'))
    app.ensure_runtime_files()
    state = app.get_control_state()
    assert state['active_profile'] == 'main' and state['dry_run'] and state['paused']
    assert state['cooldown_hours'] == 6
    assert app.get_profile_messages('main')['text'] == 'Привет!\nХорошего дня'
    assert app.get_profile_messages('other')['text'] == 'Общий текст'
    queue = app.worker_queue()
    monkeypatch.setattr(queue, '_report_failed', lambda *a: pytest.fail('unexpected notification'))
    assert queue._validate(queue.read()['waiting'][0]).label == 'Личный'
    with pytest.raises(PermissionError):
        queue.authorize('other', 200)
    queue.run()
    assert queue.snapshot()['paused'] and queue.read()['waiting'] == [job]

    finished = app.get_run_history('main')[-1]
    assert finished['status'] == 'partial' and finished['unconfirmed_count'] == 1
    (run,) = profile_activity(app, 'main')['runs']
    assert run['run_id'] == 'b' * 32 and not run['check']
    # One missing receipt keeps the overall outcome uncertain, even after a partial success.
    assert run['outcome']['code'] == 'unknown' and run['outcome']['confirmed_count'] == 1
    latest = app.get_current_run_snapshot()
    assert latest['run_id'] == run['run_id'] and latest['outcome'] == run['outcome']
    assert run['outcome']['label'] == 'Не все отправки подтверждены'
    report = report_text(latest['summary'], status=finished['status'], reason=finished['reason'])
    assert run['outcome']['label'] in report.splitlines()[0] and 'Подтверждено TikTok: 1 из 2' in report
    assert {row['name'] for row in run['targets']} == {'Alice', 'Bob'}
    assert not profile_activity(app, 'other')['runs']
    snapshot = app.queue_snapshot()
    assert snapshot['ready_count'] == 0 and snapshot['cooldown_count'] == snapshot['unconfirmed_count'] == 1
    assert snapshot['next_target'] == 'Alice' and snapshot['next_send_at'] == sent_at + 6 * 3600
    store = StateStore(tmp_path / 'profiles/main/state', state['cooldown_hours'])
    assert store.get_streak_count('Alice') == 17
    assert store.get_cooldown_status('Alice').seconds_left == 5 * 3600
    assert app.queue_snapshot('other')['ready_count'] == 2
    monkeypatch.setattr(time, 'time', lambda: sent_at + 6 * 3600)
    assert store.get_cooldown_status('Alice').allowed and app.get_target_state('Alice')['ready']
    blocked = app.get_target_state('Bob')
    assert blocked['delivery_unconfirmed'] and not blocked['ready']
    for path, data in original.items():
        assert path.read_bytes() == data, path.relative_to(tmp_path)
