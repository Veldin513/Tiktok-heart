import json
import sys

import pytest

from scripts import start_worker_once as scheduler
from yara_app.project_adapter import ProjectAdapter, WorkerStatus
from yara_app.worker_queue import WorkerQueue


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
