"""Short, profile-scoped events from processes without a configured root logger."""
from __future__ import annotations

import logging
import time
from contextlib import contextmanager, suppress
from pathlib import Path

from yara_app.fileio import file_lock
from yara_app.redaction import redact_secrets

LOG_NAME = "tiktok_bot.log"
WORKER_STDOUT_NAME = "tiktok_worker.out.log"
AUTH_DEBUG_LOG_NAME = "auth_debug.log"
_ROTATE_BYTES = 1024 * 1024


def _pending(path: Path) -> Path:
    return path.with_name(path.name + '.pending')


def pending_events(path: Path) -> bool:
    try:
        return _pending(path).stat().st_size > 0
    except OSError:
        return False


def rotate_if_full(path: Path) -> None:
    with suppress(OSError):
        if path.stat().st_size >= _ROTATE_BYTES:
            for index in (3, 2, 1):
                previous = path if index == 1 else path.with_name(f'{path.name}.{index - 1}')
                if previous.exists():
                    previous.replace(path.with_name(f'{path.name}.{index}'))


def _write(path: Path, data: bytes) -> None:
    rotate_if_full(path)
    with path.open('ab') as stream:
        stream.write(data)


def _drain(path: Path) -> None:
    """The main journal lock must be held before taking the pending lock."""
    if not pending_events(path):
        return
    pending = _pending(path)
    with file_lock(pending, timeout=0.1), pending.open('r+b') as stream:
        backlog = stream.read(_ROTATE_BYTES + 1)
        if not backlog or len(backlog) > _ROTATE_BYTES:
            return
        _write(path, backlog)
        stream.truncate(0)


def append_event(path: Path, message: str, level: str = 'INFO') -> None:
    """Keep short, masked records across a busy journal and process restarts."""
    stamp = time.strftime('%d.%m.%Y %H:%M:%S')
    text = ' '.join(redact_secrets(message).splitlines())[:2000]
    data = f'{stamp} [{level}] {text}\n'.encode('utf-8', errors='replace')
    try:
        with file_lock(path, timeout=0.25):
            _drain(path)
            _write(path, data)
    except (OSError, RuntimeError):
        # The producer may be a short-lived worker. Never wait for another
        # process indefinitely or send arbitrary errors to stderr.
        pending = _pending(path)
        with suppress(OSError, RuntimeError), file_lock(pending, timeout=0.1), pending.open('ab') as stream:
            if stream.tell() + len(data) <= _ROTATE_BYTES:
                stream.write(data)


def login_event(profile_root: Path, message: str, level: str = 'INFO') -> None:
    append_event(profile_root / 'logs' / AUTH_DEBUG_LOG_NAME, message, level)


@contextmanager
def login_action(profile_root: Path, action: str, result: str):
    """Only log predefined descriptions. Exceptions can contain browser input."""
    try:
        yield
    except Exception:
        login_event(profile_root, f'Не удалось {action}. Проверьте раздел «Браузер».', 'WARNING')
        raise
    else:
        login_event(profile_root, result)


class JournalHandler(logging.Handler):
    """Keep the destination local to this instance, even when two projects are open."""

    def __init__(self, path: Path):
        super().__init__()
        self.path = path

    def emit(self, record: logging.LogRecord) -> None:
        # Deliberately omit exception tracebacks and any request bodies they may contain.
        try:
            message = record.getMessage()
        except (TypeError, ValueError, LookupError):
            message = 'Не удалось подготовить запись журнала.'
        append_event(self.path, message, record.levelname)
