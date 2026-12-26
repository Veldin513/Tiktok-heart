from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from yara_app.scheduler import WorkerScheduleService


class FakeAdapter:
    def __init__(self, base_dir: Path) -> None:
        self.base_dir = base_dir
        self.worker_schedule_register_script_path = base_dir / "register.ps1"
        self.worker_schedule_unregister_script_path = base_dir / "unregister.ps1"
        self.calls: list[tuple[Path, list[str]]] = []

    def _run_powershell_script(self, script_path: Path, args: list[str]):
        self.calls.append((script_path, args))

    @staticmethod
    def _windows_subprocess_kwargs(**kwargs):
        return {}

    @staticmethod
    def _decode_process_output(output):
        return output.decode()


@pytest.fixture
def schtasks(tmp_path, monkeypatch):
    service = WorkerScheduleService(FakeAdapter(tmp_path))
    monkeypatch.setattr("yara_app.scheduler.os.name", "nt")
    outputs = {}

    def query(command, **kwargs):
        name = command[command.index("/TN") + 1].lstrip("\\")
        return SimpleNamespace(returncode=0, stdout=outputs[name].encode(), stderr=b"")

    monkeypatch.setattr("yara_app.scheduler.run_bounded", query)
    return service, outputs


@pytest.mark.parametrize(("repeat", "hours"), [
    ("12 Hour(s), 0 Minute(s)", 12), ("12 ч., 0 мин.", 12), ("6 Hour(s), 0 Minute(s)", 6),
    ("0 Hour(s), 12 Minute(s)", None), ("12 Hour(s), 15 Minute(s)", None), ("1 ч. 12 мин.", None),
])
def test_schtasks_interval_uses_hours_and_minutes(schtasks, repeat, hours):
    service, outputs = schtasks
    outputs[service.task_name] = (
        "TaskName: Worker\nScheduled Task State: Enabled\nSchedule Type: One Time Only, Hourly\n"
        f"Repeat: Every: {repeat}\nNext Run Time: 17.12.2026 10:30:00"
    )
    status = service._query_schtasks_task(service.task_name)
    assert status["every_12_hours"] is (hours == 12)
    assert status["interval_hours"] == hours
    assert status["next_run_time"] == "2026-12-17 10:30:00"


def test_ambiguous_local_date_uses_invariant_fallback(schtasks, monkeypatch):
    service, outputs = schtasks
    outputs[service.task_name] = (
        "TaskName: Worker\nScheduled Task State: Enabled\nSchedule Type: One Time Only, Hourly\n"
        "Repeat: Every: 12 Hour(s), 0 Minute(s)\nNext Run Time: 3/4/2027 1:15:00 PM"
    )
    outputs[service.startup_task_name] = (
        "TaskName: Startup\nScheduled Task State: Enabled\nSchedule Type: At logon\nNext Run Time: N/A"
    )
    data = {"repeat": {"installed": True, "enabled": True, "every_12_hours": True,
                       "next_run_time": "2027-04-03 13:15:00"},
            "startup": {"installed": True, "enabled": True, "at_logon": True}}
    monkeypatch.setattr(service.adapter, "_run_powershell_command",
                        lambda cmd: SimpleNamespace(stdout=json.dumps(data)), raising=False)
    status = service.status()
    assert status["next_run_time"] == "2027-04-03 13:15:00"
    assert status["at_logon"] and status["every_12_hours"]


@pytest.mark.parametrize('which', ['repeat', 'startup'])
def test_schedule_of_another_copy_is_not_our_automation(tmp_path, which):
    root = tmp_path / 'Чистая установка'
    service = WorkerScheduleService(FakeAdapter(root))
    own = root / 'scripts/windows/start_worker.vbs'
    other = tmp_path / 'Старая папка/scripts/windows/start_worker.vbs'
    def task(path):
        return {'installed': True, 'enabled': True, 'action_arguments': f'"{path}" --boot-force'}

    combined = {'installed': True, 'enabled': True, 'every_12_hours': True, 'next_run_time': '2030-10-10 12:00:00',
                'tasks': {'repeat': task(own), 'startup': task(own)}}
    assert service.normalize_status(combined)['enabled']
    combined['tasks'][which] = task(other)
    result = service.normalize_status(combined)
    assert result['other_installation'] and not result['installed'] and not result['enabled']
    assert not result.get('next_run_time') and not result['repeat_task_installed']


@pytest.mark.parametrize(('exe', 'args'), [
    ('powershell.exe', '-NoProfile -ExecutionPolicy Bypass -File "{root}/scripts/windows/start_worker.ps1"'),
    ('wscript.exe', '//B //nologo "{root}/scripts/windows/start_worker.vbs" --boot-force'),
    ('pythonw.exe', '-B "{root}/scripts/start_worker_once.py"'),
    ('{root}/scripts/windows/start_worker.bat', ''),
])
def test_restored_installation_detects_prefixed_and_direct_launchers(tmp_path, exe, args):
    root = tmp_path / 'Восстановленная установка'
    service = WorkerScheduleService(FakeAdapter(root))

    def installed(folder):
        return service.normalize_status({
            'installed': True, 'enabled': True, 'every_12_hours': True, 'repeat_task_installed': True,
            'action_execute': exe.format(root=folder), 'action_arguments': args.format(root=folder),
        })

    assert installed(root)['installed']
    stale = installed(tmp_path / 'Старая установка')
    assert stale.get('other_installation') and not stale['repeat_task_installed']


def test_active_startup_supplies_state_and_action_if_repeat_disabled(tmp_path):
    service = WorkerScheduleService(FakeAdapter(tmp_path))
    repeat = {"installed": True, "enabled": False, "state": "Disabled", "action_arguments": "repeat"}
    startup = {"installed": True, "enabled": True, "state": "Ready", "at_logon": True,
               "action_arguments": "startup --boot-force"}
    status = service._merge_task_statuses(repeat, startup)
    assert status["enabled"] and status["state"] == "Ready"
    assert status["action_arguments"] == startup["action_arguments"]
    assert status["tasks"]["repeat"] == repeat


def test_schedule_service_registers_expected_trigger_arguments(tmp_path: Path, monkeypatch) -> None:
    service = WorkerScheduleService(FakeAdapter(tmp_path), task_name="Worker Test")
    monkeypatch.setattr(service, "status", lambda: {"installed": True, "task_name": "Worker Test"})

    result = service.register(at_startup=True, at_logon=False, every_12_hours=True, first_run_at="2026-07-21 00:02:18")

    assert result["installed"] is True
    script_path, args = service.adapter.calls[0]
    assert script_path == tmp_path / "register.ps1"
    assert args == [
        "-TaskName",
        "Worker Test",
        "-StartupTaskName",
        "Worker Test Startup",
        "-AtStartup",
        "true",
        "-AtLogon",
        "false",
        "-Every12Hours",
        "true",
        "-IntervalHours",
        "12",
        "-FirstRunAt",
        "2026-07-21 00:02:18",
    ]


def test_schedule_service_rejects_empty_trigger_set(tmp_path: Path) -> None:
    service = WorkerScheduleService(FakeAdapter(tmp_path))

    with pytest.raises(ValueError):
        service.register(at_startup=False, at_logon=False, every_12_hours=False)


def test_schedule_save_access_denied_reports_failure_without_querying_success(tmp_path, monkeypatch):
    service = WorkerScheduleService(FakeAdapter(tmp_path))
    def denied(*_args):
        raise RuntimeError('Register-ScheduledTask : Отказано в доступе. 0x80070005')
    monkeypatch.setattr(service.adapter, '_run_powershell_script', denied)
    monkeypatch.setattr(service, 'status', lambda: pytest.fail('failed registration is not success'))
    with pytest.raises(RuntimeError, match='Сохранение расписания не завершено'):
        service.register()


def test_schedule_disabled_does_not_get_recreated(tmp_path, monkeypatch):
    service = WorkerScheduleService(FakeAdapter(tmp_path))
    monkeypatch.setattr(service, 'status_cached', lambda **_kwargs: {'enabled': False})
    assert service.reanchor_from_queue() == {'updated': False, 'reason': 'repeat_disabled'}
    assert service.adapter.calls == []


@pytest.mark.parametrize("max_age", [0, 60])
def test_clock_rollback_never_reuses_previous_installation_status(tmp_path, monkeypatch, max_age):
    service = WorkerScheduleService(FakeAdapter(tmp_path))
    service._status_cache = (time.time() + 300, {'installed': True, 'enabled': True})
    monkeypatch.setattr(service, 'status', lambda: {'installed': False, 'other_installation': True})
    assert service.status_cached(max_age_seconds=max_age).get('other_installation')


def test_schedule_service_marks_stale_next_run(tmp_path: Path, monkeypatch) -> None:
    service = WorkerScheduleService(FakeAdapter(tmp_path))
    now = time.mktime(time.strptime("2026-07-20 12:00:00", "%Y-%m-%d %H:%M:%S"))
    monkeypatch.setattr("yara_app.scheduler.time.time", lambda: now)

    status = service.normalize_status({
        "installed": True,
        "enabled": True,
        "every_12_hours": True,
        "next_run_time": "2026-07-15 17:44:01",
    })

    assert status["next_run_stale"] is True
    assert status["schedule_warning"] == "next_run_time_is_in_the_past"


def test_schedule_service_merges_repeat_and_startup_tasks(tmp_path: Path) -> None:
    service = WorkerScheduleService(FakeAdapter(tmp_path), task_name="Worker Test")

    status = service._merge_task_statuses(
        {
            "installed": True,
            "enabled": True,
            "task_name": "Worker Test",
            "at_startup": False,
            "at_logon": False,
            "every_12_hours": True,
            "next_run_time": "2026-07-23 04:03:59",
            "last_run_time": "2026-07-22 02:59:10",
            "last_task_result": "0",
            "triggers": [{"text": "One Time Only, Hourly", "interval": "12 Hour(s), 0 Minute(s)"}],
        },
        {
            "installed": True,
            "enabled": True,
            "task_name": "Worker Test Startup",
            "at_startup": False,
            "at_logon": True,
            "every_12_hours": False,
            "last_run_time": "2026-07-22 16:03:57",
            "last_task_result": "0",
            "triggers": [{"text": "At logon", "interval": ""}],
        },
    )

    assert status["installed"] is True
    assert status["repeat_task_installed"] is True
    assert status["startup_task_installed"] is True
    assert status["at_startup"] is False
    assert status["at_logon"] is True
    assert status["every_12_hours"] is True
    assert status["next_run_time"] == "2026-07-23 04:03:59"
    assert status["last_run_time"] == "2026-07-22 16:03:57"
    assert len(status["triggers"]) == 2


@pytest.mark.parametrize("disabled_role", ["startup", "repeat"])
def test_disabled_task_does_not_report_active_trigger_or_next_run(tmp_path, disabled_role):
    service = WorkerScheduleService(FakeAdapter(tmp_path))
    repeat = {"installed": True, "enabled": disabled_role != "repeat",
              "every_12_hours": True, "next_run_time": "2026-12-13 12:00:00"}
    startup = {"installed": True, "enabled": disabled_role != "startup", "at_logon": True}

    status = service._merge_task_statuses(repeat, startup)

    assert status["enabled"] is True
    assert status["tasks"][disabled_role]["enabled"] is False
    assert status["at_logon"] == (disabled_role != "startup")
    assert status["every_12_hours"] == (disabled_role != "repeat")
    assert status["next_run_time"] == (repeat["next_run_time"] if repeat["enabled"] else None)


@pytest.mark.parametrize("missing", ["repeat", "startup"])
def test_incomplete_fast_query_checks_both_tasks_with_fallback(tmp_path, monkeypatch, missing):
    service = WorkerScheduleService(FakeAdapter(tmp_path))
    repeat = {"installed": True, "enabled": True, "every_12_hours": True}
    startup = {"installed": True, "enabled": True, "at_logon": True}
    monkeypatch.setattr("yara_app.scheduler.os.name", "nt")
    queries = []
    def query(name):
        queries.append(name)
        return repeat if name == service.task_name and missing == "startup" else None
    monkeypatch.setattr(service, "_query_schtasks_task", query)

    def powershell(command):
        assert service.startup_task_name in command
        assert "Get-ScheduledTaskInfo -TaskPath '\\'" in command
        return SimpleNamespace(stdout=json.dumps({"repeat": repeat, "startup": startup}))

    monkeypatch.setattr(service.adapter, "_run_powershell_command", powershell, raising=False)
    status = service.status()

    assert queries == ([service.task_name] if missing == "repeat" else [service.task_name, service.startup_task_name])
    assert status["at_logon"] is True
    assert status["every_12_hours"] is True
