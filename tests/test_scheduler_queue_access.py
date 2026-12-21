"""Scheduled restarts on synthetic profiles, without Windows tasks or external requests."""
import json
import sys
from contextlib import contextmanager

import pytest
from test_restore_schedule_access import offline  # noqa: F401

from scripts import start_worker_once as scheduler
from yara_app import worker_queue
from yara_app.auth_flow import record_session_validation
from yara_app.notifications import report_text
from yara_app.project_adapter import ProjectAdapter
from yara_app.telegram_setup import TelegramSetup
from yara_app.worker_queue import WorkerQueue


@pytest.mark.parametrize('startup', [False, True])
@pytest.mark.parametrize('held', [False, True])
@pytest.mark.parametrize('change', ['revoke', 'reinvite'])
def test_stale_request_does_not_hide_rejection_or_block_another_profile(
        offline, tmp_path, monkeypatch, startup, held, change):  # noqa: F811
    app, starts = offline
    queue = app.worker_queue()
    profiles = {p.key: p for p in app.get_profiles()}
    if held:
        record_session_validation(tmp_path / 'profiles/alpha/state', valid=False, source='test')
    queue.enqueue_locked(profiles['alpha'], requester=200)
    if held:
        queue.run()
        assert queue.read()['awaiting_login']
        record_session_validation(tmp_path / 'profiles/alpha/state', valid=True, source='test')
    queue.enqueue_locked(profiles['other'], requester=300)
    setup = TelegramSetup(app)
    setup.change_access(100, 200, 'revoke')
    if change == 'reinvite':
        setup.change_access(100, 200, 'user')

    kicks, notices = [], []

    def report(adapter, summary, **kwargs):
        assert summary['profile_name'] == 'alpha'
        text = report_text(summary, **kwargs)
        assert 'Права Telegram изменились' in text and 'Отмените' in text
        notices.append(kwargs['reason'])

    monkeypatch.setattr(WorkerQueue, 'kick', lambda self: kicks.append(True) or True)
    monkeypatch.setattr(scheduler, 'notify_worker_result', report)
    monkeypatch.setattr(WorkerQueue, '_report_failed', lambda self, job, message: notices.append('dispatcher'))
    if startup:
        monkeypatch.setattr(sys, 'argv', ['start_worker_once.py', '--boot-force'])
        monkeypatch.setattr(scheduler, 'system_uptime_seconds', lambda: 60)

    assert scheduler.main() == 3
    assert kicks == [True]
    log, = (app.common_logs_dir / 'worker_scheduler.log').read_text('utf-8-sig').splitlines()
    assert ('При входе в Windows' if startup else 'По расписанию') in log
    assert 'Права Telegram изменились' in log
    assert ('Отмените' in log) == held
    assert 'в очереди на месте' not in log and 'Диагностика' not in log

    # Only waiting jobs will be picked up and reported by the dispatcher.
    restarted = ProjectAdapter(tmp_path).worker_queue()
    restarted.run()
    assert starts == ['other']
    assert notices == (['queue_access_changed'] if held else ['dispatcher'])
    assert bool(restarted.read()['awaiting_login']) == held
    assert not restarted.read()['waiting']


def test_file_permission_error_is_not_a_telegram_rejection(offline, monkeypatch):  # noqa: F811
    app, starts = offline
    profile = next(p for p in app.get_profiles() if p.key == 'alpha')
    app.worker_queue().enqueue_locked(profile, requester=200)
    read = worker_queue.read_json

    def deny_config(path, *args, **kwargs):
        if path == app.telegram_config_path:
            raise PermissionError('private file path')
        return read(path, *args, **kwargs)

    monkeypatch.setattr(worker_queue, 'read_json', deny_config)
    assert scheduler.main() == 3 and not starts
    log, = (app.common_logs_dir / 'worker_scheduler.log').read_text('utf-8-sig').splitlines()
    assert '[ERROR]' in log and 'Telegram' not in log and 'private' not in log


@pytest.mark.parametrize('startup', [False, True])
@pytest.mark.parametrize('first', ['finished', 'evicted', 'cancelled', 'older', 'other_only'])
def test_second_profile_does_not_hide_recent_queue_launch(
        offline, tmp_path, monkeypatch, startup, first):  # noqa: F811
    app, starts = offline
    queue = app.worker_queue()
    profiles = {p.key: p for p in app.get_profiles()}
    if first != 'other_only':
        queue.enqueue_locked(profiles['alpha'])
    queue.enqueue_locked(profiles['other'])
    tick = scheduler.time.time()
    start = ProjectAdapter._start_worker_profile
    lock = scheduler.file_lock

    def launch(adapter, key, **kwargs):
        adapter.update_control_state({'last_run_profile': key, 'last_run_started_at': scheduler.time.time()})
        return start(adapter, key, **kwargs)

    @contextmanager
    def during_recovery(path):
        if path.name == 'worker_launch':
            if first == 'cancelled':
                assert queue.cancel('alpha') == 1
            queue.run()
            assert starts[-1] == 'other'
            if first in ('evicted', 'older'):
                data = queue.read()
                event = data['history'][0]
                if first == 'evicted':
                    data['history'].pop(0)
                else:
                    # The earlier job finished during this tick, but began before it.
                    event.update(started_at=tick - 60, claimed_at=tick - 61)
                queue.save(data)
                result = tmp_path / 'profiles/alpha/artifacts/run_history.jsonl'
                meta = {'profile_name': 'alpha', 'run_id': event['run_id']}
                records = [
                    {**meta, 'event': 'run_started', 'timestamp': event['started_at']},
                    {**meta, 'event': 'run_finished', 'status': 'skipped', 'timestamp': event['finished_at']},
                    {**meta, 'event': 'notification_result', 'timestamp': scheduler.time.time()},
                ]
                result.write_text(''.join(json.dumps(row) + '\n' for row in records))
        with lock(path):
            yield

    monkeypatch.setattr(ProjectAdapter, '_start_worker_profile', launch)
    monkeypatch.setattr(scheduler, 'file_lock', during_recovery)
    monkeypatch.setattr(scheduler, 'system_uptime_seconds', lambda: 60)
    events = []
    assert scheduler.start_scheduled(app, app.get_control_state(), boot_request=startup,
                                     record=lambda event, **_: events.append(event)) == 0
    if first in ('finished', 'evicted'):
        assert starts == ['alpha', 'other']
        assert events == ['skip_newer_run']
    else:
        assert starts == (['alpha'] if first == 'older' else []) + ['other', 'alpha']
        assert events == ['worker_started']
