from __future__ import annotations

import json
import multiprocessing
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import psutil
import pytest

from tests import ROOT
from yara_app.fileio import file_lock
from yara_app.project_adapter import ProjectAdapter, WorkerStatus
from yara_app.worker_queue import LoginRequired, WorkerQueue, cancellation_token

ORIGINAL_REPORT = WorkerQueue._report_failed
ORIGINAL_KICK = WorkerQueue.kick


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    adapter = ProjectAdapter(tmp_path)
    adapter.ensure_runtime_files()
    adapter.profiles_path.write_text(json.dumps({key: [{'name': key + '_target', 'url': '@' + key + '_target'}]
                                                for key in ['alpha', 'beta', 'gamma']}))
    adapter.update_control_state({'active_profile': 'alpha', 'paused': False, 'stop_requested': False})
    adapter.telegram_config_path.write_text(json.dumps({'allowed_chat_ids': [100, 200], 'admin_chat_ids': [100],
                                                       'profile_owners': {'beta': [200]}}))
    state = {'running': False, 'pid': None, 'profile': None, 'starts': [], 'reports': []}
    monkeypatch.delenv('WORKER_FORCE_SEND_ON_BOOT', raising=False)
    monkeypatch.setattr(adapter, 'get_worker_status', lambda: WorkerStatus(running=state['running'], pid=state['pid']))
    monkeypatch.setattr(adapter, 'worker_status_from_state', lambda _: WorkerStatus(running=state['running'], pid=state['pid']))
    monkeypatch.setattr(adapter, '_running_worker_profile', lambda _s: state['profile'])
    def start(profile, **options):
        assert not state['running'], 'two workers launched together'
        state.update(running=True, pid=1000 + len(state['starts']), profile=profile)
        run_id = options.pop('queue_run_id', None)
        if run_id:
            assert run_id == adapter.worker_queue().read()['current']['run_id']
            artifacts = adapter._bot_profile_root(profile) / 'artifacts'
            artifacts.mkdir(parents=True, exist_ok=True)
            (artifacts / 'run_state.json').write_text(json.dumps({
                'profile_name': profile, 'run_id': run_id, 'completed_at': 123, 'status': 'skipped'}))
        state['starts'].append((profile, options))
        return adapter.get_worker_status()
    monkeypatch.setattr(adapter, '_start_worker_profile', start)
    monkeypatch.setattr(WorkerQueue, 'kick', lambda _self: True)
    monkeypatch.setattr(WorkerQueue, 'wait_for_process', staticmethod(lambda _pid: state.update(running=False, pid=None)))
    monkeypatch.setattr(WorkerQueue, '_report_failed', lambda _self, job, text: state['reports'].append((job['profile'], text)))
    return adapter, state


def enqueue(adapter, profile, **options):
    profile = next(p for p in adapter.get_profiles() if p.key == profile)
    with file_lock(adapter.control_dir / 'worker_launch'):
        return adapter.worker_queue().enqueue_locked(profile, **options)


def test_fifo_duplicate_and_manual_permission_survive_reload(runtime):
    adapter, state = runtime
    adapter.start_profile_worker('alpha')
    assert adapter.start_profile_worker('beta', requester_id=200).queue_position == 1
    assert adapter.start_profile_worker('gamma', requester_id=100).queue_position == 2
    assert adapter.start_profile_worker('beta', ignore_cooldown=True, requester_id=200).queue_position == 1
    assert not adapter.start_profile_worker('alpha').queued
    assert len(adapter.worker_queue().read()['waiting']) == 2
    # A new dispatcher reads persisted jobs, not the old object's memory.
    WorkerQueue(adapter).run()
    assert [p for p, _ in state['starts']] == ['alpha', 'beta', 'gamma']
    assert state['starts'][1][1] == {'ignore_cooldown': True, 'boot_force': False}
    assert state['starts'][2][1] == {'ignore_cooldown': False, 'boot_force': False}
    assert adapter.get_control_state()['active_profile'] == 'alpha'
    assert not adapter.worker_queue().read()['waiting']
    assert not adapter.worker_queue().read()['current']


@pytest.mark.parametrize('action', ['snapshot', 'dispatch'])
def test_queue_reads_settings_once_per_action(runtime, monkeypatch, action):
    adapter, state = runtime
    enqueue(adapter, 'beta')
    queue = WorkerQueue(adapter)
    original = adapter.ensure_runtime_files
    reads = []

    def settings():
        reads.append(True)
        return original()

    monkeypatch.setattr(adapter, 'ensure_runtime_files', settings)
    if action == 'snapshot':
        monkeypatch.setattr(adapter, 'get_worker_status', ProjectAdapter.get_worker_status.__get__(adapter))
        assert queue.snapshot()['waiting'][0]['profile'] == 'beta'
    else:
        queue.run()
        assert [p for p, _ in state['starts']] == ['beta']
    assert len(reads) == 1


@pytest.mark.parametrize('boot', [True, False])
def test_repeat_request_preserves_job_without_rewriting_queue(runtime, monkeypatch, boot):
    adapter, _ = runtime
    if boot:
        monkeypatch.setenv('WORKER_FORCE_SEND_ON_BOOT', '1')
        monkeypatch.setattr(psutil, 'boot_time', lambda: 100)
    enqueue(adapter, 'beta', requester=200)
    assert enqueue(adapter, 'beta', requester=200, ignore_cooldown=not boot) == 1
    original = adapter.worker_queue().read()
    monkeypatch.setattr(WorkerQueue, 'save', lambda *_: pytest.fail('unchanged queue'))
    assert enqueue(adapter, 'beta', requester=200, ignore_cooldown=not boot) == 1
    adapter.telegram_config_path.write_text('{}')
    with pytest.raises(PermissionError):
        enqueue(adapter, 'beta', requester=200, ignore_cooldown=not boot)
    assert adapter.worker_queue().read() == original


def test_boot_force_is_saved_per_job_only(runtime, monkeypatch):
    adapter, state = runtime
    monkeypatch.setenv('WORKER_FORCE_SEND_ON_BOOT', '1')
    enqueue(adapter, 'alpha')
    monkeypatch.delenv('WORKER_FORCE_SEND_ON_BOOT')
    enqueue(adapter, 'beta')
    WorkerQueue(adapter).run()
    assert [options['boot_force'] for _, options in state['starts']] == [True, False]


@pytest.mark.parametrize('fresh_request', [False, True])
def test_reboot_does_not_inherit_the_previous_windows_startup_exception(runtime, monkeypatch, fresh_request):
    adapter, state = runtime
    monkeypatch.setenv('WORKER_FORCE_SEND_ON_BOOT', '1')
    enqueue(adapter, 'beta')
    queue = WorkerQueue(adapter)
    data = queue.read()
    data['waiting'][0]['created_at'] = 100
    queue.save(data)
    monkeypatch.setattr(psutil, 'boot_time', lambda: 200)
    if fresh_request:
        enqueue(adapter, 'beta')
    monkeypatch.delenv('WORKER_FORCE_SEND_ON_BOOT')
    WorkerQueue(adapter).run()
    assert state['starts'] == [('beta', {'ignore_cooldown': False, 'boot_force': fresh_request})]


@pytest.mark.parametrize('order', ['schedule_first', 'queue_first', 'resume_after_pause'])
@pytest.mark.parametrize('cooldown', [True, False])
def test_logon_never_retries_a_claim_interrupted_by_reboot(runtime, monkeypatch, order, cooldown):
    from scripts import start_worker_once as scheduled

    adapter, state = runtime
    boot = 1_800_000_000
    monkeypatch.setenv('WORKER_FORCE_SEND_ON_BOOT', '0')
    monkeypatch.setattr(scheduled.time, 'time', lambda: boot + 120.5)
    monkeypatch.setattr(scheduled, 'system_uptime_seconds', lambda: 120)
    monkeypatch.setattr(psutil, 'boot_time', lambda: boot)
    monkeypatch.setattr(scheduled, 'notify_worker_result', lambda *a, **kw: pytest.fail('unexpected report'))
    if cooldown:
        stamp = adapter._iter_target_state_paths('alpha_target', 'alpha')['last_send'][0]
        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.write_text(str(boot - 900))

    def logon(app):
        assert scheduled.start_scheduled(app, app.get_control_state(), boot_request=True) == 0

    # First boot. Power loss after the claim was saved, before a final result.
    enqueue(adapter, 'alpha')
    enqueue(adapter, 'beta')
    logon(adapter)
    assert adapter.worker_queue().read()['waiting'][0]['boot_force']
    with monkeypatch.context() as patch:
        patch.setattr(adapter, '_start_worker_profile', lambda *a, **kw: sys.exit(1))
        with pytest.raises(SystemExit):
            adapter.worker_queue().run()
    claim = adapter.worker_queue().read()['current']
    assert claim['profile'] == 'alpha' and claim['run_id']
    if order == 'resume_after_pause':
        adapter.set_paused(True)

    # Only the on-disk files survive the restart.
    boot += 1800
    os.environ.pop('WORKER_FORCE_SEND_ON_BOOT', None)
    app = ProjectAdapter(adapter.base_dir)
    app.ensure_runtime_files()
    monkeypatch.setattr(app, 'get_worker_status', adapter.get_worker_status)
    monkeypatch.setattr(app, '_start_worker_profile', adapter._start_worker_profile)
    monkeypatch.setattr(app.scheduler, 'reanchor_from_queue', lambda: {})
    queue = app.worker_queue()
    if order == 'resume_after_pause':
        before = queue.path.read_bytes()
        logon(app)
        assert queue.path.read_bytes() == before and not state['starts'] and not state['reports']
        app.set_paused(False)
    elif order == 'schedule_first':
        logon(app)
    queue.run()
    logon(app)
    queue.run()
    assert 'WORKER_FORCE_SEND_ON_BOOT' not in os.environ
    assert [p for p, _ in state['starts']] == ['beta']
    assert [p for p, _ in state['reports']] == ['alpha']
    assert [row['status'] for row in queue.read()['history']] == ['interrupted', 'finished']

    # A later boot or an ordinary due schedule is still a new request.
    if cooldown:
        boot += 1800
        logon(app)
        assert os.environ.get('WORKER_FORCE_SEND_ON_BOOT') == '1'
    else:
        assert scheduled.start_scheduled(app, app.get_control_state()) == 0
    assert [p for p, _ in state['starts']] == ['beta', 'alpha']


@pytest.mark.parametrize('source', ['legacy', 'profile_history'])
def test_logon_recognizes_old_and_evicted_interruptions_without_blocking_manual_runs(runtime, monkeypatch, source):
    from scripts import start_worker_once as scheduled

    adapter, state = runtime
    boot = 1_800_000_000
    monkeypatch.setattr(scheduled.time, 'time', lambda: boot + 60)
    monkeypatch.setattr(scheduled, 'system_uptime_seconds', lambda: 60)
    monkeypatch.setattr(scheduled, 'notify_worker_result', lambda *a, **kw: pytest.fail('unexpected report'))
    enqueue(adapter, 'alpha')
    queue = adapter.worker_queue()
    data = queue.read()
    job = data['current'] = data['waiting'].pop()
    job['created_at'] = boot - 600
    if source == 'legacy':
        job['profile'] = 'ALPHA'
    else:
        job.update(run_id='a' * 32, claimed_at=boot - 300)
    queue.save(data)
    queue.run()
    if source == 'profile_history':
        data = queue.read()
        data['history'].extend({'profile': 'beta', 'status': 'finished', 'id': str(n)} for n in range(50))
        queue.save(data)
        assert not queue.interrupted_runs('alpha')
    events = []
    assert scheduled.start_scheduled(adapter, adapter.get_control_state(), boot_request=True,
                                     record=lambda event, **_: events.append(event)) == 0
    assert events == ['skip_recovered_queue_run'] and not state['starts']
    assert 'WORKER_FORCE_SEND_ON_BOOT' not in os.environ
    assert adapter.start_profile_worker('alpha').running


def test_queued_dry_run_cannot_become_live_send(runtime):
    adapter, state = runtime
    adapter.update_control_state({'dry_run': True})
    enqueue(adapter, 'alpha')
    adapter.update_control_state({'dry_run': False})
    WorkerQueue(adapter).run()
    assert not state['starts']
    assert len(state['reports']) == 1


@pytest.mark.parametrize('change', ['revoked', 'recipient', 'disabled', 'deleted', 'login', 'no_targets'])
def test_invalid_job_is_reported_and_next_profile_starts(runtime, change):
    adapter, state = runtime
    enqueue(adapter, 'beta', requester=200)
    enqueue(adapter, 'gamma')
    if change == 'revoked':
        config = json.loads(adapter.telegram_config_path.read_text())
        config['allowed_chat_ids'] = [100]
        adapter.telegram_config_path.write_text(json.dumps(config))
    elif change == 'login':
        folder = adapter._get_profile_state_dir('beta')
        folder.mkdir(parents=True, exist_ok=True)
        (folder / 'session_import_required.json').write_text('{}')
    else:
        profiles = json.loads(adapter.profiles_path.read_text())
        if change == 'deleted':
            del profiles['beta']
        elif change == 'recipient':
            profiles['beta'][0]['url'] = '@changed_target'
        elif change == 'no_targets':
            profiles['beta'] = []
        else:
            profiles['beta'] = {'enabled': False, 'targets': profiles['beta']}
        adapter.profiles_path.write_text(json.dumps(profiles))
    WorkerQueue(adapter).run()
    assert [p for p, _ in state['starts']] == ['gamma']
    assert len(state['reports']) == 1 and state['reports'][0][0] == 'beta'
    data = adapter.worker_queue().read()
    if change == 'login':
        assert [j['profile'] for j in data['awaiting_login']] == ['beta']
        assert not any(j['profile'] == 'beta' for j in data['history'])
    else:
        assert data['history'][0]['status'] == 'failed'


def hold_for_login(adapter, *, requester=200):
    enqueue(adapter, 'beta', requester=requester)
    root = adapter._bot_profile_root('beta')
    root.joinpath('state').mkdir(parents=True, exist_ok=True)
    marker = root / 'state' / 'session_import_required.json'
    marker.write_text('{}')
    WorkerQueue(adapter).run()
    return marker


@pytest.mark.parametrize('held', [False, True])
@pytest.mark.parametrize('change', ['reinvite', 'transfer', 'replace_bot', 'other_user', 'other_profile', 'role'])
def test_queue_respects_original_telegram_grant(runtime, monkeypatch, change, held):
    from yara_app.telegram_setup import TelegramSetup

    adapter, state = runtime
    setup = TelegramSetup(adapter)
    monkeypatch.setattr(adapter, 'get_telegram_bot_status', lambda: WorkerStatus(False, None))
    monkeypatch.setattr(adapter, 'profile_login_confirmed', lambda _key: True)
    setup.save({'token': '123456:' + 'test_' * 6})
    if held:
        marker = hold_for_login(adapter)
        marker.unlink()
    else:
        enqueue(adapter, 'beta', requester=200)
    stale = change not in ('other_profile', 'other_user')
    if change == 'reinvite':
        setup.change_access(100, 200, 'revoke')
        setup.change_access(100, 200, 'user')
        setup.save({'profile_owners': {'beta': [200]}})
    elif change == 'transfer':
        setup.save({'allowed_chat_ids': [100, 200, 300], 'profile_owners': {'beta': [300]}})
        setup.save({'profile_owners': {'beta': [200]}})
    elif change == 'other_profile':
        setup.save({'profile_owners': {'beta': [200], 'gamma': [200]}})
    elif change == 'role':
        setup.change_access(100, 200, 'admin')
        setup.change_access(100, 200, 'user')
    elif change == 'replace_bot':
        setup.save({'token': '987654:' + 'fake_' * 6})
    else:
        setup.change_access(100, 300, 'user')
    # A queue can outlive a button. Saving an unrelated setting expires old button timestamps.
    with monkeypatch.context() as patch:
        patch.setattr('yara_app.telegram_setup.time.time_ns', lambda: 2**62)
        setup.save({'admin_name': 'New name'})
    assert '200' not in setup._read().get('access_changed_ns', {})
    adapter.worker_queue().authorize('beta', 200)
    row, = adapter.worker_queue().snapshot()['awaiting_login' if held else 'waiting']
    assert bool(row.get('access_changed')) == stale
    assert 'queue_grant' not in row and 'requester' not in row
    if held:
        assert row['can_resume'] == (not stale)
        if stale:
            with pytest.raises(PermissionError, match='заявк'):
                enqueue(adapter, 'beta', requester=200)
            assert not state['starts']
            assert adapter.worker_queue().read()['awaiting_login'][0]['profile'] == 'beta'
            return
        enqueue(adapter, 'beta', requester=200)
    elif stale:
        for requester in (None, 100, 200):
            with pytest.raises(PermissionError, match='заявк'):
                enqueue(adapter, 'beta', requester=requester, ignore_cooldown=True)
        assert not adapter.worker_queue().read()['waiting'][0]['ignore_cooldown']
    enqueue(adapter, 'gamma')
    WorkerQueue(adapter).run()
    if not stale:
        assert [p for p, _ in state['starts']] == ['beta', 'gamma']
    else:
        assert [p for p, _ in state['starts']] == ['gamma']
        assert state['reports'][0][0] == 'beta'
        log = (adapter.common_logs_dir / 'worker_queue.log').read_text('utf-8')
        assert log.count('Запуск профиля beta отменён. Изменились права в Telegram.') == 1
        assert 'Проверьте настройки и вход' not in log
        assert 'заявк' in state['reports'][0][1].lower()
        enqueue(adapter, 'beta', requester=200)
        WorkerQueue(adapter).run()
        assert [p for p, _ in state['starts']] == ['gamma', 'beta']


def _isolated_schedule_tick(root, boot, scenario, ready, proceed):
    """Each Windows trigger has its own environment, adapter and process locks."""
    from scripts import start_worker_once as scheduled

    def forbidden(*_args, **_kwargs):
        raise AssertionError('unexpected direct worker, notification or external process')

    def guard(event, _args):
        if event in ('socket.connect', 'subprocess.Popen'):
            forbidden()

    sys.addaudithook(guard)
    adapter = ProjectAdapter(root)

    def status():
        running = scenario == 'running' and proceed.is_set()
        return WorkerStatus(running=running, pid=1000 if running else None)

    def synchronized_lock(path):
        if path.name == 'worker_launch':
            # Both initial snapshots are complete. Let the parent stop work or
            # start the same profile before either task takes the real lock.
            ready.set()
            assert proceed.wait(10)
        return file_lock(path)

    adapter.get_worker_status = status
    adapter._running_worker_profile = lambda _: 'alpha'
    adapter._start_worker_profile = forbidden
    WorkerQueue.kick = lambda _self: True
    scheduled.file_lock = synchronized_lock
    scheduled.notify_worker_result = forbidden
    scheduled.system_uptime_seconds = lambda: 60
    scheduled.boot_session_id = lambda _: '42'
    events = []
    result = scheduled.start_scheduled(adapter, adapter.get_control_state(), boot_request=boot,
                                       record=lambda event, **_kw: events.append(event))
    expected = {'running': 'skip_worker_running', 'stop': 'skip_schedule_changed', 'queued': 'worker_queued',
                'drained': 'skip_newer_run', 'revoked': 'skip_queue_access_changed'}
    assert result == (3 if scenario == 'revoked' else 0) and events == [expected[scenario]], events


@pytest.mark.parametrize('scenario', ['queued', 'running', 'stop', 'drained', 'revoked'])
def test_parallel_sign_in_and_schedule_recover_saved_queue_once(runtime, monkeypatch, scenario):
    from scripts import start_worker_once as scheduled
    from yara_app.auth_flow import record_session_validation

    adapter, state = runtime
    monkeypatch.setenv('YARA_BASE_DIR', str(adapter.base_dir))
    monkeypatch.setenv('TG_DISABLE_NOTIFICATIONS', '1')
    monkeypatch.setattr(psutil, 'boot_time', lambda: 0)
    marker = hold_for_login(adapter)
    held, = WorkerQueue(adapter).read()['awaiting_login']
    if scenario == 'revoked':
        config = json.loads(adapter.telegram_config_path.read_text())
        config['profile_owners']['alpha'] = [200]
        adapter.telegram_config_path.write_text(json.dumps(config))
        enqueue(adapter, 'alpha', requester=200)
    elif scenario == 'drained':
        enqueue(adapter, 'alpha')
    if scenario != 'running':
        enqueue(adapter, 'gamma')
    ctx = multiprocessing.get_context('spawn')
    proceed = ctx.Event()
    ready = [ctx.Event(), ctx.Event()]
    triggers = [ctx.Process(target=_isolated_schedule_tick,
                            args=(adapter.base_dir, boot, scenario, signal, proceed))
                for boot, signal in zip((True, False), ready, strict=True)]
    try:
        for task in triggers:
            task.start()
        assert all(signal.wait(10) for signal in ready)
        if scenario == 'revoked':
            del config['profile_owners']['alpha']
            adapter.telegram_config_path.write_text(json.dumps(config))
        elif scenario == 'drained':
            start = adapter._start_worker_profile

            def launch(key, **kwargs):
                adapter.update_control_state({'last_run_profile': key, 'last_run_started_at': scheduled.time.time()})
                return start(key, **kwargs)

            monkeypatch.setattr(adapter, '_start_worker_profile', launch)
            WorkerQueue(adapter).run()
        elif scenario == 'running':
            assert adapter.start_profile_worker('alpha').running
            enqueue(adapter, 'gamma')
        elif scenario == 'stop':
            monkeypatch.setattr(adapter, 'stop_worker', lambda: WorkerStatus(False, None))
            monkeypatch.setattr(adapter, 'stop_telegram_bot', lambda: WorkerStatus(False, None))
            adapter.stop_all()
    finally:
        proceed.set()
        for task in triggers:
            if task.pid:
                task.join(10)
                if task.is_alive():
                    task.terminate()
                    task.join(2)
    assert [task.exitcode for task in triggers] == [0, 0]
    saved = WorkerQueue(adapter).read()
    if scenario in ('drained', 'revoked'):
        assert saved['awaiting_login'] == [held]
        WorkerQueue(adapter).run()
        expected = ['gamma'] if scenario == 'revoked' else ['alpha', 'gamma']
        assert [key for key, _ in state['starts']] == expected
        failures = [text for key, text in state['reports'] if key == 'alpha']
        assert len(failures) == int(scenario == 'revoked')
        assert not WorkerQueue(adapter).read()['waiting']
        return
    if scenario == 'stop':
        assert not saved['waiting'] and not saved['awaiting_login'] and not state['starts']
        assert scheduled.start_scheduled(adapter, adapter.get_control_state()) == 0
        assert [profile for profile, _ in state['starts']] == ['alpha']
        return
    expected = ['gamma', 'alpha'] if scenario == 'queued' else ['gamma']
    assert [job['profile'] for job in saved['waiting']] == expected
    assert saved['awaiting_login'] == [held]
    if scenario == 'queued':
        # A second sign-in in this same boot must not replace the first claim.
        monkeypatch.setattr(scheduled, 'system_uptime_seconds', lambda: 60)
        monkeypatch.setattr(scheduled, 'boot_session_id', lambda _: '42')
        assert scheduled.start_scheduled(adapter, adapter.get_control_state(), boot_request=True) == 0
        assert WorkerQueue(adapter).read() == saved
    WorkerQueue(adapter).run()
    with pytest.raises(LoginRequired):
        adapter.start_profile_worker('beta', requester_id=200)
    marker.unlink()
    record_session_validation(marker.parent, valid=True, source='test')
    monkeypatch.setattr(adapter, '_browser_vault_status', lambda _: {'sealed': True, 'cookies_exists': True})
    assert adapter.profile_login_confirmed('beta')
    WorkerQueue(adapter).run()
    order = ['gamma', 'alpha'] if scenario == 'queued' else ['alpha', 'gamma']
    assert [profile for profile, _ in state['starts']] == order
    assert len(state['reports']) == 1
    if scenario == 'queued':
        assert [options['boot_force'] for _, options in state['starts']] == [False, True]
    assert adapter.start_profile_worker('beta', requester_id=200).queued
    assert WorkerQueue(adapter).read()['waiting'][0]['id'] == held['id']
    WorkerQueue(adapter).run()
    assert [profile for profile, _ in state['starts']] == order + ['beta']
    final = WorkerQueue(adapter).read()
    assert not final['waiting'] and not final['awaiting_login'] and not final['current']


@pytest.mark.parametrize('blocker', ['expired', 'manual', 'invalid'])
def test_login_wait_survives_reload_and_never_blocks_or_retries(runtime, monkeypatch, blocker):
    from yara_app.auth_flow import record_session_validation
    from yara_app.native_login import LOGIN_PENDING

    adapter, state = runtime
    enqueue(adapter, 'beta', requester=200)
    enqueue(adapter, 'gamma')
    root = adapter._bot_profile_root('beta')
    if blocker == 'invalid':
        record_session_validation(root / 'state', valid=False, source='test')
    else:
        marker = root / ('browser' if blocker == 'manual' else 'state') / (LOGIN_PENDING if blocker == 'manual' else 'session_import_required.json')
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text('{}')
    WorkerQueue(adapter).run()
    assert [p for p, _ in state['starts']] == ['gamma']
    assert WorkerQueue(adapter).snapshot()['awaiting_login'][0]['can_resume'] is False
    WorkerQueue(adapter).run()
    assert len(state['reports']) == 1  # Reading/restarting does not notify repeatedly.
    # Successful login alone must not send anything. The user resumes explicitly.
    if blocker != 'invalid':
        marker.unlink()
    record_session_validation(root / 'state', valid=True, source='test')
    monkeypatch.setattr(adapter, 'profile_login_confirmed', lambda key: key == 'beta')
    WorkerQueue(adapter).run()
    assert len(state['starts']) == 1
    held_id = WorkerQueue(adapter).read()['awaiting_login'][0]['id']
    result = adapter.start_profile_worker('beta', requester_id=200)
    assert result.queued and result.queue_position == 1
    assert WorkerQueue(adapter).read()['waiting'][0]['id'] == held_id
    assert not WorkerQueue(adapter).read()['awaiting_login']
    WorkerQueue(adapter).run()
    assert [p for p, _ in state['starts']] == ['gamma', 'beta']


def test_resume_requires_verified_login_and_preserves_job(runtime, monkeypatch):
    adapter, state = runtime
    marker = hold_for_login(adapter)
    before = WorkerQueue(adapter).read()['awaiting_login'][0]
    with pytest.raises(LoginRequired):
        adapter.start_profile_worker('beta', requester_id=200)
    marker.unlink()
    checks = []
    monkeypatch.setattr(adapter, '_session_validation_summary', lambda root: checks.append(root) or {'valid': None})
    with pytest.raises(LoginRequired):
        adapter.start_profile_worker('beta', requester_id=200)
    assert checks == [adapter._bot_profile_root('beta')]
    assert WorkerQueue(adapter).read()['awaiting_login'][0] == before
    assert not state['starts']


def test_interrupted_move_to_login_wait_never_claims_an_unlaunched_job(runtime, monkeypatch):
    adapter, state = runtime
    enqueue(adapter, 'beta', requester=200)
    enqueue(adapter, 'gamma')
    marker = adapter._bot_profile_root('beta') / 'state/session_import_required.json'
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text('{}')
    queue = WorkerQueue(adapter)
    before = queue.path.read_bytes()
    save = queue.save

    def interrupt(data):
        if data['awaiting_login']:
            raise OSError('disk full')
        save(data)

    monkeypatch.setattr(queue, 'save', interrupt)
    with pytest.raises(OSError, match='disk full'):
        queue.run()
    assert queue.path.read_bytes() == before
    WorkerQueue(adapter).run()
    after = queue.read()
    held, = after['awaiting_login']
    assert held['profile'] == 'beta' and held['requester'] == 200 and 'run_id' not in held
    assert [row['profile'] for row in after['history']] == ['gamma']
    assert [p for p, _ in state['starts']] == ['gamma']
    assert not queue.interrupted_runs('beta')


def test_resumed_login_wait_rechecks_session_after_dispatcher_restart(runtime, monkeypatch):
    adapter, state = runtime
    marker = hold_for_login(adapter)
    marker.unlink()
    monkeypatch.setattr(adapter, 'profile_login_confirmed', lambda key: True)
    assert adapter.start_profile_worker('beta', requester_id=200).queued
    job, = WorkerQueue(adapter).read()['waiting']
    monkeypatch.setattr(adapter, 'profile_login_confirmed', lambda key: False)
    WorkerQueue(adapter).run()
    held, = WorkerQueue(adapter).read()['awaiting_login']
    assert held['id'] == job['id'] and not state['starts']


@pytest.mark.parametrize('change', ['revoked', 'recipient', 'disabled', 'deleted', 'mode'])
def test_login_resume_revalidates_original_request(runtime, monkeypatch, change):
    adapter, state = runtime
    marker = hold_for_login(adapter)
    marker.unlink()
    monkeypatch.setattr(adapter, 'profile_login_confirmed', lambda _key: True)
    if change == 'revoked':
        config = json.loads(adapter.telegram_config_path.read_text())
        config['profile_owners'] = {}
        adapter.telegram_config_path.write_text(json.dumps(config))
    elif change == 'mode':
        adapter.update_control_state({'dry_run': True})
    else:
        profiles = json.loads(adapter.profiles_path.read_text())
        if change == 'deleted':
            del profiles['beta']
        elif change == 'disabled':
            profiles['beta'] = {'enabled': False, 'targets': profiles['beta']}
        else:
            profiles['beta'][0]['url'] = '@someone_else'
        adapter.profiles_path.write_text(json.dumps(profiles))
    # Even an admin's new click must not replace the original revoked owner.
    with pytest.raises((ValueError, PermissionError)):
        adapter.start_profile_worker('beta', requester_id=100)
    assert not state['starts']
    assert WorkerQueue(adapter).read()['awaiting_login'][0]['requester'] == 200
    assert WorkerQueue(adapter).cancel('beta') == 1


def test_snapshot_reads_permissions_once_for_waiting_and_held_jobs(runtime, monkeypatch):
    from yara_app import telegram_setup, worker_queue

    adapter, _ = runtime
    original = worker_queue.read_json
    parse = telegram_setup.parse_chat_ids
    reads, parses = [], []

    def count_ids(items):
        if items == [100, 200]:
            parses.append(True)
        return parse(items)

    monkeypatch.setattr(telegram_setup, 'parse_chat_ids', count_ids)

    def count(path, *args):
        if path == adapter.telegram_config_path:
            reads.append(path)
        return original(path, *args)

    monkeypatch.setattr(worker_queue, 'read_json', count)
    enqueue(adapter, 'alpha')
    queue = adapter.worker_queue()
    assert queue.snapshot()['waiting'][0]['profile'] == 'alpha'
    assert not reads
    queue.cancel('alpha')
    hold_for_login(adapter)
    enqueue(adapter, 'gamma', requester=100)
    reads.clear()
    parses.clear()
    result = queue.snapshot()
    assert len(result['waiting']) == len(result['awaiting_login']) == 1
    assert len(reads) == len(parses) == 1
    config = json.loads(adapter.telegram_config_path.read_text())
    config['profile_owners'] = {}
    adapter.telegram_config_path.write_text(json.dumps(config))
    assert queue.snapshot()['awaiting_login'][0]['access_changed']
    assert len(reads) == len(parses) == 2


def test_duplicate_click_does_not_replace_original_requester(runtime):
    adapter, state = runtime
    enqueue(adapter, 'beta', requester=200)
    enqueue(adapter, 'beta', ignore_cooldown=True, requester=100)
    item = WorkerQueue(adapter).read()['waiting'][0]
    assert item['requester'] == 200 and item['ignore_cooldown'] is False
    config = json.loads(adapter.telegram_config_path.read_text())
    config['profile_owners'] = {}
    adapter.telegram_config_path.write_text(json.dumps(config))
    WorkerQueue(adapter).run()
    assert not state['starts']


def test_resume_drops_old_boot_and_manual_exceptions(runtime, monkeypatch):
    adapter, state = runtime
    monkeypatch.setenv('WORKER_FORCE_SEND_ON_BOOT', '1')
    enqueue(adapter, 'beta', requester=200, ignore_cooldown=True)
    marker = hold_for_login(adapter)
    marker.unlink()
    monkeypatch.setattr(adapter, 'profile_login_confirmed', lambda _key: True)
    adapter.start_profile_worker('beta', requester_id=200)
    WorkerQueue(adapter).run()
    assert state['starts'] == [('beta', {'ignore_cooldown': False, 'boot_force': False})]


def test_error_after_launch_attempt_is_never_treated_as_safe_login_wait(runtime, monkeypatch):
    adapter, _state = runtime
    enqueue(adapter, 'beta')
    def uncertain_start(*_args, **_kwargs):
        raise LoginRequired('A process might already have started')
    monkeypatch.setattr(adapter, '_start_worker_profile', uncertain_start)
    WorkerQueue(adapter).run()
    data = WorkerQueue(adapter).read()
    assert not data['awaiting_login'] and not data['waiting']
    assert data['history'][0]['status'] == 'failed'


def test_stop_all_also_cancels_jobs_waiting_for_login(runtime, monkeypatch):
    adapter, state = runtime
    hold_for_login(adapter)
    monkeypatch.setattr(adapter, 'stop_worker', lambda: WorkerStatus(False, None))
    monkeypatch.setattr(adapter, 'stop_telegram_bot', lambda: WorkerStatus(False, None))
    adapter.stop_all()
    data = WorkerQueue(adapter).read()
    assert not data['awaiting_login'] and not state['starts']
    assert data['history'][0]['status'] == 'cancelled'


def test_held_only_queue_does_not_start_idle_dispatcher(tmp_path, monkeypatch):
    adapter = ProjectAdapter(tmp_path)
    adapter.ensure_runtime_files()
    adapter.create_profile('beta')
    enqueue(adapter, 'beta')
    queue = WorkerQueue(adapter)
    data = queue.read()
    data['awaiting_login'].append(data['waiting'].pop())
    queue.save(data)
    monkeypatch.setattr('yara_app.worker_queue.subprocess.Popen', lambda *_a, **_kw: pytest.fail('idle dispatcher started'))
    assert queue.kick()


def test_legacy_queue_is_read_without_overwriting_or_losing_fields(runtime):
    adapter, _state = runtime
    queue = WorkerQueue(adapter)
    old = {'waiting': [], 'current': None, 'history': [], 'extension': {'keep': True}}
    original = json.dumps(old)
    queue.path.write_text(original)
    data = queue.read()
    assert data['awaiting_login'] == [] and queue.path.read_text() == original
    queue.save(data)
    assert queue.read()['extension'] == {'keep': True}


def test_cancellation_cannot_stop_other_profile(runtime, monkeypatch):
    adapter, _state = runtime
    adapter.start_profile_worker('alpha')
    adapter.start_profile_worker('beta', requester_id=200)
    adapter.start_profile_worker('gamma', requester_id=100)
    monkeypatch.setattr(adapter, 'stop_worker', lambda: pytest.fail('foreign worker stopped'))
    assert not adapter.stop_profile_worker('beta').running
    assert [j['profile'] for j in adapter.worker_queue().read()['waiting']] == ['gamma']
    assert adapter.worker_queue().cancel() == 1
    assert adapter.get_worker_status().running


def test_stop_all_cancels_waiting_work_before_stopping_current(runtime, monkeypatch):
    adapter, _state = runtime
    enqueue(adapter, 'beta')
    stopped = []
    def stop():
        assert not adapter.worker_queue().read()['waiting']
        stopped.append(True)
        return WorkerStatus(running=False, pid=None)
    monkeypatch.setattr(adapter, 'stop_worker', stop)
    monkeypatch.setattr(adapter, 'stop_telegram_bot', stop)
    adapter.stop_all()
    assert len(stopped) == 2


@pytest.mark.parametrize('failed', [('queue',), ('telegram',), ('worker',), ('worker', 'telegram')])
def test_partial_stop_tries_every_component_without_restarting(runtime, monkeypatch, failed):
    adapter, _state = runtime
    adapter.update_control_state({'paused': True, 'custom': 'keep'})
    calls = []

    def action(name):
        calls.append(name)
        if name in failed:
            raise RuntimeError('private detail')
        return WorkerStatus(False, None)

    monkeypatch.setattr(WorkerQueue, 'cancel', lambda _q: action('queue'))
    monkeypatch.setattr(adapter, 'stop_worker', lambda: action('worker'))
    monkeypatch.setattr(adapter, 'stop_telegram_bot', lambda: action('telegram'))
    monkeypatch.setattr(adapter, 'start_all', lambda: pytest.fail('partial stop must not restart'))
    with pytest.raises(RuntimeError) as error:
        adapter.restart_all()
    assert calls == ['queue', 'worker', 'telegram']
    labels = {'worker': 'отправку', 'telegram': 'управление Telegram', 'queue': 'очередь'}
    for key, label in labels.items():
        assert (label in str(error.value)) == (key in failed)
    log = adapter.launcher_log_path.read_text(encoding='utf-8')
    assert 'private detail' not in log + str(error.value)
    assert log.count('[ERROR]') == 1
    assert str(error.value) in log
    state = adapter.get_control_state()
    assert state['paused'] and state['active_profile'] == 'alpha' and state['custom'] == 'keep'


@pytest.mark.parametrize('flag', ['paused', 'stop_requested'])
def test_pause_and_stop_hold_waiting_jobs(runtime, flag):
    adapter, state = runtime
    enqueue(adapter, 'beta')
    adapter.update_control_state({flag: True})
    WorkerQueue(adapter).run()
    assert not state['starts']
    assert len(adapter.worker_queue().read()['waiting']) == 1
    adapter.update_control_state({flag: False})
    WorkerQueue(adapter).run()
    assert [p for p, _ in state['starts']] == ['beta']


@pytest.mark.parametrize('reset', [False, True])
def test_unpause_waits_for_exiting_dispatcher(runtime, monkeypatch, reset):
    adapter, _state = runtime
    enqueue(adapter, 'beta')
    adapter.set_paused(True)
    queue = adapter.worker_queue()
    resumed = []
    attempted = threading.Event()

    def observe_launch_lock(path, **kwargs):
        if path == queue.launch_lock:
            attempted.set()
        return file_lock(path, **kwargs)

    def kick(self):
        try:
            with file_lock(self.dispatch_lock, timeout=0):
                resumed.append(True)
        except TimeoutError:
            pass  # Existing dispatcher is assumed to take over.
        attempted.set()
        return True

    monkeypatch.setattr('yara_app.project_adapter.file_lock', observe_launch_lock)
    monkeypatch.setattr(WorkerQueue, 'kick', kick)
    with ThreadPoolExecutor(max_workers=1) as pool:
        # Dispatcher has observed the pause and is just about to release its lease.
        with file_lock(queue.launch_lock), file_lock(queue.dispatch_lock):
            future = pool.submit(adapter.reset_runtime_flags if reset else lambda: adapter.set_paused(False))
            assert attempted.wait(3)
            assert not future.done()
        future.result(timeout=3)
    assert resumed == [True]


def test_exception_without_message_does_not_stall_queue(runtime, monkeypatch):
    adapter, state = runtime
    enqueue(adapter, 'alpha')
    enqueue(adapter, 'beta')
    start = adapter._start_worker_profile

    def fail_first(profile, **kwargs):
        if profile == 'alpha':
            raise TimeoutError()
        return start(profile, **kwargs)

    monkeypatch.setattr(adapter, '_start_worker_profile', fail_first)
    WorkerQueue(adapter).run()
    assert [profile for profile, _ in state['starts']] == ['beta']
    assert state['reports'][0][0] == 'alpha' and state['reports'][0][1]
    assert [job['status'] for job in adapter.worker_queue().read()['history']] == ['failed', 'finished']


def test_manual_resume_rechecks_pending_jobs_and_control_flags(runtime, monkeypatch):
    adapter, state = runtime
    resumes = []
    monkeypatch.setattr(adapter, 'resume_worker_queue', lambda: resumes.append(True) or True)
    queue = adapter.worker_queue()
    enqueue(adapter, 'beta')
    old = queue.snapshot()['resume_token']
    queue.cancel('beta')
    enqueue(adapter, 'beta')
    current = queue.snapshot()['resume_token']
    for token in ('', old):
        with pytest.raises(ValueError, match='изменилась'):
            adapter.resume_displayed_queue(token)
    for flag in ('paused', 'stop_requested'):
        adapter.update_control_state({flag: True})
        with pytest.raises(ValueError):
            adapter.resume_displayed_queue(current)
        adapter.update_control_state({flag: False})
    state.update(running=True, pid=111)
    with pytest.raises(ValueError, match='изменилась'):
        adapter.resume_displayed_queue(current)
    state.update(running=False, pid=None)
    assert not resumes
    assert adapter.resume_displayed_queue(current)
    assert resumes == [True]


def test_stop_after_preview_blocks_desktop_launch(runtime):
    adapter, state = runtime
    revision = adapter.get_profile_overview('alpha', compact=True)['launch_revision']
    adapter.update_control_state({'stop_requested': True})
    with pytest.raises(ValueError, match='Остановка'):
        adapter.start_displayed_profile('alpha', revision)
    assert not state['starts'] and adapter.get_control_state()['stop_requested']


@pytest.mark.parametrize('other_worker', [False, True])
def test_crashed_current_is_never_replayed(runtime, other_worker):
    adapter, state = runtime
    enqueue(adapter, 'alpha')
    enqueue(adapter, 'beta')
    queue = adapter.worker_queue()
    data = queue.read()
    data['current'] = data['waiting'].pop(0)
    queue.save(data)
    if other_worker:
        state.update(running=True, pid=777, profile='gamma')
    WorkerQueue(adapter).run()
    assert [p for p, _ in state['starts']] == ['beta']
    assert [profile for profile, _ in state['reports']] == ['alpha']
    assert [(item['profile'], item['status']) for item in queue.read()['history']] == [
        ('alpha', 'interrupted'), ('beta', 'finished')]


@pytest.mark.parametrize('boot', [True, False])
@pytest.mark.parametrize('available', [True, False, None])
def test_scheduled_recovery_issues_only_one_report_for_unsettled_job(runtime, monkeypatch, boot, available):
    from scripts import start_worker_once as scheduled

    adapter, state = runtime
    enqueue(adapter, 'alpha')
    enqueue(adapter, 'beta')
    queue = WorkerQueue(adapter)
    data = queue.read()
    job = data['current'] = data['waiting'].pop(0)
    job.update(run_id='a' * 32, claimed_at=job['created_at'])
    queue.save(data)
    kicks = []
    notices = []
    def kick(self):
        kicks.append(True)
        if available is None:
            raise OSError('private runner path')
        return available

    monkeypatch.setattr(WorkerQueue, 'kick', kick)
    monkeypatch.setattr(scheduled, 'notify_worker_result', lambda *args, **kw: notices.append(kw['reason']))
    monkeypatch.setattr(scheduled, 'claim_profile_boot_force', lambda *args: True)
    monkeypatch.setattr(scheduled, 'ProjectAdapter', lambda path: adapter)
    monkeypatch.setattr(scheduled, 'PROJECT_ROOT', adapter.base_dir)
    monkeypatch.setattr(sys, 'argv', ['start_worker_once.py'] + (['--boot-force'] if boot else []))
    result = scheduled.main()
    assert result == (0 if available else 3)
    assert not notices and not state['starts'] and kicks == [True]
    log = (adapter.common_logs_dir / 'worker_scheduler.log').read_text('utf8').splitlines()
    assert len(log) == 1 and 'alpha' in log[0] and 'private' not in log[0]
    assert ('предыдущего запуска' if available else 'возобновить очередь') in log[0]
    assert ('[WARNING]' if available else '[ERROR]') in log[0]
    assert queue.read()['current'] == job
    WorkerQueue(adapter).run()
    assert [profile for profile, _ in state['reports']] == ['alpha']
    assert [profile for profile, _ in state['starts']] == ['beta']


@pytest.mark.parametrize('legacy_duplicate', [False, True])
def test_unresolved_current_cannot_leave_an_automatic_retry_after_restart(runtime, legacy_duplicate):
    adapter, state = runtime
    enqueue(adapter, 'alpha')
    enqueue(adapter, 'beta')
    queue = WorkerQueue(adapter)
    data = queue.read()
    current = data['current'] = data['waiting'].pop(0)
    if legacy_duplicate:
        data['waiting'].append({**current, 'id': 'second', 'ignore_cooldown': True})
    queue.save(data)
    if not legacy_duplicate:
        with pytest.raises(ValueError, match='Предыдущий запуск'):
            adapter.start_profile_worker('alpha', ignore_cooldown=True)
    WorkerQueue(adapter).run()
    assert [p for p, _ in state['starts']] == ['beta']
    assert [p for p, _ in state['reports']] == ['alpha']
    result = queue.read()
    assert not result['waiting'] and not result['current']
    if legacy_duplicate:
        assert any(row['id'] == 'second' and row['status'] == 'cancelled' for row in result['history'])


@pytest.mark.parametrize('pending', ['waiting', 'awaiting_login'])
@pytest.mark.parametrize('receipt', [True, False])
def test_restart_removes_only_the_duplicate_claim_while_paused(runtime, pending, receipt):
    adapter, state = runtime
    enqueue(adapter, 'alpha')
    enqueue(adapter, 'beta')
    queue = WorkerQueue(adapter)
    data = queue.read()
    job = data['current'] = data['waiting'].pop(0)
    data[pending].append(dict(job))
    job['run_id'] = 'a' * 32
    if receipt:
        artifacts = adapter._bot_profile_root('alpha') / 'artifacts'
        artifacts.mkdir(parents=True, exist_ok=True)
        (artifacts / 'run_state.json').write_text(json.dumps({
            'profile_name': 'alpha', 'status': 'success', 'completed_at': 123, 'run_id': job['run_id']}))
    queue.save(data)
    adapter.update_control_state({'paused': True, 'active_profile': 'gamma'})
    WorkerQueue(adapter).run()
    restored = queue.read()
    assert not restored['current'] and not restored['awaiting_login']
    assert [item['profile'] for item in restored['waiting']] == ['beta']
    view = WorkerQueue(adapter).snapshot()
    assert view['paused'] and not view['current'] and not view['awaiting_login']
    assert [item['profile'] for item in view['waiting']] == ['beta']
    assert not state['starts']
    assert restored['history'][-1]['status'] == ('finished' if receipt else 'interrupted')
    adapter.set_paused(False)
    WorkerQueue(adapter).run()
    assert [name for name, _ in state['starts']] == ['beta']
    assert adapter.get_control_state()['active_profile'] == 'gamma'


@pytest.mark.parametrize('pending', ['waiting', 'awaiting_login'])
def test_restart_does_not_retry_interrupted_profile_under_different_case(runtime, pending):
    adapter, state = runtime
    enqueue(adapter, 'alpha')
    enqueue(adapter, 'beta')
    queue = WorkerQueue(adapter)
    data = queue.read()
    data['current'] = {**data['waiting'][0], 'id': 'earlier', 'profile': 'ALPHA'}
    if pending == 'awaiting_login':
        data['awaiting_login'].append(data['waiting'].pop(0))
    queue.save(data)
    WorkerQueue(adapter).run()
    assert [name for name, _ in state['starts']] == ['beta']
    assert [name for name, _ in state['reports']] == ['ALPHA']
    view = WorkerQueue(adapter).snapshot()
    assert not view['waiting'] and not view['awaiting_login'] and not view['current']


@pytest.mark.parametrize('corruption', ['empty_id', 'conflicting_id'])
def test_dispatcher_does_not_merge_damaged_job_identities(runtime, corruption):
    adapter, state = runtime
    enqueue(adapter, 'alpha')
    enqueue(adapter, 'beta')
    queue = WorkerQueue(adapter)
    data = queue.read()
    data['waiting'][0]['id'] = '' if corruption == 'empty_id' else data['waiting'][1]['id']
    queue.save(data)
    before = queue.path.read_bytes()
    with pytest.raises(ValueError):
        WorkerQueue(adapter).run()
    assert queue.path.read_bytes() == before and not state['starts']
    assert queue.snapshot()['error']


@pytest.mark.parametrize('stale', ['claim', 'history'])
def test_restart_skips_a_previously_started_waiting_job(runtime, stale):
    adapter, state = runtime
    enqueue(adapter, 'alpha')
    enqueue(adapter, 'beta')
    queue = WorkerQueue(adapter)
    data = queue.read()
    job = data['waiting'][0]
    if stale == 'claim':
        job.update(run_id='a' * 32, claimed_at=job['created_at'])
    else:
        data['history'].append({**job, 'status': 'finished', 'run_status': 'success'})
    queue.save(data)
    WorkerQueue(adapter).run()
    assert [name for name, _ in state['starts']] == ['beta']
    assert not queue.read()['waiting'] and not queue.read()['current']
    assert [name for name, _ in state['reports']] == (['alpha'] if stale == 'claim' else [])


@pytest.mark.parametrize('status', ['finished', 'interrupted'])
def test_stale_current_cannot_replace_a_saved_result_or_start_a_retry(runtime, status):
    adapter, state = runtime
    enqueue(adapter, 'alpha')
    enqueue(adapter, 'beta')
    queue = WorkerQueue(adapter)
    data = queue.read()
    job = data['current'] = data['waiting'].pop(0)
    entry = {**job, 'status': status}
    data['history'].append(entry)
    if status == 'interrupted':
        data['waiting'].append({**job, 'id': 'another-request'})
    queue.save(data)
    WorkerQueue(adapter).run()
    assert [name for name, _ in state['starts']] == ['beta']
    assert not state['reports']
    assert [row for row in queue.read()['history'] if row['id'] == job['id']] == [entry]


def test_new_request_for_completed_profile_keeps_its_own_place(runtime):
    adapter, state = runtime
    enqueue(adapter, 'alpha')
    enqueue(adapter, 'beta')
    queue = WorkerQueue(adapter)
    data = queue.read()
    current = data['current'] = data['waiting'].pop(0)
    current['run_id'] = 'a' * 32
    artifacts = adapter._bot_profile_root('alpha') / 'artifacts'
    artifacts.mkdir(parents=True, exist_ok=True)
    (artifacts / 'run_state.json').write_text(json.dumps({
        'profile_name': 'alpha', 'status': 'skipped', 'completed_at': 123, 'run_id': current['run_id']}))
    queue.save(data)
    assert enqueue(adapter, 'alpha') == 2
    WorkerQueue(adapter).run()
    assert [name for name, _ in state['starts']] == ['beta', 'alpha']
    assert not state['reports']


def test_queue_read_error_does_not_break_snapshot(runtime, monkeypatch):
    adapter, _ = runtime
    queue = adapter.worker_queue()
    def unavailable():
        raise PermissionError
    monkeypatch.setattr(queue, 'read', unavailable)
    snapshot = queue.snapshot()
    assert snapshot['paused'] and snapshot['error']
    with pytest.raises(PermissionError):
        queue.run()


def test_failed_claim_leaves_job_pending_until_restart(runtime, monkeypatch):
    adapter, state = runtime
    enqueue(adapter, 'alpha')
    queue = adapter.worker_queue()
    original = queue.path.read_bytes()
    replace = os.replace
    def disk_full(src, dst):
        if Path(dst) == queue.path:
            raise OSError('disk full')
        return replace(src, dst)
    with monkeypatch.context() as patch:
        patch.setattr(os, 'replace', disk_full)
        with pytest.raises(OSError, match='disk full'):
            queue.run()
    assert not state['starts'] and queue.path.read_bytes() == original
    WorkerQueue(adapter).run()
    assert [p for p, _ in state['starts']] == ['alpha']


def test_failed_pid_write_still_waits_for_launched_worker(runtime, monkeypatch, caplog):
    adapter, state = runtime
    enqueue(adapter, 'alpha')
    enqueue(adapter, 'beta')
    queue = adapter.worker_queue()
    save = queue.save
    def fail_pid_write(data):
        if (data.get('current') or {}).get('pid') == 1000:
            raise OSError('disk full')
        save(data)
    monkeypatch.setattr(queue, 'save', fail_pid_write)
    queue.run()
    assert not state['reports']
    assert [p for p, _ in state['starts']] == ['alpha', 'beta']
    assert [item['status'] for item in queue.read()['history']] == ['finished', 'finished']
    assert 'PID' in caplog.text


@pytest.mark.parametrize('running', [True, False])
def test_error_saving_worker_control_state_after_popen_does_not_override_result(runtime, monkeypatch, running):
    adapter, state = runtime
    enqueue(adapter, 'alpha')
    enqueue(adapter, 'beta')
    launch = adapter._start_worker_profile
    result = adapter._bot_profile_root('alpha') / 'artifacts' / 'run_state.json'
    receipt = None

    def finish(pid):
        if pid == 1000:
            assert adapter.worker_queue().read()['current']['profile'] == 'alpha'
            result.write_bytes(receipt)
        state.update(running=False, pid=None)

    def fail_after_spawn(profile, **options):
        nonlocal receipt
        started = launch(profile, **options)
        if profile == 'alpha':
            if running:
                receipt = result.read_bytes()
                result.unlink()
            state.update(running=running, pid=started.pid if running else None)
            raise OSError('control state could not be saved')
        return started

    monkeypatch.setattr(adapter, '_start_worker_profile', fail_after_spawn)
    monkeypatch.setattr(WorkerQueue, 'wait_for_process', staticmethod(finish))
    WorkerQueue(adapter).run()
    assert not state['reports']
    assert [profile for profile, _ in state['starts']] == ['alpha', 'beta']
    assert [item['run_status'] for item in adapter.worker_queue().read()['history']] == ['skipped', 'skipped']


@pytest.mark.parametrize('bad', ['{broken', '{"waiting":[],"history":[],"current":{}}',
                                 '{"waiting":[{}],"history":[],"current":null}',
                                 '{"waiting":[],"history":[],"awaiting_login":{}}',
                                 '{"waiting":[],"history":[],"awaiting_login":[{}]}'])
def test_corrupt_queue_fails_closed_without_overwrite(runtime, bad):
    adapter, state = runtime
    queue = adapter.worker_queue()
    queue.path.write_text(bad)
    assert queue.snapshot()['error']
    with pytest.raises(ValueError):
        queue.run()
    assert queue.path.read_text() == bad
    assert not state['starts']


def test_second_dispatcher_cannot_start_while_first_waits(runtime, monkeypatch):
    adapter, state = runtime
    enqueue(adapter, 'alpha')
    enqueue(adapter, 'beta')
    entered = threading.Event()
    release = threading.Event()
    errors = []
    def wait(_pid):
        entered.set()
        assert release.wait(5)
        state.update(running=False, pid=None)
    monkeypatch.setattr(WorkerQueue, 'wait_for_process', staticmethod(wait))
    def run():
        try:
            WorkerQueue(adapter).run()
        except Exception as exc:
            errors.append(exc)
    thread = threading.Thread(target=run)
    thread.start()
    try:
        assert entered.wait(5)
        WorkerQueue(adapter).run()
        assert [p for p, _ in state['starts']] == ['alpha']
    finally:
        release.set()
        thread.join(5)
    assert not thread.is_alive() and not errors
    assert [p for p, _ in state['starts']] == ['alpha', 'beta']


def test_windows_runtime_child_is_waited_before_next_job(runtime, monkeypatch):
    adapter, state = runtime
    enqueue(adapter, 'alpha')
    enqueue(adapter, 'beta')
    waited = []
    def wait(pid):
        waited.append(pid)
        if len(waited) == 1:
            state['pid'] = 9999  # Launcher exits; runtime child remains.
        else:
            state.update(running=False, pid=None)
    monkeypatch.setattr(WorkerQueue, 'wait_for_process', staticmethod(wait))
    WorkerQueue(adapter).run()
    assert waited == [1000, 9999, 1001]
    assert [p for p, _ in state['starts']] == ['alpha', 'beta']


def test_idle_dispatcher_releases_lease_before_enqueue_lock(runtime, monkeypatch):
    adapter, _state = runtime
    queue = adapter.worker_queue()
    checked = []
    probes = []
    monkeypatch.setattr(adapter, 'get_worker_status', lambda: probes.append('worker') or WorkerStatus(False, None))
    monkeypatch.setattr(adapter, 'ensure_runtime_files', lambda: pytest.fail('no settings needed'))
    # Test the handoff at the exact empty-queue decision, without timing sleeps.
    original_read = queue.read
    def read():
        result = original_read()
        checked.append(True)
        return result
    monkeypatch.setattr(queue, 'read', read)
    queue.run()
    assert checked == [True]
    assert not probes
    # OS lease must be available immediately for an incoming enqueue/kick.
    with file_lock(queue.dispatch_lock, timeout=0):
        pass


@pytest.mark.parametrize('paused', [False, True])
def test_idle_snapshot_skips_profile_reads(runtime, monkeypatch, paused):
    adapter, _ = runtime
    adapter.update_control_state({'paused': paused})
    monkeypatch.setattr(adapter, '_profile_groups', lambda *_: pytest.fail('no profile labels needed'))
    snapshot = adapter.worker_queue().snapshot()
    assert snapshot['paused'] is paused and not snapshot['waiting'] and snapshot['current'] is None


def test_wait_blocks_until_real_dummy_process_exits():
    child = subprocess.Popen([sys.executable, '-c', 'import sys; sys.stdin.read()'], stdin=subprocess.PIPE)
    completed = threading.Event()
    waiter = threading.Thread(target=lambda: (WorkerQueue.wait_for_process(child.pid), completed.set()))
    waiter.start()
    try:
        assert not completed.wait(0.1)
        child.stdin.close()
        assert completed.wait(10)
    finally:
        child.wait(timeout=10)
        waiter.join(10)


def test_real_worker_launch_receives_profile_and_boot_option(runtime, monkeypatch):
    adapter, _state = runtime
    adapter.main_script_path.parent.mkdir(parents=True, exist_ok=True)
    adapter.main_script_path.write_text('# dummy; never run')
    calls = []
    monkeypatch.setattr(adapter, '_launch_python_process', lambda **kw: calls.append(kw) or WorkerStatus(running=True, pid=123))
    ProjectAdapter._start_worker_profile(adapter, 'beta', ignore_cooldown=True, boot_force=True)
    assert calls[0]['extra_args'] == ['beta', '--telegram-manual', '--startup-cooldown']
    assert adapter.get_control_state()['active_profile'] == 'alpha'


def test_dispatcher_runs_real_dummy_processes_sequentially(tmp_path):
    adapter = ProjectAdapter(tmp_path)
    adapter.ensure_runtime_files()
    adapter.profiles_path.write_text(json.dumps({key: [{'name': key, 'url': '@' + key}]
                                                for key in ['alpha', 'beta']}))
    adapter.update_control_state({'active_profile': 'alpha', 'paused': False})
    adapter.main_script_path.parent.mkdir(parents=True, exist_ok=True)
    adapter.main_script_path.write_text(
        'import sys,time\nfrom pathlib import Path\n'
        'p=Path.cwd()/"dummy_events.txt"\n'
        'with p.open("a") as f: f.write(sys.argv[1]+":start\\n")\n'
        'time.sleep(0.3)\n'
        'with p.open("a") as f: f.write(sys.argv[1]+":end\\n")\n'
        'if sys.argv[1]=="alpha": sys.exit(7)\n'
        'import json\n'
        'result=Path("profiles/beta/artifacts/run_state.json")\n'
        'result.parent.mkdir(parents=True, exist_ok=True)\n'
        'result.write_text(json.dumps(dict(profile_name="beta", status="skipped", completed_at=time.time(), '
        'run_id=sys.argv[2].split("=")[1])))\n')
    enqueue(adapter, 'alpha')
    enqueue(adapter, 'beta')
    root = ROOT
    result = subprocess.run([sys.executable, str(root / 'scripts/worker_queue_runner.py'), '--base-dir', str(tmp_path)], cwd=root,
                            env={**os.environ, 'TG_DISABLE_NOTIFICATIONS': '1', 'YARA_BASE_DIR': str(tmp_path)},
                            capture_output=True, timeout=30,
                            **adapter._windows_subprocess_kwargs(hide_window=True))
    assert result.returncode == 0, result.stderr.decode(errors='replace')
    assert (tmp_path / 'dummy_events.txt').read_text().splitlines() == [
        'alpha:start', 'alpha:end', 'beta:start', 'beta:end']
    first, second = adapter.worker_queue().read()['history']
    assert first['status'] == 'interrupted' and first['exit_code'] == 7
    assert second['status'] == 'finished' and second['run_status'] == 'skipped'
    assert first['run_id'] != second['run_id']
    assert not adapter.worker_queue().read()['waiting']
    assert not adapter.get_worker_status().running


def test_kick_is_hidden_and_does_not_leak_boot_exception(tmp_path, monkeypatch):
    adapter = ProjectAdapter(tmp_path)
    adapter.ensure_runtime_files()
    adapter.create_profile('alpha')
    monkeypatch.setenv('WORKER_FORCE_SEND_ON_BOOT', '1')
    enqueue(adapter, 'alpha')
    helper = tmp_path / 'scripts/worker_queue_runner.py'
    helper.parent.mkdir(parents=True)
    helper.touch()
    launches = []
    def launch(args, **kw):
        launches.append((args, kw))
        return psutil.Process()

    monkeypatch.setattr('yara_app.worker_queue.subprocess.Popen', launch)
    assert adapter.worker_queue().kick()
    assert adapter.worker_queue().kick()
    assert len(launches) == 1
    args, options = launches[0]
    assert args[-2:] == ['--base-dir', str(tmp_path)]
    assert 'WORKER_FORCE_SEND_ON_BOOT' not in options['env']
    assert options['stdin'] == options['stdout'] == options['stderr'] == subprocess.DEVNULL
    if os.name == 'nt':
        assert args[0].lower().endswith('pythonw.exe')
        assert options['creationflags'] & subprocess.CREATE_NO_WINDOW


def test_shared_text_change_only_invalidates_shared_jobs(runtime):
    adapter, state = runtime
    adapter.save_profile_messages('beta', 'Personal')
    enqueue(adapter, 'alpha')
    enqueue(adapter, 'beta')
    adapter.save_message_pool_text_raw('Changed')
    WorkerQueue(adapter).run()
    assert [key for key, _ in state['starts']] == ['beta']
    assert state['reports'][0][0] == 'alpha' and 'Текст' in state['reports'][0][1]


def test_stale_cancel_does_not_remove_replacement(runtime):
    adapter, _ = runtime
    queue = WorkerQueue(adapter)
    enqueue(adapter, 'alpha')
    token = cancellation_token(queue.read()['waiting'])
    queue.cancel('alpha')
    enqueue(adapter, 'alpha')
    with pytest.raises(ValueError, match='изменилась'):
        queue.cancel('alpha', expected_token=token)
    assert len(queue.read()['waiting']) == 1


def test_timeout_warns_once_and_never_starts_another_profile_in_parallel(runtime, monkeypatch, caplog):
    adapter, state = runtime
    enqueue(adapter, 'alpha')
    enqueue(adapter, 'beta')
    waits = []
    def wait(pid):
        waits.append(pid)
        if len(waits) <= 2:
            raise psutil.TimeoutExpired(7200, pid=pid)
        state.update(running=False, pid=None)
    monkeypatch.setattr(WorkerQueue, 'wait_for_process', staticmethod(wait))
    WorkerQueue(adapter).run()
    assert waits == [1000, 1000, 1000, 1001]
    assert caplog.text.count('более двух часов') == 1
    assert [key for key, _ in state['starts']] == ['alpha', 'beta']


@pytest.mark.parametrize('source', ['state', 'summary', 'history', 'deferred', 'old', 'other_profile', 'running', 'damaged', 'other_summary'])
def test_dispatcher_restart_accepts_only_its_own_terminal_result(runtime, source):
    adapter, state = runtime
    enqueue(adapter, 'alpha')
    queue = adapter.worker_queue()
    data = queue.read()
    job = data['current'] = data['waiting'].pop()
    job['run_id'] = 'a' * 32
    queue.save(data)
    artifacts = adapter._bot_profile_root('alpha') / 'artifacts'
    artifacts.mkdir(parents=True, exist_ok=True)
    receipt = {'profile_name': 'alpha', 'status': 'skipped', 'completed_at': 123, 'run_id': job['run_id']}
    if source in {'summary', 'other_summary'}:
        payload = {**receipt, 'profile_name': 'alpha' if source == 'summary' else 'beta'}
        (artifacts / 'run_summary.json').write_text(json.dumps(payload))
        receipt = {**receipt, 'status': 'running', 'completed_at': None}
    if source in {'history', 'deferred'}:
        name = 'run_history.jsonl.pending' if source == 'deferred' else 'run_history.jsonl'
        (artifacts / name).write_bytes(json.dumps({**receipt, 'event': 'run_finished'}).encode() + b'\n')
    if source in {'history', 'deferred', 'old'}:
        receipt['run_id'] = 'b' * 32
    if source == 'other_profile':
        receipt['profile_name'] = 'beta'
    if source == 'running':
        receipt['status'] = 'running'
    (artifacts / 'run_state.json').write_text('{' if source == 'damaged' else json.dumps(receipt))
    WorkerQueue(adapter).run()
    WorkerQueue(adapter).run()
    assert not state['starts']
    entry, = queue.read()['history']
    if source in {'state', 'summary', 'history', 'deferred'}:
        assert entry['status'] == 'finished' and entry['run_status'] == 'skipped'
        assert not state['reports']
    else:
        assert entry['status'] == 'interrupted'
        assert len(state['reports']) == 1


@pytest.mark.parametrize('code', [0, 7, None])
def test_exit_without_receipt_is_never_success(runtime, monkeypatch, code):
    adapter, state = runtime
    enqueue(adapter, 'alpha')
    def disappear(_pid):
        (adapter._bot_profile_root('alpha') / 'artifacts' / 'run_state.json').unlink()
        state.update(running=False, pid=None)
        return code
    monkeypatch.setattr(WorkerQueue, 'wait_for_process', staticmethod(disappear))
    WorkerQueue(adapter).run()
    entry, = adapter.worker_queue().read()['history']
    assert entry['status'] == 'interrupted' and entry.get('exit_code') == code
    assert len(state['reports']) == 1
    log = adapter.log_files()['worker_queue'].read_text(encoding='utf-8')
    assert 'Проверьте чат' in log and 'Результат указан' not in log
    if code:
        assert 'код 7' in log


@pytest.mark.parametrize('check', [False, True])
def test_interrupted_queue_has_one_consistent_result(runtime, monkeypatch, check):
    from yara_app.diagnostic_service import _attempt_details
    from yara_app.notifications import report_text
    from yara_app.run_activity import profile_activity

    adapter, state = runtime
    adapter.update_control_state({'dry_run': check})
    enqueue(adapter, 'alpha')
    artifacts = adapter._bot_profile_root('alpha') / 'artifacts'
    def crash(_pid):
        job = adapter.worker_queue().read()['current']
        partial = {'profile_name': 'alpha', 'status': 'running', 'run_id': job['run_id'],
                   'event': 'run_started', 'timestamp': job['started_at'], 'dry_run': check}
        (artifacts / 'run_state.json').write_text(json.dumps(partial))
        (artifacts / 'run_history.jsonl').write_text(json.dumps(partial))
        state.update(running=False, pid=None)
        return 9

    monkeypatch.setattr(WorkerQueue, 'wait_for_process', staticmethod(crash))
    messages = []
    def notify(_adapter, summary, **kwargs):
        messages.append(report_text(summary, **kwargs))
    monkeypatch.setattr('yara_app.worker_queue.notify_worker_result', notify)
    monkeypatch.setattr(WorkerQueue, '_report_failed', ORIGINAL_REPORT)
    WorkerQueue(adapter).run()
    WorkerQueue(adapter).run()
    row, = profile_activity(adapter, 'alpha')['runs']
    current = adapter.get_current_run_snapshot('alpha')
    assert current['run_id'] == row['run_id'] and not current['is_active']
    assert row['at'] == current['completed_at'] and row['check'] is check
    assert row['outcome'] == current['outcome']
    assert row['outcome']['code'] == ('failed' if check else 'unknown')
    assert not profile_activity(adapter, 'beta')['runs']
    assert not adapter.get_current_run_snapshot('beta')['run_id']
    message, = messages
    for text in [row['reason'], message, _attempt_details(current, current['outcome'])]:
        assert ('чат' in text.lower()) is (not check)
    # Keep the attempt after the global FIFO has rotated through 50 more entries.
    queue = adapter.worker_queue()
    data = queue.read()
    data['history'].extend([{'profile': 'beta', 'status': 'finished'}] * 50)
    queue.save(data)
    assert not queue.interrupted_runs('alpha')
    retained, = profile_activity(adapter, 'alpha')['runs']
    assert retained == row
    assert adapter.get_current_run_snapshot('alpha')['outcome'] == row['outcome']
    # A later manual attempt must supersede the interrupted job.
    newer = {'profile_name': 'alpha', 'status': 'starting', 'run_id': 'f' * 32, 'timestamp': row['at'] + 10}
    (artifacts / 'run_state.json').write_text(json.dumps(newer))
    assert adapter.get_current_run_snapshot('alpha')['run_id'] == newer['run_id']


def test_interrupted_restore_blocks_launch_before_claiming_a_waiting_job(runtime):
    from yara_app.restore_transaction import MARKER, RestorePending

    adapter, state = runtime
    enqueue(adapter, 'alpha')
    queue = WorkerQueue(adapter)
    before = queue.path.read_bytes()
    marker = adapter.control_dir / MARKER
    marker.write_bytes(b'damaged test record')
    with pytest.raises(RestorePending):
        queue.run()
    with pytest.raises(RestorePending):
        adapter.start_profile_worker('beta')
    assert not state['starts'] and not state['reports']
    assert queue.path.read_bytes() == before
    marker.unlink()
    queue.run()
    assert [profile for profile, _ in state['starts']] == ['alpha']


def test_starting_dispatcher_does_not_hide_reused_pid_or_block_later_jobs(runtime, monkeypatch):
    monkeypatch.setattr(WorkerQueue, 'kick', ORIGINAL_KICK)
    adapter, state = runtime
    queue = adapter.worker_queue()
    helper = adapter.base_dir / 'scripts/worker_queue_runner.py'
    helper.parent.mkdir(parents=True, exist_ok=True)
    helper.touch()
    calls = []

    def launch(*args, **kwargs):
        calls.append(True)
        return psutil.Process()

    monkeypatch.setattr('yara_app.worker_queue.subprocess.Popen', launch)
    enqueue(adapter, 'alpha')
    assert queue.kick()
    receipt = json.loads(queue.starting.read_text())
    receipt['created'] -= 1
    queue.starting.write_text(json.dumps(receipt))
    assert queue.kick() and len(calls) == 2
    enqueue(adapter, 'beta')
    assert queue.kick() and len(calls) == 2
    queue.run()
    assert not queue.starting.exists()
    assert len(state['starts']) == 2
    enqueue(adapter, 'gamma')
    assert queue.kick() and len(calls) == 3


def test_finishing_worker_can_resume_while_stop_all_waits_for_exit(runtime, monkeypatch):
    adapter, _ = runtime
    queue = adapter.worker_queue()
    monkeypatch.setattr(WorkerQueue, 'kick', ORIGINAL_KICK)
    # stop_all cancels pending requests, then waits for the worker while
    # holding worker_launch. A queued worker may still have a current entry.
    enqueue(adapter, 'alpha')
    data = queue.read()
    data['current'] = data['waiting'].pop()
    queue.save(data)
    with ThreadPoolExecutor(max_workers=1) as pool, file_lock(queue.launch_lock), file_lock(queue.dispatch_lock):
        assert pool.submit(adapter.resume_worker_queue).result(timeout=1)


@pytest.mark.parametrize('reset', [True, False])
@pytest.mark.parametrize('failure', ['unreadable', 'cannot_start', 'locked'])
def test_failed_resume_preserves_pause_and_stop_flags(runtime, monkeypatch, failure, reset):
    adapter, state = runtime
    enqueue(adapter, 'alpha')
    queue = adapter.worker_queue()
    adapter.update_control_state({'paused': True, 'stop_requested': reset})
    if failure == 'unreadable':
        queue.path.write_text('broken', encoding='utf8')
        monkeypatch.setattr(WorkerQueue, 'kick', ORIGINAL_KICK)
    elif failure == 'locked':
        def locked():
            raise PermissionError('private-path')
        monkeypatch.setattr(adapter, 'resume_worker_queue', locked)
    else:
        monkeypatch.setattr(adapter, 'resume_worker_queue', lambda: False)
    before = queue.path.read_bytes()
    with pytest.raises(ValueError, match='очеред'):
        if reset:
            adapter.reset_runtime_flags()
        else:
            adapter.set_paused(False)
    control = adapter.get_control_state()
    assert control['paused'] and control['stop_requested'] == reset
    assert not state['starts'] and before == queue.path.read_bytes()


@pytest.mark.parametrize('action', ['resume', 'reset', 'restart_all'])
def test_resume_and_restart_do_not_touch_replacement_jobs(runtime, monkeypatch, action):
    adapter, _ = runtime
    queue = adapter.worker_queue()
    enqueue(adapter, 'beta')
    shown = queue.snapshot()
    queue.cancel('beta')
    enqueue(adapter, 'beta')
    before = queue.path.read_bytes()
    monkeypatch.setattr(adapter, 'stop_all', lambda: pytest.fail('must not cancel new jobs'))
    monkeypatch.setattr(adapter, 'resume_worker_queue', lambda: pytest.fail('must not resume new jobs'))
    if action == 'restart_all':
        with pytest.raises(ValueError, match='очереди'):
            adapter.restart_all(expected={'cancel_token': shown['cancel_token']})
    else:
        adapter.set_paused(True)
        with pytest.raises(ValueError, match='очереди'):
            if action == 'resume':
                adapter.set_paused(False, expected_token=shown['resume_token'])
            else:
                adapter.reset_runtime_flags(expected_token=shown['resume_token'])
        assert adapter.get_control_state()['paused']
    assert queue.path.read_bytes() == before


def test_interrupted_notification_matches_receipts_without_exporting_private_fields(runtime, monkeypatch):
    import time

    from yara_app.notifications import report_text
    from yara_app.run_activity import profile_activity

    adapter, _state = runtime
    enqueue(adapter, 'alpha')
    queue = adapter.worker_queue()
    data = queue.read()
    job = data['current'] = data['waiting'].pop()
    job.update(run_id='a' * 32, started_at=time.time() - 3, dry_run=False)
    queue.save(data)
    root = adapter._bot_profile_root('alpha') / 'artifacts'
    root.mkdir(exist_ok=True, parents=True)
    records = [{'event': 'run_started', 'total_targets': 2},
               {'event': 'target_result', 'target': 'private-name', 'success': True,
                'confirmation': 'server_ack', 'screenshot_path': 'private-image'},
               {'event': 'target_result', 'run_id': 'b' * 32, 'success': True, 'confirmation': 'server_ack'}]
    (root / 'run_history.jsonl').write_text(''.join(
        json.dumps({'run_id': job['run_id'], 'profile_name': 'alpha', **row}) + '\n' for row in records))
    messages = []

    def notify(_adapter, summary, **kwargs):
        assert 'private-' not in str(summary)
        messages.append(report_text(summary, **kwargs))

    monkeypatch.setattr('yara_app.worker_queue.notify_worker_result', notify)
    monkeypatch.setattr(WorkerQueue, '_report_failed', ORIGINAL_REPORT)
    queue.run()
    queue.run()
    row, = profile_activity(adapter, 'alpha')['runs']
    assert row['outcome']['confirmed_count'] == 1 and row['outcome']['code'] == 'unknown'
    message, = messages
    assert 'Подтверждено TikTok: 1 из 2' in message and 'Проверьте чат' in message
    assert time.strftime('%d.%m.%Y %H:%M:%S', time.localtime(row['at'])) in message
