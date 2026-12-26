from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime

import pytest

from scripts import start_worker_once as starter
from tests import ROOT
from yara_app.project_adapter import ProjectAdapter, WorkerStatus
from yara_app.telegram_setup import TelegramSetup
from yara_app.ttbot.models import safe_name_key


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    control = tmp_path / 'control'
    control.mkdir()
    (control / 'profiles.json').write_text(json.dumps({'alpha': [{'name': 'target', 'url': '@target'}]}))
    state = {'active_profile': 'alpha', 'cooldown_hours': 12}
    (control / 'control_state.json').write_text(json.dumps(state))
    adapter = ProjectAdapter(tmp_path)
    starts = []
    updates = []
    monkeypatch.setattr(adapter, 'get_worker_status', lambda: WorkerStatus(running=False, pid=None))
    monkeypatch.setattr(adapter, 'start_profile_worker', lambda key: starts.append(key == 'alpha') or WorkerStatus(running=True, pid=123))
    monkeypatch.setattr(adapter.scheduler, 'status_cached', lambda **_kwargs: {
        'repeat_task_installed': True, 'enabled': True, 'every_12_hours': True,
        'next_run_time': '2026-10-24 12:54:16',
    })
    monkeypatch.setattr(adapter, '_run_powershell_command', updates.append)
    monkeypatch.setattr(starter, 'ProjectAdapter', lambda *_a: adapter)
    monkeypatch.setattr(sys, 'argv', ['start_worker_once.py'])
    monkeypatch.setenv('WORKER_COOLDOWN_GRACE_SECONDS', '0')
    return adapter, starts, updates


def test_manual_send_aligns_next_run_with_cooldown(runtime, monkeypatch):
    adapter, starts, updates = runtime
    last_send = time.mktime(time.strptime('2026-10-23 19:48:14', '%Y-%m-%d %H:%M:%S'))
    state_dir = adapter._get_profile_state_dir()
    state_dir.mkdir(parents=True)
    (state_dir / f'last_send_{safe_name_key("target")}.txt').write_text(str(last_send))
    # The old fixed 00:54 tick skipped, and re-registering the task was denied.
    now = [last_send + 5 * 3600 + 6 * 60]
    monkeypatch.setattr(starter.time, 'time', lambda: now[0])
    monkeypatch.setattr(starter, 'configure_boot_force_environment', lambda *_a, **_k: pytest.fail('normal tick must not bypass cooldown'))
    assert starter.main() == 0
    assert starts == []
    assert len(updates) == 1
    assert '2026-10-24 07:48:14' in updates[0]
    assert 'Set-ScheduledTask' in updates[0]
    assert "Get-ScheduledTask -TaskPath '\\'" in updates[0]
    assert "Set-ScheduledTask -TaskPath '\\'" in updates[0]
    assert '-Action' not in updates[0] and '-Principal' not in updates[0]
    assert 'PT5M' not in updates[0]
    # The adjusted one-shot boundary starts the worker when the target is due.
    now[0] = last_send + 12 * 3600 + 46
    assert starter.main() == 0
    assert starts == [True]
    # A duplicate task launch after sending must not send again.
    (state_dir / f'last_send_{safe_name_key("target")}.txt').write_text(str(now[0]))
    now[0] += 300
    assert starter.main() == 0
    assert starts == [True]


@pytest.mark.parametrize('blocker', ['paused', 'stop_requested', 'session_import_required', 'auth_backoff', 'session_import_running'])
def test_recovery_tick_honours_local_blockers_without_starting_browser(runtime, blocker):
    adapter, starts, updates = runtime
    state_dir = adapter._get_profile_state_dir()
    state_dir.mkdir(parents=True)
    if blocker in ('paused', 'stop_requested'):
        adapter.update_control_state({blocker: True})
    elif blocker == 'session_import_required':
        (state_dir / 'session_import_required.json').write_text('{}')
    elif blocker == 'auth_backoff':
        (state_dir / 'auth_backoff.json').write_text(json.dumps({'until': time.time() + 600}))
    else:
        browser = adapter._bot_profile_root() / 'browser'
        browser.mkdir()
        (browser / '.session_import.lock').touch()
    assert starter.main() == 0
    assert starts == []
    assert updates == []


def test_overdue_after_sleep_can_start_and_active_worker_is_not_duplicated(runtime, monkeypatch):
    adapter, starts, _updates = runtime
    state_dir = adapter._get_profile_state_dir()
    state_dir.mkdir(parents=True)
    (state_dir / f'last_send_{safe_name_key("target")}.txt').write_text(str(time.time() - 24 * 3600))
    monkeypatch.setattr(adapter, 'get_worker_status', lambda: WorkerStatus(running=True, pid=123))
    assert starter.main() == 0
    assert starts == []
    monkeypatch.setattr(adapter, 'get_worker_status', lambda: WorkerStatus(running=False, pid=None))
    assert starter.main() == 0
    assert starts == [True]


def test_schedule_submits_active_profile_when_another_is_busy(runtime, monkeypatch):
    adapter, starts, _updates = runtime
    monkeypatch.setattr(adapter, 'get_worker_status', lambda: WorkerStatus(running=True, pid=123))
    monkeypatch.setattr(adapter, '_running_worker_profile', lambda _s: 'different_profile')
    assert starter.main() == 0
    assert starts == [True]  # start_profile_worker handles persistence and FIFO.


def test_schedule_does_not_launch_duplicate_recipients(runtime, monkeypatch):
    adapter, starts, updates = runtime
    adapter.profiles_path.write_text(json.dumps({'alpha': [
        {'name': 'demo', 'url': '@first'}, {'name': 'other', 'url': 'https://www.tiktok.com/@First'},
    ]}))
    notices = []
    monkeypatch.setattr(starter, 'notify_worker_result', lambda *args, **kw: notices.append(kw['reason']))
    assert starter.main() == 0
    assert not starts and not updates
    assert notices == ['duplicate_targets']


def test_failed_time_adjustment_returns_failure_instead_of_success(runtime, monkeypatch):
    adapter, starts, _updates = runtime
    state_dir = adapter._get_profile_state_dir()
    state_dir.mkdir(parents=True)
    (state_dir / f'last_send_{safe_name_key("target")}.txt').write_text(str(time.time()))
    def denied():
        raise RuntimeError('Access is denied')
    monkeypatch.setattr(adapter.scheduler, 'reanchor_from_queue', denied)
    assert starter.main() == 3
    assert starts == []


@pytest.mark.parametrize('fault', ['missing_runner', 'access_denied'])
def test_queue_recovery_error_is_visible_and_keeps_cooldown_schedule(runtime, monkeypatch, capsys, fault):
    adapter, starts, updates = runtime
    monkeypatch.setattr(adapter, 'queue_snapshot', lambda key: {
        'target_count': 1, 'ready_count': 0, 'cooldown_count': 1, 'next_send_in_s': 600,
    })
    def resume():
        if fault == 'access_denied':
            raise PermissionError('private path')
        return False
    monkeypatch.setattr(adapter, 'resume_worker_queue', resume)
    monkeypatch.setattr(adapter.scheduler, 'reanchor_from_queue', lambda: updates.append(True) or {})
    assert starter.start_scheduled(adapter, adapter.get_control_state()) == 3
    stderr = capsys.readouterr().err
    assert 'queue_resume_failed' in stderr and 'private path' not in stderr
    assert not starts and updates == [True]


def test_offline_notice_does_not_prevent_queue_resume_after_sleep(runtime, monkeypatch):
    adapter, starts, updates = runtime
    events = []
    monkeypatch.delenv('TG_DISABLE_NOTIFICATIONS', raising=False)
    monkeypatch.setattr(TelegramSetup, '_read', lambda _: {'token': 'test', 'admin_chat_ids': [1]})
    def offline(_setup, method, _payload, token):
        events.append(method)
        raise ConnectionError
    monkeypatch.setattr(TelegramSetup, '_call', offline)
    monkeypatch.setattr(adapter, 'resume_worker_queue', lambda: events.append('resume') or True)
    monkeypatch.setattr(adapter, 'queue_snapshot', lambda _: {
        'target_count': 1, 'ready_count': 0, 'unconfirmed_count': 1,
    })
    assert starter.start_scheduled(adapter, adapter.get_control_state()) == 0
    assert events == ['sendMessage', 'resume']
    assert not starts and not updates


@pytest.mark.skipif(os.name != 'nt', reason='Windows Task Scheduler trigger definitions')
def test_registration_builds_only_12_hour_trigger_without_registering_tasks(tmp_path):
    root = ROOT
    captured = tmp_path / 'definition.json'
    script = tmp_path / 'inspect.ps1'
    script.write_text(r'''
$ErrorActionPreference = 'Stop'
Import-Module ScheduledTasks
function Unregister-ScheduledTask { throw 'Unexpected removal' }
function Register-ScheduledTask {
    param($TaskName, $Action, $Trigger, $Settings, $Principal, $Description, [switch]$Force)
    @{
        intervals = @($Trigger | ForEach-Object { $_.Repetition.Interval })
        starts = @($Trigger | ForEach-Object { $_.StartBoundary })
        catch_up = $Settings.StartWhenAvailable
        wake = $Settings.WakeToRun
        execute = $Action.Execute
        arguments = $Action.Arguments
    } | ConvertTo-Json | Set-Content -LiteralPath $env:HEART_TEST_CAPTURE -Encoding UTF8
}
function Get-ScheduledTask {
    param($TaskName, $TaskPath)
    if ($TaskPath -ne '\') { throw 'Query included other task folders' }
    return $null
}
& $env:HEART_TEST_REGISTER -TaskName 'Heart isolated test' -AtStartup false -Every12Hours true -FirstRunAt '2030-01-01 12:00:00'
''', encoding='utf-8')
    result = subprocess.run(
        ['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', str(script)],
        env={**os.environ, 'HEART_TEST_CAPTURE': str(captured), 'HEART_TEST_REGISTER': str(root / 'scripts/windows/register_worker_schedule.ps1')},
        capture_output=True, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    assert result.returncode == 0, result.stderr.decode(errors='replace')
    definition = json.loads(captured.read_text(encoding='utf-8-sig'))
    assert definition['intervals'] == ['PT12H']
    expected_start = time.mktime(time.strptime('2030-01-01 12:00:00', '%Y-%m-%d %H:%M:%S'))
    assert all(datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp() == expected_start for value in definition['starts'])
    assert definition['catch_up'] is True
    assert definition['wake'] is False
    assert definition['execute'] == 'wscript.exe'


@pytest.mark.skipif(os.name != 'nt', reason='Windows launcher')
def test_unregistration_never_touches_same_name_in_another_folder(tmp_path):
    windows = ROOT / 'scripts/windows'
    script = tmp_path / 'mock-scheduler.ps1'
    script.write_text(r'''
$ErrorActionPreference = 'Stop'
function Get-ScheduledTask {
    param($TaskName, $TaskPath)
    if ($TaskPath -ne '\') { throw 'Query included other task folders' }
    return $true
}
function Unregister-ScheduledTask {
    param($TaskName, $TaskPath, [switch]$Confirm)
    if ($TaskPath -ne '\') { throw 'Removal included other task folders' }
    Write-Output "mock-remove $TaskName"
}
& $env:HEART_TEST_UNREGISTER -TaskName 'Example'
''', encoding='utf8')
    result = subprocess.run(
        ['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', str(script)],
        env={**os.environ, 'HEART_TEST_UNREGISTER': str(windows / 'unregister_worker_schedule.ps1')},
        capture_output=True, timeout=15, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    assert result.returncode == 0, result.stderr.decode(errors='replace')
    assert result.stdout.count(b'mock-remove Example') == 2


@pytest.mark.skipif(os.name != 'nt', reason='Windows launcher')
def test_launcher_does_not_reschedule_or_override_user_settings(tmp_path):
    windows = tmp_path / 'scripts/windows'
    windows.mkdir(parents=True)
    root = ROOT
    shutil.copy2(root / 'scripts/windows/start_worker.ps1', windows)
    (tmp_path / 'scripts/start_worker_once.py').write_text(
        f"import sys\nfrom pathlib import Path\nsys.path.insert(0, {str(root)!r})\n"
        "from scripts import start_worker_once as starter\n"
        "starter.PROJECT_ROOT = Path.cwd()\n"
        "starter.ProjectAdapter.get_control_state = lambda self: {'active_profile': 'alpha', 'paused': True}\n"
        "starter.ProjectAdapter.get_worker_status = lambda self: starter_status\n"
        "from yara_app.project_adapter import WorkerStatus\n"
        "starter_status = WorkerStatus(running=False, pid=None)\n"
        "print('private output')\n"
        "raise SystemExit(starter.main())\n", encoding='utf-8',
    )
    (windows / 'register_worker_schedule.ps1').write_text('throw "must not re-register tasks"')
    result = subprocess.run(
        ['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', str(windows / 'start_worker.ps1')],
        env={**os.environ, 'YARA_PYTHON': sys.executable},
        capture_output=True, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    assert result.returncode == 0
    log = (tmp_path / 'logs/worker_scheduler.log').read_text(encoding='utf-8')
    assert len(log.splitlines()) == 1
    assert '[INFO] По расписанию · alpha · Отправка · Пропуск.' in log
    assert all(value not in log for value in ('[starter]', 'private output', sys.executable, 'pid='))


@pytest.mark.skipif(os.name != 'nt', reason='Native Windows Task Scheduler')
def test_native_task_registration_and_hidden_launch_without_tiktok(tmp_path):
    windows = tmp_path / 'scripts/windows'
    windows.mkdir(parents=True)
    root = ROOT
    shutil.copy2(root / 'scripts/windows/register_worker_schedule.ps1', windows)
    (windows / 'start_worker.vbs').write_text(
        'Set fso = CreateObject("Scripting.FileSystemObject")\n'
        'Set output = fso.CreateTextFile(fso.BuildPath(fso.GetParentFolderName(WScript.ScriptFullName), "ran.txt"), True)\n'
        'output.WriteLine "no_browser_no_messages"\noutput.Close\n', encoding='utf-8',
    )
    name = f'Heart isolated {uuid.uuid4().hex}'
    env = {**os.environ, 'HEART_TEST_REGISTER': str(windows / 'register_worker_schedule.ps1'), 'HEART_TEST_TASK': name}
    command = '''
$ErrorActionPreference = 'Stop'
try {
    & $env:HEART_TEST_REGISTER -TaskName $env:HEART_TEST_TASK -AtStartup false -Every12Hours true -FirstRunAt '2030-01-01 12:00:00'
    $task = Get-ScheduledTask -TaskName $env:HEART_TEST_TASK
    if (@($task.Triggers).Count -ne 1 -or $task.Triggers[0].Repetition.Interval -ne 'PT12H') { throw 'Unexpected trigger' }
    $task.Triggers[0].StartBoundary = '2030-01-02T12:00:00'
    Set-ScheduledTask -TaskName $env:HEART_TEST_TASK -Trigger $task.Triggers -ErrorAction Stop | Out-Null
    Start-ScheduledTask -TaskName $env:HEART_TEST_TASK
    for ($index = 0; $index -lt 40; $index++) {
        Start-Sleep -Milliseconds 250
        $info = Get-ScheduledTaskInfo -TaskName $env:HEART_TEST_TASK
        if ($info.LastRunTime.Year -gt 2020 -and (Get-ScheduledTask -TaskName $env:HEART_TEST_TASK).State -ne 'Running') { break }
    }
    if ($info.LastTaskResult -ne 0) { throw "Task result: $($info.LastTaskResult)" }
}
finally {
    $task = Get-ScheduledTask -TaskName $env:HEART_TEST_TASK -ErrorAction SilentlyContinue
    if ($task) { Unregister-ScheduledTask -TaskName $env:HEART_TEST_TASK -Confirm:$false }
}
'''
    result = subprocess.run(
        ['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-Command', command],
        env=env, capture_output=True, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    assert result.returncode == 0, result.stderr.decode(errors='replace')
    assert (windows / 'ran.txt').read_text().strip() == 'no_browser_no_messages'


@pytest.mark.parametrize('change', [
    'profile', 'profile_back', 'pause', 'stop_all', 'dry_run', 'disable_schedule', 'disable_repeat',
])
def test_scheduled_wait_is_cancelled_by_user_changes(runtime, monkeypatch, change):
    adapter, starts, updates = runtime
    def during_wait(queue, *, record):
        if change == 'stop_all':
            monkeypatch.setattr(adapter, 'stop_worker', lambda: WorkerStatus(False, None))
            monkeypatch.setattr(adapter, 'stop_telegram_bot', lambda: WorkerStatus(False, None))
            adapter.stop_all()
        elif change in ('profile', 'profile_back'):
            adapter.create_profile('beta')
            adapter.set_active_profile_key('beta')
            if change == 'profile_back':
                adapter.set_active_profile_key('alpha')
        elif change in ('disable_schedule', 'disable_repeat'):
            monkeypatch.setattr(adapter, '_run_powershell_script', lambda *_args: None)
            monkeypatch.setattr(adapter.scheduler, 'status', lambda: {})
            if change == 'disable_schedule':
                adapter.unregister_worker_schedule()
            else:
                adapter.register_worker_schedule(every_12_hours=False)
        else:
            field = 'paused' if change == 'pause' else 'dry_run'
            adapter.update_control_state({field: not adapter.get_control_state().get(field)})
        return True
    monkeypatch.setattr(starter, 'wait_for_near_cooldown', during_wait)
    assert starter.main() == 0
    assert starts == [] and updates == []
    if change in ('stop_all', 'profile_back'):
        monkeypatch.setattr(starter, 'wait_for_near_cooldown', lambda q, **_: False)
        assert starter.main() == 0
        assert starts == [True]


def test_reselecting_same_profile_keeps_scheduled_wait(runtime, monkeypatch):
    adapter, starts, _updates = runtime

    def during_wait(queue, *, record):
        adapter.set_active_profile_key('alpha')
        return True

    monkeypatch.setattr(starter, 'wait_for_near_cooldown', during_wait)
    assert starter.main() == 0
    assert starts == [True]


@pytest.mark.parametrize('bad_marker', ['{', '[]', '{}', 'unwritable'])
def test_boot_requires_reliable_marker(runtime, monkeypatch, bad_marker):
    adapter, _starts, _updates = runtime
    monkeypatch.setattr(starter, 'system_uptime_seconds', lambda: 60)
    monkeypatch.delenv('WORKER_FORCE_SEND_ON_BOOT', raising=False)
    marker = starter.boot_force_marker_path(adapter)
    if bad_marker == 'unwritable':
        marker.parent.touch()  # A file blocks creation of the state directory.
    else:
        marker.parent.mkdir(parents=True)
        marker.write_text(bad_marker)
    assert not starter.configure_boot_force_environment(adapter, force=True)
    assert 'WORKER_FORCE_SEND_ON_BOOT' not in os.environ
    if bad_marker != 'unwritable':
        assert marker.read_text() == bad_marker


def test_boot_exception_is_not_reused_by_later_ticks(runtime, monkeypatch):
    adapter, starts, _updates = runtime
    monkeypatch.setattr(starter, 'system_uptime_seconds', lambda: 120)
    monkeypatch.setenv('WORKER_FORCE_SEND_ON_BOOT', '1')
    monkeypatch.setattr(adapter, 'start_profile_worker', lambda key: starts.append(
        os.environ.get('WORKER_FORCE_SEND_ON_BOOT')) or WorkerStatus(running=True, pid=123))
    for args in ([], ['--boot-force'], ['--boot-force'], []):
        monkeypatch.setattr(sys, 'argv', ['start_worker_once.py', *args])
        assert starter.main() == 0
    assert starts == [None, '1', None, None]


@pytest.mark.parametrize(('sent_after_boot', 'has_ready', 'expected'), [
    (-300, False, ['1']),
    (0, False, []),
    (30, False, []),
    (30, True, [None]),
])
def test_delayed_logon_does_not_repeat_a_catchup_send(runtime, monkeypatch, sent_after_boot, has_ready, expected):
    adapter, starts, _updates = runtime
    boot = 1_800_000_000
    # A missed repeat can run before the sign-in task, even far enough
    # apart that the short per-target delivery guard has already expired.
    monkeypatch.setattr(starter.time, 'time', lambda: boot + 600.7)
    monkeypatch.setattr(starter, 'system_uptime_seconds', lambda: 600)
    monkeypatch.delenv('WORKER_FORCE_SEND_ON_BOOT', raising=False)
    targets = [{'name': 'old', 'url': '@old'}, {'name': 'target', 'url': '@target'}]
    if has_ready:
        targets.append({'name': 'ready', 'url': '@ready'})
    adapter.profiles_path.write_text(json.dumps({'alpha': targets}))
    state_dir = adapter._get_profile_state_dir()
    state_dir.mkdir(parents=True, exist_ok=True)
    for name, sent in [('old', boot - 600), ('target', boot + sent_after_boot)]:
        (state_dir / f'last_send_{safe_name_key(name)}.txt').write_text(str(sent))
    monkeypatch.setattr(adapter, 'start_profile_worker', lambda key: starts.append(
        os.environ.get('WORKER_FORCE_SEND_ON_BOOT')) or WorkerStatus(running=True, pid=123))
    monkeypatch.setattr(adapter, 'resume_worker_queue', lambda: True)
    monkeypatch.setattr(adapter.scheduler, 'reanchor_from_queue', lambda: {})
    assert adapter.queue_snapshot()['ready_count'] == int(has_ready)
    assert starter.start_scheduled(adapter, adapter.get_control_state(), boot_request=True) == 0
    assert starts == expected


@pytest.mark.parametrize('boot', [True, False])
@pytest.mark.parametrize('outcome', ['finished', 'running', 'unconfirmed'])
def test_schedule_rechecks_recovered_worker_at_launch_lock(runtime, monkeypatch, outcome, boot):
    adapter, starts, _ = runtime
    events, resumes = [], []
    monkeypatch.setattr(starter, 'system_uptime_seconds', lambda: 600)
    monkeypatch.delenv('WORKER_FORCE_SEND_ON_BOOT', raising=False)
    monkeypatch.setattr(adapter, 'resume_worker_queue', lambda: resumes.append(True))
    monkeypatch.setattr(adapter.scheduler, 'reanchor_from_queue', lambda: {})
    monkeypatch.setattr(adapter, '_running_worker_profile', lambda _status: 'alpha')
    monkeypatch.setattr(starter, 'notify_worker_result', lambda *_args, **_kw: None)
    real_lock = starter.file_lock
    raced = False

    @contextmanager
    def launch_lock(path):
        nonlocal raced
        if path.name == 'worker_launch' and not raced:
            # The recovered queue won the lock after our initial snapshot.
            raced = True
            if outcome == 'running':
                monkeypatch.setattr(adapter, 'get_worker_status', lambda: WorkerStatus(running=True, pid=456))
            elif outcome == 'unconfirmed':
                guard = adapter._get_profile_state_dir() / 'target_send_guards' / f'{safe_name_key("target")}.json'
                guard.parent.mkdir(parents=True, exist_ok=True)
                guard.write_text(json.dumps({'status': 'unconfirmed'}))
            else:
                folder = adapter._get_profile_state_dir()
                folder.mkdir(parents=True, exist_ok=True)
                (folder / f'last_send_{safe_name_key("target")}.txt').write_text(str(time.time() - 180))
        with real_lock(path):
            yield

    monkeypatch.setattr(starter, 'file_lock', launch_lock)
    assert starter.start_scheduled(adapter, adapter.get_control_state(), boot_request=boot,
                                   record=lambda event, **_: events.append(event)) == 0
    assert raced and not starts and resumes == [True]
    expected = {'running': 'skip_worker_running', 'finished': 'skip_all_cooldown',
                'unconfirmed': 'skip_delivery_unconfirmed'}
    assert expected[outcome] in events
    assert 'worker_started' not in events and 'WORKER_FORCE_SEND_ON_BOOT' not in os.environ


@pytest.mark.parametrize('wait', ['interval', 'session', 'launch_lock'])
@pytest.mark.parametrize('change', ['same_profile', 'other_profile', 'restored_timestamp'])
def test_finished_run_during_restart_supersedes_only_the_same_pending_tick(runtime, monkeypatch, wait, change):
    adapter, starts, updates = runtime
    initial_time = 1_800_000_000.0
    clock = [initial_time]
    monkeypatch.setattr(starter.time, 'time', lambda: clock[0])
    monkeypatch.setattr(starter, 'system_uptime_seconds', lambda: 60)
    monkeypatch.setenv('WORKER_FORCE_SEND_ON_BOOT', '0')
    monkeypatch.setattr(starter, 'notify_worker_result', lambda *a, **kw: pytest.fail('unexpected report'))
    monkeypatch.setattr(adapter, 'resume_worker_queue', lambda: True)
    adapter.create_profile('beta')
    adapter.update_control_state({'last_run_profile': 'alpha', 'last_run_started_at': clock[0] - 60})
    original = adapter.get_control_state()
    events = []

    def finish_another_run(seconds):
        clock[0] += seconds
        # A restarted application finished the recovered job without a delivery.
        # The worker clears its PID on exit and keeps the launch timestamp.
        reopened = ProjectAdapter(adapter.base_dir)
        stamp = initial_time - 30 if change == 'restored_timestamp' else clock[0] - 1
        reopened.update_control_state({'last_run_profile': 'beta' if change == 'other_profile' else 'alpha',
                                       'last_run_pid': None, 'last_run_started_at': stamp})

    if wait == 'interval':
        stamp = adapter._iter_target_state_paths('target', 'alpha')['last_send'][0]
        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.write_text(str(clock[0] - 12 * 3600 + 5))
        monkeypatch.setenv('WORKER_COOLDOWN_GRACE_SECONDS', '10')
        recheck = starter.wait_for_near_cooldown
        monkeypatch.setattr(starter, 'wait_for_near_cooldown',
                            lambda *a, **kw: recheck(*a, **kw, sleep=finish_another_run))
    elif wait == 'session':
        root = adapter._bot_profile_root('alpha')
        root.mkdir(parents=True, exist_ok=True)
        (root / 'browser.heart-vault').touch()

        class SimulatedProtection:
            path = adapter.control_dir

            def key(self):
                if clock[0] == initial_time:
                    raise starter.ProtectionError('starting')

        monkeypatch.setattr(starter, 'ProfileProtection', lambda _: SimulatedProtection())
        monkeypatch.setattr(starter.time, 'sleep', finish_another_run)
    else:
        lock = starter.file_lock

        @contextmanager
        def delayed_lock(path):
            if path.name == 'worker_launch' and clock[0] == initial_time:
                finish_another_run(3)
            with lock(path):
                yield

        monkeypatch.setattr(starter, 'file_lock', delayed_lock)

    assert starter.start_scheduled(adapter, original, boot_request=wait == 'session',
                                   record=lambda event, **_: events.append(event)) == 0
    assert clock[0] > initial_time and not updates
    if change == 'same_profile':
        assert not starts and events[-1] == 'skip_newer_run'
        assert not starter.boot_force_marker_path(adapter).exists()
        assert starter.start_scheduled(adapter, adapter.get_control_state()) == 0
    else:
        assert events[-1] == 'worker_started'
    assert starts == [True]


@pytest.mark.parametrize(('flag', 'reason'), [
    ('paused', 'общая пауза'), ('stop_requested', 'остановка'), ('recovered', 'прежние настройки не найдены'),
])
def test_final_launch_check_reports_actual_control_flag(runtime, monkeypatch, flag, reason):
    adapter, starts, updates = runtime
    original_lock = starter.file_lock

    @contextmanager
    def launch_lock(path):
        if path.name == 'worker_launch':
            if flag == 'recovered':
                adapter.control_state_path.unlink()
                ProjectAdapter(adapter.base_dir).ensure_runtime_files()
            else:
                ProjectAdapter(adapter.base_dir).update_control_state({flag: True})
        with original_lock(path):
            yield

    monkeypatch.setattr(starter, 'file_lock', launch_lock)
    assert starter.main() == 0
    assert not starts and not updates
    line, = (adapter.common_logs_dir / 'worker_scheduler.log').read_text('utf8').splitlines()
    assert reason in line.lower()


def test_stop_all_cancels_only_existing_tick_and_next_schedule_runs(runtime, monkeypatch):
    adapter, starts, _updates = runtime
    monkeypatch.setattr(adapter, 'stop_worker', lambda: WorkerStatus(False, None))
    monkeypatch.setattr(adapter, 'stop_telegram_bot', lambda: WorkerStatus(False, None))
    old_tick = adapter.get_control_state()
    adapter.stop_all()
    assert starter.start_scheduled(adapter, old_tick) == 0
    assert not starts
    assert starter.start_scheduled(adapter, adapter.get_control_state()) == 0
    assert starts == [True]


def test_boot_id_does_not_change_with_rounding_at_minute_boundary(runtime, monkeypatch):
    adapter, _starts, _updates = runtime
    monkeypatch.delenv('WORKER_FORCE_SEND_ON_BOOT', raising=False)
    monkeypatch.setattr(starter, 'system_uptime_seconds', lambda: 120)
    monkeypatch.setattr(starter.time, 'time', lambda: 179.9)
    assert starter.configure_boot_force_environment(adapter, force=True)
    monkeypatch.setattr(starter.time, 'time', lambda: 180.1)
    assert not starter.configure_boot_force_environment(adapter, force=True)


def test_concurrent_boot_requests_share_one_exception(tmp_path):
    marker = tmp_path / 'state' / starter.BOOT_FORCE_MARKER_NAME
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: starter.claim_boot_force(marker, '123', 120), range(4)))
    assert results.count(True) == 1
    assert json.loads(marker.read_text())['boot_session_id'] == '123'


@pytest.mark.skipif(os.name != 'nt', reason='Windows uptime')
def test_windows_uptime_handles_more_than_49_days(monkeypatch):
    import ctypes

    def ticks():
        return ticks.restype(60 * 86400 * 1000).value

    ticks.restype = ctypes.c_int
    monkeypatch.setattr(ctypes.windll.kernel32, 'GetTickCount64', ticks)
    assert starter.system_uptime_seconds() == 60 * 86400


@pytest.mark.parametrize('boot', [True, False])
def test_unconfirmed_only_skips_wait_and_boot_exception(runtime, monkeypatch, boot):
    adapter, starts, updates = runtime
    notices = []
    resumes = []
    monkeypatch.setattr(adapter, 'queue_snapshot', lambda key: {
        'target_count': 1, 'ready_count': 0, 'cooldown_count': 0, 'unconfirmed_count': 1,
    })
    monkeypatch.setattr(starter, 'notify_worker_result', lambda *args, **kw: notices.append(kw['reason']))
    monkeypatch.setattr(adapter, 'resume_worker_queue', lambda: resumes.append(True))
    monkeypatch.setattr(starter, 'wait_for_near_cooldown', lambda *_: pytest.fail('nothing to wait for'))
    monkeypatch.setattr(starter, 'configure_boot_force_environment', lambda *_a, **_kw: pytest.fail('no eligible target'))
    assert starter.start_scheduled(adapter, adapter.get_control_state(), boot_request=boot) == 0
    assert notices == ['previous_unconfirmed'] and resumes == [True]
    assert not starts and not updates


def test_mixed_unconfirmed_and_cooldown_resumes_queue_once(runtime, monkeypatch):
    adapter, starts, _updates = runtime
    resumes = []
    monkeypatch.setattr(adapter, 'queue_snapshot', lambda key: {
        'target_count': 2, 'ready_count': 0, 'cooldown_count': 1, 'unconfirmed_count': 1, 'next_send_in_s': 300,
    })
    monkeypatch.setattr(adapter, 'resume_worker_queue', lambda: resumes.append(True))
    monkeypatch.setattr(adapter.scheduler, 'reanchor_from_queue', lambda: {})
    assert starter.main() == 0
    assert not starts and resumes == [True]

@pytest.mark.parametrize(('exit_code', 'option', 'expected'), [
    (1, [], '[ERROR] Запуск прерван'),
    (0, ['-SelfTest'], '[INFO] Самотест запуска пройден'),
    (2, ['-SelfTest'], '[WARNING] Самотест не пройден'),
])
@pytest.mark.skipif(os.name != 'nt', reason='Windows launcher')
def test_launcher_keeps_raw_output_out_of_journal(tmp_path, exit_code, option, expected):
    windows = tmp_path / 'scripts/windows'
    windows.mkdir(parents=True)
    shutil.copy2(ROOT / 'scripts/windows/start_worker.ps1', windows)
    (tmp_path / 'scripts/start_worker_once.py').write_text(
        f'import sys\nprint("private")\nprint("private", file=sys.stderr)\nraise SystemExit({exit_code})')
    result = subprocess.run(
        ['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', str(windows / 'start_worker.ps1'), *option],
        env={**os.environ, 'YARA_PYTHON': sys.executable},
        capture_output=True, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    assert result.returncode == exit_code
    log = (tmp_path / 'logs/worker_scheduler.log').read_text(encoding='utf-8')
    assert len(log.splitlines()) == 1 and expected in log and 'private' not in log


def test_scheduled_wait_reads_once_after_sleep_and_rechecks_at_launch(runtime, monkeypatch):
    adapter, starts, _ = runtime
    reads = []
    slept = []
    wait = starter.wait_for_near_cooldown

    def snapshot(key):
        reads.append((key, bool(slept)))
        return {'target_count': 1, 'ready_count': int(bool(slept)), 'next_send_in_s': 5 if not slept else 0}

    monkeypatch.setenv('WORKER_COOLDOWN_GRACE_SECONDS', '10')
    monkeypatch.setattr(adapter, 'queue_snapshot', snapshot)
    monkeypatch.setattr(starter, 'wait_for_near_cooldown', lambda *a, **k: wait(*a, **k, sleep=slept.append))
    assert starter.main() == 0
    assert starts == [True] and slept == [7]
    assert reads == [('alpha', False), ('alpha', True), ('alpha', True)]


def test_scheduler_journal_wait_is_live_and_cancel_keeps_original_context(runtime, monkeypatch):
    adapter, starts, _ = runtime
    adapter.update_control_state({'dry_run': True})
    path = adapter.common_logs_dir / 'worker_scheduler.log'
    wait = starter.wait_for_near_cooldown
    monkeypatch.setenv('WORKER_COOLDOWN_GRACE_SECONDS', '60')
    reads = []
    def snapshot(*_):
        reads.append(True)
        return {'target_count': 1, 'ready_count': 0, 'cooldown_count': 1, 'next_send_in_s': 21, 'next_target': 'private'}
    monkeypatch.setattr(adapter, 'queue_snapshot', snapshot)

    def pause(seconds):
        log = path.read_text('utf-8')
        assert seconds == 23 and '23 с' in log and 'private' not in log
        adapter.update_control_state({'dry_run': False})

    monkeypatch.setattr(starter, 'wait_for_near_cooldown', lambda *a, **k: wait(*a, **k, sleep=pause))
    assert starter.main() == 0
    lines = path.read_text('utf-8').splitlines()
    assert len(lines) == 2 and 'Настройки запуска изменились' in lines[-1]
    assert all('alpha · Проверка без отправки' in line for line in lines)
    assert len(reads) == 1
    assert not starts


def test_scheduler_journal_distinguishes_launch_queue_and_failure(runtime, monkeypatch):
    adapter, starts, _ = runtime
    monkeypatch.setattr(starter, 'configure_boot_force_environment', lambda *_a, **_kw: False)
    monkeypatch.setattr(starter, 'notify_worker_result', lambda *_a, **_kw: None)
    monkeypatch.setattr(sys, 'argv', ['start_worker_once.py', '--boot-force'])
    assert starter.main() == 0 and starts == [True]
    monkeypatch.setattr(adapter, 'start_profile_worker', lambda _: WorkerStatus(
        running=False, pid=None, queued=True, queue_position=2))
    assert starter.main() == 0

    def fail(_):
        raise OSError('private')

    monkeypatch.setattr(adapter, 'start_profile_worker', fail)
    assert starter.main() == 3
    lines = (adapter.common_logs_dir / 'worker_scheduler.log').read_text('utf-8').splitlines()
    assert len(lines) == 3 and all('При входе в Windows · alpha' in line for line in lines)
    assert 'Задание запущено' in lines[0] and 'месте 2' in lines[1] and '[ERROR]' in lines[2]
    assert all('private' not in line and 'pid=' not in line for line in lines)


@pytest.mark.parametrize('boot', [True, False])
@pytest.mark.parametrize('file_state', ['missing', 'empty', 'lost_selection'])
def test_lost_settings_never_send_to_first_profile(runtime, monkeypatch, boot, file_state):
    adapter, starts, updates = runtime
    original = adapter.profiles_path.read_bytes()
    if file_state == 'missing':
        adapter.control_state_path.unlink()
    else:
        adapter.control_state_path.write_text('{}' if file_state == 'empty' else '{"dry_run": false}')
    monkeypatch.setattr(sys, 'argv', ['start_worker_once.py'] + (['--boot-force'] if boot else []))
    monkeypatch.setattr(starter, 'claim_profile_boot_force', lambda *_: True)
    resumes = []
    monkeypatch.setattr(adapter, 'resume_worker_queue', lambda: resumes.append(True) or True)
    assert starter.main() == 0
    assert not starts and not updates and not resumes
    state = adapter.get_control_state()
    assert state['paused'] and state['dry_run'] and state['settings_recovered_at']
    assert adapter.profiles_path.read_bytes() == original
    lines = (adapter.common_logs_dir / 'worker_scheduler.log').read_text('utf8').splitlines()
    assert len(lines) == 1 and 'настройки' in lines[0].lower() and 'пауз' in lines[0]
    with pytest.raises(ValueError, match='настройки'):
        adapter.set_paused(False, expected_token='')
    token = adapter.worker_queue().snapshot()['resume_token']
    assert token and adapter.set_paused(False, expected_token=token)['dry_run'] is True
    assert not adapter.get_control_state().get('settings_recovered_at')
    assert resumes == [True]


@pytest.mark.parametrize('pending', ['waiting', 'awaiting_login'])
@pytest.mark.parametrize('control', ['missing', 'damaged', 'paused', 'stop_requested'])
def test_schedule_never_resumes_saved_queue_while_blocked(runtime, monkeypatch, pending, control):
    adapter, starts, updates = runtime
    adapter.ensure_runtime_files()
    queue = adapter.worker_queue()
    queue.enqueue_locked(adapter.get_profiles()[0])
    if pending == 'awaiting_login':
        data = queue.read()
        data['awaiting_login'].append(data['waiting'].pop())
        queue.save(data)
    original = queue.path.read_bytes()
    if control == 'missing':
        adapter.control_state_path.unlink()
    elif control == 'damaged':
        adapter.control_state_path.write_text('{')
    else:
        adapter.update_control_state({control: True})
    monkeypatch.setattr(starter, 'PROJECT_ROOT', adapter.base_dir)
    monkeypatch.setattr(sys, 'argv', ['start_worker_once.py', '--boot-force'])
    monkeypatch.setattr(adapter, 'get_worker_status', lambda: WorkerStatus(running=True, pid=123))
    monkeypatch.setattr(adapter, '_running_worker_profile', lambda _status: 'alpha')
    resumes = []
    monkeypatch.setattr(adapter, 'resume_worker_queue', lambda: resumes.append(True) or True)
    assert starter.main() == (3 if control == 'damaged' else 0)
    assert not starts and not updates and not resumes
    assert queue.path.read_bytes() == original
    log = (adapter.common_logs_dir / 'worker_scheduler.log').read_text('utf8')
    expected = {'missing': 'настройки', 'damaged': 'настройки', 'paused': 'пауз', 'stop_requested': 'остановка'}
    assert expected[control] in log.lower()


@pytest.mark.parametrize('broken', ['profiles', 'control_state', 'denied'])
def test_unreadable_settings_report_one_safe_error(runtime, monkeypatch, broken):
    adapter, starts, updates = runtime
    monkeypatch.setattr(starter, 'PROJECT_ROOT', adapter.base_dir)
    if broken == 'denied':
        def denied():
            raise PermissionError('private-path')
        monkeypatch.setattr(adapter, 'ensure_runtime_files', denied)
    else:
        path = adapter.control_dir / (broken + '.json')
        path.write_text('{private-path')
    assert starter.main() == 3
    assert not starts and not updates
    lines = (adapter.common_logs_dir / 'worker_scheduler.log').read_text('utf8').splitlines()
    assert len(lines) == 1 and '[ERROR]' in lines[0] and 'private-path' not in lines[0]
    assert 'По расписанию' in lines[0] and 'настройк' in lines[0].lower()
    if broken != 'denied':
        assert path.read_text() == '{private-path'
