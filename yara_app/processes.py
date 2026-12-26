"""Bounded command execution and worker/Telegram process management."""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import nullcontext, suppress
from pathlib import Path
from typing import Any

import psutil

from yara_app.journal_writer import rotate_if_full
from yara_app.project_types import WorkerStatus


def _kill_tree(process: subprocess.Popen) -> None:
    victims = []
    try:
        parent = psutil.Process(process.pid)
        parent.suspend()
        victims = parent.children(recursive=True)
        for child in victims:
            with suppress(psutil.Error):
                child.suspend()
        victims.append(parent)
    except psutil.Error:
        pass
    for child in victims:
        with suppress(psutil.Error):
            child.kill()
    with suppress(OSError):
        process.kill()
    with suppress(subprocess.TimeoutExpired):
        process.wait(timeout=2)


def run_bounded(args, *, timeout: float = 30, capture_output: bool = True,
                text: bool = False, encoding=None, errors=None, check: bool = False, **kwargs):
    if not capture_output:
        raise ValueError('run_bounded requires captured output')
    # Files avoid communicate() waiting forever for a grandchild to close PIPE.
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        process = subprocess.Popen(args, stdout=out, stderr=err, **kwargs)
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_tree(process)
            raise subprocess.TimeoutExpired(args, timeout) from None
        out.seek(0)
        err.seek(0)
        stdout, stderr = out.read(2 * 1024 * 1024), err.read(2 * 1024 * 1024)
    if text or encoding:
        stdout = stdout.decode(encoding or 'utf-8', errors or 'replace')
        stderr = stderr.decode(encoding or 'utf-8', errors or 'replace')
    result = subprocess.CompletedProcess(args, process.returncode, stdout, stderr)
    if check:
        result.check_returncode()
    return result


class RuntimeProcesses:
    """Launch and monitor project scripts using the adapter's paths and control state."""

    def _decode_process_output(self, data: bytes) -> str:
        for enc in ("utf-8", "cp866", "cp1251", sys.getdefaultencoding()):
            try:
                return data.decode(enc)
            except Exception:
                continue
        return data.decode("utf-8", errors="replace")

    def _windows_subprocess_kwargs(self, *, hide_window: bool = True) -> dict[str, Any]:
        if os.name != "nt":
            return {}
        kwargs: dict[str, Any] = {}
        startupinfo_factory = getattr(subprocess, "STARTUPINFO", None)
        startf_use_showwindow = getattr(subprocess, "STARTF_USESHOWWINDOW", 0)
        if startupinfo_factory is not None:
            startupinfo = startupinfo_factory()
            startupinfo.dwFlags |= startf_use_showwindow
            startupinfo.wShowWindow = 0
            kwargs["startupinfo"] = startupinfo
        if hide_window:
            kwargs["creationflags"] = self._windows_creation_flags(hide_window=True)
        return kwargs

    def _run_powershell_script(self, script_path: Path, args: list[str] | None = None) -> subprocess.CompletedProcess:
        if os.name != "nt":
            raise RuntimeError("Планировщик worker поддерживается только в Windows.")
        if not script_path.exists():
            raise FileNotFoundError(f"PowerShell script not found: {script_path}")
        return self._run_powershell("-File", str(script_path), args)

    def _run_powershell_command(self, command: str, args: list[str] | None = None) -> subprocess.CompletedProcess:
        if os.name != "nt":
            raise RuntimeError("PowerShell command is available only on Windows.")
        return self._run_powershell("-Command", command, args)

    def _run_powershell(self, mode: str, target: str, args: list[str] | None) -> subprocess.CompletedProcess:
        result = run_bounded(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", mode, target, *(args or [])],
            cwd=str(self.base_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            **self._windows_subprocess_kwargs(hide_window=True),
        )
        if result.returncode != 0:
            output = "\n".join(part.strip() for part in (result.stdout, result.stderr) if part and part.strip())
            raise RuntimeError(output or f"PowerShell exited with code {result.returncode}")
        return result

    def _resolve_python_executable(self, *, prefer_windowless: bool = True) -> str:
        executable = sys.executable
        if os.name != "nt" or not prefer_windowless or executable.lower().endswith("pythonw.exe"):
            return executable
        candidate = os.path.join(os.path.dirname(executable), "pythonw.exe")
        return candidate if os.path.exists(candidate) else executable

    def _read_pid_file(self, path: Path) -> int | None:
        if not path.exists():
            return None
        try:
            payload = path.read_text(encoding="utf-8").strip()
        except Exception:
            return None
        if not payload:
            return None
        try:
            data = json.loads(payload)
            pid = data.get("pid") if isinstance(data, dict) else payload
        except Exception:
            pid = payload
        try:
            value = int(pid)
        except Exception:
            return None
        return value if value > 0 else None

    def _clear_pid_file(self, path: Path) -> None:
        with suppress(Exception):
            path.unlink()

    def _iter_python_script_pids(self, script_path: Path) -> list[int]:
        matches: list[int] = []
        script_name = script_path.name.lower()
        script_resolved = script_path.resolve()
        script_full = str(script_resolved).lower()
        base_resolved = self.base_dir.resolve()
        module_name = ""
        try:
            relative = script_resolved.relative_to(base_resolved)
            if relative.suffix == ".py":
                module_name = ".".join(relative.with_suffix("").parts).lower()
        except Exception:
            module_name = ""
        for proc in psutil.process_iter(["pid", "cmdline", "cwd"]):
            try:
                cmdline = proc.info.get("cmdline") or []
            except Exception:
                continue
            lowered = [str(part).lower() for part in cmdline]
            if not lowered:
                continue
            try:
                proc_cwd = Path(str(proc.info.get("cwd") or "")).resolve()
            except Exception:
                proc_cwd = None
            same_root = proc_cwd == base_resolved
            script_match = False
            for part in cmdline:
                raw_part = str(part)
                low_part = raw_part.lower()
                if low_part == script_full:
                    script_match = True
                    break
                candidate = Path(raw_part)
                if not candidate.is_absolute() and same_root:
                    candidate = base_resolved / candidate
                try:
                    if candidate.resolve() == script_resolved:
                        script_match = True
                        break
                except Exception:
                    pass
                if same_root and low_part.endswith(script_name):
                    script_match = True
                    break
            module_match = bool(module_name and same_root and module_name in lowered)
            if module_match or script_match:
                pid = int(proc.info.get("pid") or 0)
                if pid > 0:
                    matches.append(pid)
        return sorted(set(matches))

    def _discover_running_script_pid(self, script_path: Path, fallback_path: Path | None = None) -> int | None:
        fallback_path = fallback_path or script_path
        lock_pid = self._read_pid_file(fallback_path)
        if isinstance(lock_pid, int) and self._pid_matches_script(lock_pid, script_path):
            return lock_pid
        return next((pid for pid in self._iter_python_script_pids(script_path)
                     if self._pid_matches_script(pid, script_path)), None)

    def _discover_running_script_pids(self, script_path: Path, fallback_path: Path | None = None) -> list[int]:
        fallback_path = fallback_path or script_path
        pids: list[int] = []
        lock_pid = self._read_pid_file(fallback_path)
        if isinstance(lock_pid, int):
            pids.append(lock_pid)
        pids.extend(self._iter_python_script_pids(script_path))
        return sorted(pid for pid in set(pids) if self._pid_matches_script(pid, script_path))

    def _terminate_pid(self, pid: int, *, label: str, timeout: float = 8.0) -> None:
        # A worker or dispatcher launched from Telegram must survive stopping the bot.
        try:
            process = psutil.Process(pid)
            if not self._pid_matches_script(pid, self.telegram_script_path):
                return
            process.terminate()
            process.wait(timeout=timeout)
        except psutil.NoSuchProcess:
            return
        except psutil.Error as exc:
            raise RuntimeError(f"Не удалось остановить {label}.") from exc

    def _pid_exists(self, pid: int) -> bool:
        if not isinstance(pid, int) or pid <= 0:
            return False
        try:
            proc = psutil.Process(pid)
            if not proc.is_running():
                return False
            zombie_status = getattr(psutil, "STATUS_ZOMBIE", None)
            return not (zombie_status is not None and proc.status() == zombie_status)
        except Exception:
            pass
        if os.name == "nt":
            try:
                result = run_bounded(
                    ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                    capture_output=True,
                    check=False,
                    **self._windows_subprocess_kwargs(),
                )
            except Exception:
                return False
            output = self._decode_process_output(result.stdout or b"")
            if "No tasks are running" in output or "Информация:" in output:
                return False
            return f'"{pid}"' in output
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        return True

    def _windows_creation_flags(self, *, hide_window: bool = False) -> int:
        if os.name != "nt":
            return 0
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        if hide_window:
            flags |= getattr(subprocess, "CREATE_NO_WINDOW", 0)
        return flags

    def _pid_matches_script(self, pid: int, script_path: Path, *, started_at: float | None = None) -> bool:
        """A saved PID can belong to another process after the worker exits."""
        if not self._pid_exists(pid):
            return False
        try:
            proc = psutil.Process(pid)
            if started_at is not None and proc.create_time() > float(started_at) + 1:
                return False
            cmdline = proc.cmdline()
            if not cmdline or not re.fullmatch(r"pythonw?(?:\d+(?:\.\d+)*)?(?:\.exe)?", Path(cmdline[0]).name, re.I):
                return False
            script_resolved = script_path.resolve()
            proc_cwd = Path(proc.cwd()).resolve()
            for index, argument in enumerate(cmdline[1:], start=1):
                if argument == "-c":
                    return False
                if argument == "-m" and index + 1 < len(cmdline):
                    relative = script_resolved.relative_to(self.base_dir.resolve())
                    module_name = ".".join(relative.with_suffix("").parts)
                    return proc_cwd == self.base_dir.resolve() and cmdline[index + 1] == module_name
                if argument.startswith("-"):
                    continue
                candidate = Path(argument)
                if not candidate.is_absolute():
                    candidate = proc_cwd / candidate
                return candidate.resolve() == script_resolved
        except (OSError, ValueError, psutil.Error):
            return False
        return False

    def _launch_python_process(
        self,
        *,
        script_path: Path,
        stdout_path: Path | None,
        state_pid_key: str,
        state_started_key: str,
        extra_args: list[str] | None = None,
        hide_window: bool = True,
    ) -> WorkerStatus:
        cmd = [self._resolve_python_executable(prefer_windowless=hide_window), "-u", str(script_path), *(extra_args or [])]

        from yara_app.runtime_paths import extend_env_with_site_packages

        env = extend_env_with_site_packages(os.environ.copy())
        # The journal always reads the redirected stream as UTF-8.
        env["PYTHONIOENCODING"] = "utf-8"
        # The worker writes only its technical trace and startup errors to stdout.
        # Windows cannot rotate the file once a child inherits this handle.
        if stdout_path is not None:
            stdout_path.parent.mkdir(parents=True, exist_ok=True)
            rotate_if_full(stdout_path)
            env["YARA_WORKER_CAPTURED"] = "1"
        else:
            env.pop("YARA_WORKER_CAPTURED", None)
        env.setdefault("PYTHONUTF8", "1")
        env.setdefault("TG_DISABLE_NOTIFICATIONS", "0")
        env.setdefault("WORK_BROWSER_HEADLESS", "1")
        existing_pythonpath = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = str(self.base_dir) if not existing_pythonpath else f"{self.base_dir}{os.pathsep}{existing_pythonpath}"

        stream = stdout_path.open("a", encoding="utf-8") if stdout_path else nullcontext(subprocess.DEVNULL)
        with stream as stdout_handle:
            kwargs: dict[str, Any] = {
                "cwd": str(self.base_dir),
                "stdin": subprocess.DEVNULL,
                "stdout": stdout_handle,
                "stderr": subprocess.STDOUT,
                "env": env,
            }
            if os.name == "nt":
                kwargs.update(self._windows_subprocess_kwargs(hide_window=hide_window))
            else:
                kwargs["start_new_session"] = True

            process = subprocess.Popen(cmd, **kwargs)
        started_at = time.time()
        self.update_control_state({state_pid_key: process.pid, state_started_key: started_at})
        return WorkerStatus(running=True, pid=process.pid, started_at=started_at, command=cmd)

    def _clear_process_state(self, *, pid_key: str, started_key: str, extra_patch: dict[str, Any] | None = None) -> None:
        patch: dict[str, Any] = {pid_key: None, started_key: None}
        if extra_patch:
            patch.update(extra_patch)
        self.update_control_state(patch)

    def _terminate_process(
        self,
        *,
        pid_key: str,
        started_key: str,
        script_path: Path,
        label: str,
        timeout: float = 8.0,
        extra_clear_patch: dict[str, Any] | None = None,
    ) -> WorkerStatus:
        def stopped() -> WorkerStatus:
            self._clear_process_state(pid_key=pid_key, started_key=started_key, extra_patch=extra_clear_patch)
            return WorkerStatus(running=False, pid=None)

        state = self.get_control_state()
        pid = state.get(pid_key)
        if not isinstance(pid, int) or not self._pid_matches_script(pid, script_path, started_at=state.get(started_key)):
            return stopped()

        deadline = time.time() + timeout
        while time.time() < deadline:
            if not self._pid_matches_script(pid, script_path, started_at=state.get(started_key)):
                return stopped()
            time.sleep(0.4)

        if os.name == "nt":
            result = run_bounded(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, check=False, **self._windows_subprocess_kwargs())
            output = (self._decode_process_output(result.stdout or b"") + "\n" + self._decode_process_output(result.stderr or b"")).strip()
            time.sleep(0.6)
            low = output.lower()
            if (not self._pid_exists(pid)) or ("не удается найти процесс" in low) or ("не найден" in low) or ("not found" in low):
                return stopped()
            raise RuntimeError(f"Не удалось остановить {label} PID {pid} за {timeout:.1f} сек. Детали: {output or 'taskkill failed'}")

        os.kill(pid, signal.SIGTERM)
        time.sleep(0.6)
        if self._pid_exists(pid):
            raise RuntimeError(f"Не удалось остановить {label} PID {pid} за {timeout:.1f} сек.")
        return stopped()

    def get_worker_status(self) -> WorkerStatus:
        return self.worker_status_from_state(self.get_control_state())

    def worker_status_from_state(self, state) -> WorkerStatus:
        return self._tracked_status(state, "last_run", self.main_script_path)

    def _tracked_status(self, state, prefix, script) -> WorkerStatus:
        pid = state.get(prefix + "_pid")
        started_at = state.get(prefix + "_started_at")
        if not isinstance(pid, int) or not self._pid_matches_script(pid, script, started_at=started_at):
            return WorkerStatus(running=False, pid=None, started_at=started_at)
        return WorkerStatus(running=True, pid=pid, started_at=started_at, command=[sys.executable, str(script)])

    def wait_for_worker_exit(self, pid: int, started_at: float | None) -> bool:
        """Wait for the displayed worker only. Never hold a launch lock while waiting."""
        from yara_app.worker_queue import WorkerQueue

        status = self.get_worker_status()
        if not status.running or (status.pid, status.started_at) != (pid, started_at):
            return True
        try:
            WorkerQueue.wait_for_process(pid)
        except (psutil.Error, OSError):
            return False
        return True

    def _tracked_bot(self, state) -> WorkerStatus | None:
        status = self._tracked_status(state, "telegram_bot", self.telegram_script_path)
        if status.running or (not isinstance(state.get("telegram_bot_pid"), int) and not self.telegram_lock_path.exists()):
            return status
        return None

    def telegram_status_from_state(self, state) -> WorkerStatus:
        # Re-read before repairing a stale PID. The displayed state may be older.
        return self._tracked_bot(state) or self.get_telegram_bot_status()

    def get_telegram_bot_status(self) -> WorkerStatus:
        state = self.get_control_state()
        if (status := self._tracked_bot(state)) is not None:
            return status
        tracked_pid = state.get("telegram_bot_pid")
        started_at = state.get("telegram_bot_started_at")
        live_pid = self._discover_running_script_pid(self.telegram_script_path, self.telegram_lock_path)
        if live_pid is None:
            if tracked_pid is not None:
                self._clear_process_state(pid_key="telegram_bot_pid", started_key="telegram_bot_started_at")
            return WorkerStatus(running=False, pid=None, started_at=started_at)
        started_at = time.time()
        self.update_control_state({"telegram_bot_pid": live_pid, "telegram_bot_started_at": started_at})
        return WorkerStatus(running=True, pid=live_pid, started_at=started_at, command=[sys.executable, str(self.telegram_script_path)])
