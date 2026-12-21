"""Scheduler and queue recovery with disposable profiles and simulated processes."""
import json
import sys

import pytest

from scripts import start_worker_once as scheduler
from yara_app.auth_flow import record_session_validation
from yara_app.project_adapter import ProjectAdapter, WorkerStatus
from yara_app.telegram_setup import TelegramSetup
from yara_app.worker_queue import WorkerQueue, cancellation_token


@pytest.fixture
def offline(tmp_path, monkeypatch):
    starts = []

    def start(adapter, key, *, queue_run_id=None, **_):
        starts.append(key)
        if queue_run_id:
            result = tmp_path / 'profiles' / key / 'artifacts/run_state.json'
            result.parent.mkdir(parents=True, exist_ok=True)
            result.write_text(json.dumps({'run_id': queue_run_id, 'profile_name': key,
                                          'status': 'skipped', 'completed_at': 123}))
        return WorkerStatus(True, 777)

    monkeypatch.setenv('TG_DISABLE_NOTIFICATIONS', '1')
    monkeypatch.delenv('WORKER_FORCE_SEND_ON_BOOT', raising=False)
    monkeypatch.setattr(scheduler, 'PROJECT_ROOT', tmp_path)
    monkeypatch.setattr(sys, 'argv', ['start_worker_once.py'])
    monkeypatch.setattr(scheduler, 'notify_worker_result', lambda *a, **kw: None)
    monkeypatch.setattr(WorkerQueue, '_report_failed', lambda *a, **kw: None)
    monkeypatch.setattr(WorkerQueue, 'kick', lambda self: True)
    monkeypatch.setattr(WorkerQueue, 'wait_for_process', staticmethod(lambda pid: 0))
    monkeypatch.setattr(ProjectAdapter, '_start_worker_profile', start)
    monkeypatch.setattr(ProjectAdapter, 'get_worker_status', lambda self: WorkerStatus(False, None))
    monkeypatch.setattr(ProjectAdapter, 'get_telegram_bot_status', lambda self: WorkerStatus(False, None))
    monkeypatch.setattr(ProjectAdapter, '_run_powershell_command', lambda *a: pytest.fail('unexpected system task'))
    monkeypatch.setattr('yara_app.project_adapter.chrome_profile_running', lambda *_: False)
    monkeypatch.setattr('yara_app.native_login.chrome_profile_running', lambda *_: False)
    monkeypatch.setattr(ProjectAdapter, 'profile_login_confirmed',
                        lambda self, key: self._session_validation_summary(tmp_path / 'profiles' / key).get('valid') is True)
    adapter = ProjectAdapter(tmp_path)
    adapter.ensure_runtime_files()
    adapter.profiles_path.write_text(json.dumps({
        'alpha': {'telegram_owner_id': 200, 'targets': [{'name': 'Alice', 'url': '@alice'}]},
        'other': [{'name': 'Bob', 'url': '@bob'}],
    }))
    adapter.telegram_config_path.write_text(json.dumps({
        'allowed_chat_ids': [100, 200, 300], 'admin_chat_ids': [100],
        'profile_owners': {'alpha': [200], 'other': [300]},
    }))
    adapter.update_control_state({'active_profile': 'alpha', 'dry_run': True})
    return adapter, starts


@pytest.mark.parametrize(('include_global', 'change'), [
    (False, 'reinvite'), (True, 'reinvite'), (True, 'revoke'), (True, 'damaged'),
    (True, 'role_returned'), (False, 'other_user'), (True, 'other_user'),
])
def test_restored_login_resumes_only_the_original_grant(offline, tmp_path, include_global, change):
    app, starts = offline
    setup = TelegramSetup(app)
    if change in ('role_returned', 'other_user'):
        # Also cover a recent grant with an explicit revision, alongside legacy jobs.
        setup.change_access(100, 200, 'admin')
        setup.change_access(100, 200, 'user')
    root = tmp_path / 'profiles/alpha'
    preferences = root / 'browser/user_data/Default/Preferences'
    preferences.parent.mkdir(parents=True)
    preferences.write_text('snapshot')
    backup = app.create_auth_backup('alpha')
    preferences.write_text('newer')
    record_session_validation(root / 'state', valid=False, source='test')
    assert app.start_profile_worker('alpha', requester_id=200).queued
    app.worker_queue().run()
    held, = app.worker_queue().read()['awaiting_login']
    assert not starts

    if change in ('reinvite', 'revoke'):
        setup.change_access(100, 200, 'revoke')
        if change == 'reinvite':
            setup.change_access(100, 200, 'user')
    elif change == 'role_returned':
        setup.change_access(100, 200, 'admin')
        setup.change_access(100, 200, 'user')
    elif change == 'damaged':
        app.telegram_config_path.write_text('{')
    else:
        setup.change_access(100, 300, 'admin')
    app.restore_auth_backup('alpha', backup['name'], include_global=include_global)
    assert preferences.read_text() == 'snapshot'
    record_session_validation(root / 'state', valid=True, source='test')

    # A new adapter and the scheduled entry point read only persisted state.
    restarted = ProjectAdapter(tmp_path)
    queue = restarted.worker_queue()
    result = scheduler.main()
    queue.run()
    if change == 'other_user':
        assert result == 0 and starts == ['alpha'] and not queue.read()['awaiting_login']
        assert queue.read()['history'][-1]['id'] == held['id']
        return

    assert not starts and result == 3
    row, = queue.snapshot()['awaiting_login']
    assert row['access_changed'] and not row['can_resume']
    queue.authorize('alpha', 200)  # Restored permissions apply to new requests only.
    with pytest.raises(PermissionError):
        restarted.start_profile_worker('alpha', requester_id=200)
    token = cancellation_token([row])
    assert queue.cancel('alpha', expected_token=token) == 1
    assert queue.read()['history'][-1]['status'] == 'cancelled'
    assert scheduler.main() == 0
    assert starts == ['alpha']
