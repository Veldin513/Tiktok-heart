from __future__ import annotations

import base64
import json
import logging
import os
import shutil
import sys
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from yara_app.config import BASE_DIR
from yara_app.fileio import atomic_write_text, file_lock
from yara_app.journal_watch import notify_change
from yara_app.journal_writer import AUTH_DEBUG_LOG_NAME, LOG_NAME, JournalHandler
from yara_app.paths import profile_directory
from yara_app.redaction import RedactingFormatter

_NATIVE_PATH_CLS = type(Path('.'))


@dataclass(frozen=True)
class ProfilePaths:
    profile_name: str
    profile_root: Path
    browser_dir: Path
    user_data_dir: Path
    logs_dir: Path
    state_dir: Path
    artifacts_dir: Path
    run_lock_file: Path


@dataclass
class RunLock:
    path: Path
    acquired: bool = False

    _lease: object = field(default=None, init=False, repr=False)

    def acquire(self) -> bool:
        if self.acquired:
            return True
        lease = file_lock(self.path, timeout=0)
        try:
            lease.__enter__()
        except TimeoutError:
            return False
        pid = _read_lock_pid(self.path)
        if pid is not None and _process_is_running(pid) and not _lock_pid_was_reused(self.path, pid):
            lease.__exit__(None, None, None)
            return False
        try:
            atomic_write_text(self.path, str(os.getpid()))
        except Exception:
            lease.__exit__(None, None, None)
            raise
        self._lease = lease
        self.acquired = True
        return True

    def release(self) -> None:
        if not self.acquired:
            return
        try:
            if _read_lock_pid(self.path) == os.getpid():
                self.path.unlink(missing_ok=True)
        finally:
            self.acquired = False
            self._lease.__exit__(None, None, None)
            self._lease = None


def _read_lock_pid(path: Path) -> int | None:
    try:
        text = path.read_text(encoding='utf-8').strip()
        return int(text)
    except Exception:
        return None


def _process_is_running(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        import psutil  # type: ignore

        return psutil.pid_exists(pid)
    except Exception:
        pass

    if os.name == 'nt':
        try:
            import ctypes

            handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                return False
            ctypes.windll.kernel32.CloseHandle(handle)
            return True
        except Exception:
            return False

    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _lock_pid_was_reused(path: Path, pid: int) -> bool:
    try:
        import psutil

        return psutil.Process(pid).create_time() > path.stat().st_mtime + 1
    except (ImportError, OSError):
        return False
    except psutil.Error:
        return False


def build_profile_paths(active_profile: str) -> ProfilePaths:
    profile_root = profile_directory(BASE_DIR, active_profile)
    browser_dir = profile_root / 'browser'
    user_data_dir = browser_dir / 'user_data'
    logs_dir = profile_root / 'logs'
    state_dir = profile_root / 'state'
    artifacts_dir = profile_root / 'artifacts'
    run_lock_file = state_dir / 'run.lock'
    for path in (profile_root, browser_dir, user_data_dir, logs_dir, state_dir, artifacts_dir):
        path.mkdir(parents=True, exist_ok=True)
    return ProfilePaths(active_profile, profile_root, browser_dir, user_data_dir, logs_dir, state_dir, artifacts_dir, run_lock_file)


def _chrome_dpapi_key_readable(local_state_path: Path) -> bool | None:
    try:
        payload = json.loads(local_state_path.read_text(encoding='utf-8'))
        encrypted_key_text = payload.get('os_crypt', {}).get('encrypted_key')
        if not encrypted_key_text:
            return None
        encrypted_key = base64.b64decode(encrypted_key_text)
    except Exception:
        return None

    prefix = b'DPAPI'
    if not encrypted_key.startswith(prefix):
        return None
    return _windows_dpapi_unprotects(encrypted_key[len(prefix):])


def _windows_dpapi_unprotects(encrypted_payload: bytes) -> bool | None:
    if os.name != 'nt':
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class DataBlob(ctypes.Structure):
            _fields_ = [
                ('cbData', wintypes.DWORD),
                ('pbData', ctypes.POINTER(ctypes.c_char)),
            ]

        input_buffer = ctypes.create_string_buffer(encrypted_payload)
        input_blob = DataBlob(
            len(encrypted_payload),
            ctypes.cast(input_buffer, ctypes.POINTER(ctypes.c_char)),
        )
        output_blob = DataBlob()
        ok = ctypes.windll.crypt32.CryptUnprotectData(
            ctypes.byref(input_blob),
            None,
            None,
            None,
            None,
            0,
            ctypes.byref(output_blob),
        )
        if ok and output_blob.pbData:
            ctypes.windll.kernel32.LocalFree(output_blob.pbData)
        return bool(ok)
    except Exception:
        return None


def browser_profile_needs_recovery(user_data_dir: Path) -> bool:
    if os.name != 'nt':
        return False
    local_state_path = user_data_dir / 'Local State'
    if not local_state_path.exists():
        return False
    return _chrome_dpapi_key_readable(local_state_path) is False


def recover_browser_profile_after_reinstall(paths: ProfilePaths) -> Path | None:
    if not browser_profile_needs_recovery(paths.user_data_dir):
        return None

    timestamp = time.strftime('%Y%m%d_%H%M%S')
    backup_dir = paths.browser_dir / f'user_data_backup_{timestamp}'
    suffix = 1
    while backup_dir.exists():
        suffix += 1
        backup_dir = paths.browser_dir / f'user_data_backup_{timestamp}_{suffix}'

    shutil.move(str(paths.user_data_dir), str(backup_dir))
    paths.user_data_dir.mkdir(parents=True, exist_ok=True)
    return backup_dir


def format_duration(seconds: int) -> str:
    seconds = max(0, int(seconds))
    hours = seconds // 3600
    minutes = (seconds % 3600) // 60
    if hours > 0:
        return f'{hours}ч {minutes}м'
    return f'{minutes}м'


class SafeConsoleHandler(logging.StreamHandler):
    """Console handler that degrades unsupported characters instead of crashing.

    On Windows the default stdout encoding may still be cp1251/cp866 even when the
    worker output is redirected to a UTF-8 file. Standard ``StreamHandler`` then
    raises ``UnicodeEncodeError`` on emoji or stylized profile names. This handler
    retries the write with replacement characters so logging never aborts the run.
    """

    notify_path: Path | None = None

    def emit(self, record: logging.LogRecord) -> None:
        # StreamHandler.emit swallows UnicodeEncodeError internally and dumps the
        # *unformatted* arguments to stderr. Write the redacted line ourselves.
        if self.stream is None:
            return
        try:
            line = self.format(record) + self.terminator
            try:
                self.stream.write(line)
            except UnicodeEncodeError:
                encoding = getattr(self.stream, 'encoding', None) or 'utf-8'
                self.stream.write(line.encode(encoding, errors='replace').decode(encoding, errors='replace'))
            self.flush()
            if self.notify_path is not None:
                notify_change(self.notify_path)
        except (OSError, ValueError, LookupError, TypeError):
            # The file handler already received the event. Never replay a
            # partial line or expose unredacted input on a broken console.
            return


def worker_detail_logger(path: Path) -> logging.Logger:
    """Never propagate technical steps to the regular event journal."""
    detail = logging.Logger('worker_detail', logging.INFO)
    detail.propagate = False
    if os.getenv('YARA_WORKER_CAPTURED') == '1' and sys.stdout is not None:
        # Reuse the launcher's handle so a traceback cannot overwrite earlier steps.
        handler = SafeConsoleHandler(sys.stdout)
        handler.notify_path = path
        handler.setFormatter(RedactingFormatter('%(asctime)s [%(levelname)s] %(message)s', datefmt='%d.%m.%Y %H:%M:%S'))
    else:
        handler = JournalHandler(path)
    detail.addHandler(handler)
    return detail


def configure_logging(paths: ProfilePaths) -> logging.Logger:
    app_log_file = paths.logs_dir / LOG_NAME
    auth_log_file = paths.logs_dir / AUTH_DEBUG_LOG_NAME

    log_format = '%(asctime)s [%(levelname)s] %(message)s'
    date_format = '%d.%m.%Y %H:%M:%S'
    formatter = RedactingFormatter(log_format, datefmt=date_format)

    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    root_logger.handlers.clear()

    root_logger.addHandler(JournalHandler(app_log_file))
    if os.getenv("YARA_WORKER_CAPTURED") != "1":
        console_handler = SafeConsoleHandler(sys.stdout)
        console_handler.setFormatter(formatter)
        root_logger.addHandler(console_handler)

    auth_logger = logging.getLogger('auth_debug')
    auth_logger.setLevel(logging.INFO)
    auth_logger.handlers.clear()
    auth_logger.propagate = False
    auth_logger.addHandler(JournalHandler(auth_log_file))
    return logging.getLogger(__name__)


def _unique_existing(paths: Iterable[Path]) -> list[Path]:
    seen: set[str] = set()
    result: list[Path] = []
    for path in paths:
        key = str(path).lower()
        if key in seen:
            continue
        seen.add(key)
        if path.exists():
            result.append(path)
    return result


def candidate_site_packages() -> list[Path]:
    candidates: list[Path] = []
    version = f"{sys.version_info.major}.{sys.version_info.minor}"
    major_minor = f"{sys.version_info.major}{sys.version_info.minor}"
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        base = _NATIVE_PATH_CLS(local_app_data)
        for arch in ("64", "32"):
            candidates.append(base / "Python" / f"pythoncore-{version}-{arch}" / "Lib" / "site-packages")
            candidates.append(base / "Programs" / "Python" / f"Python{major_minor}" / "Lib" / "site-packages")
    home = _NATIVE_PATH_CLS(os.path.expanduser('~'))
    for base in (home / "AppData" / "Local", home / ".local"):
        for arch in ("64", "32"):
            candidates.append(base / "Python" / f"pythoncore-{version}-{arch}" / "Lib" / "site-packages")
    return _unique_existing(candidates)


def extend_env_with_site_packages(env: dict[str, str] | None = None) -> dict[str, str]:
    payload = dict(env or os.environ)
    candidates = [str(path) for path in candidate_site_packages()]
    if not candidates:
        return payload
    existing = [item for item in payload.get("PYTHONPATH", "").split(os.pathsep) if item]
    merged: list[str] = []
    for item in candidates + existing:
        if item and item not in merged:
            merged.append(item)
    payload["PYTHONPATH"] = os.pathsep.join(merged)
    return payload
