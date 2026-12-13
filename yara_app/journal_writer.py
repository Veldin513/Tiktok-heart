"""Short, profile-scoped events from processes without a configured root logger."""
from __future__ import annotations

import logging
import time
from contextlib import contextmanager, suppress
from pathlib import Path

from yara_app.fileio import file_lock
from yara_app.redaction import redact_secrets

_ROTATE_BYTES = 1024 * 1024


def append_event(path: Path, message: str, level: str = 'INFO') -> None:
    """Write one complete UTF-8 line. Never fail an action because its log is busy."""
    stamp = time.strftime('%d.%m.%Y %H:%M:%S')
    text = ' '.join(redact_secrets(message).splitlines())[:2000]
    data = f'{stamp} [{level}] {text}\n'.encode('utf-8', errors='replace')
    try:
        with file_lock(path, timeout=0.25):
            # A redirected Windows console may still hold the previous file open.
            with suppress(OSError):
                if path.stat().st_size >= _ROTATE_BYTES:
                    path.replace(path.with_name(path.name + '.1'))
            with path.open('ab') as stream:
                stream.write(data)
    except (OSError, RuntimeError):
        # Never pass the failed message, paths or an exception to stderr.
        return


def login_event(profile_root: Path, message: str, level: str = 'INFO') -> None:
    append_event(profile_root / 'logs' / 'auth_debug.log', message, level)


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
