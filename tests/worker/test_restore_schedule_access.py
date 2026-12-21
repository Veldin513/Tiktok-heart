"""Scheduler and queue recovery with disposable profiles and simulated processes."""

import pytest

from scripts import start_worker_once as scheduler
from yara_app.auth_flow import record_session_validation
from yara_app.project_adapter import ProjectAdapter
from yara_app.telegram_setup import TelegramSetup
from yara_app.worker_queue import cancellation_token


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
