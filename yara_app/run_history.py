"""Bounded profile history shared by workers and the recovery dispatcher."""
from __future__ import annotations

import json
import logging
import os
import stat
from pathlib import Path

from yara_app.fileio import file_lock
from yara_app.redaction import redact_value

logger = logging.getLogger(__name__)
RUN_HISTORY_MAX_BYTES = 1_500_000
RUN_HISTORY_KEEP_BYTES = 500_000


def trim_run_history(path: Path, *, max_bytes: int = RUN_HISTORY_MAX_BYTES, keep_bytes: int = RUN_HISTORY_KEEP_BYTES) -> None:
    """Keep history bounded without splitting a JSONL record in half."""
    try:
        if path.stat().st_size <= max_bytes:
            return
        with path.open('rb') as handle:
            handle.seek(-min(keep_bytes, path.stat().st_size), os.SEEK_END)
            payload = handle.read()
        separator = payload.find(b'\n')
        if separator < 0:
            return
        payload = payload[separator + 1:]
        temporary = path.with_suffix(f'{path.suffix}.tmp')
        temporary.write_bytes(payload)
        temporary.replace(path)
    except OSError as exc:
        logger.warning('Не удалось сократить run history: %s', exc)


def run_file_stat(path: Path):
    # Older files may not contain the profile name. Do not follow links
    # to another profile even when the file is temporarily unavailable.
    parent = path.parent.lstat()
    if stat.S_ISLNK(parent.st_mode) or getattr(parent, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise PermissionError('Папка истории связана с другой папкой.')
    info = path.lstat()
    if (info.st_nlink != 1 or not stat.S_ISREG(info.st_mode)
            or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise PermissionError('Проверьте файл истории профиля.')
    return info


def _size(path: Path) -> int:
    try:
        return run_file_stat(path).st_size
    except FileNotFoundError:
        return 0


def _stamp(path: Path):
    try:
        info = run_file_stat(path)
    except FileNotFoundError:
        return None
    return info.st_ino, info.st_mtime_ns, info.st_size


def _pending_path(path: Path) -> Path:
    return path.with_name(path.name + '.pending')


def history_revision(path: Path) -> str:
    """A read-only version for both the overview and the cached recovery result."""
    try:
        current = _stamp(path)
        pending = _stamp(_pending_path(path))
        if pending and not pending[2]:
            pending = None
    except OSError:
        return 'unavailable'
    if not current and not pending:
        return 'empty'
    return '|'.join(':'.join(map(str, info)) if info else '' for info in (current, pending))


def _unwritten(tail: bytes, data: bytes) -> bytes:
    # Only an exact prefix at a line boundary is evidence of a partial replay.
    first, separator, _ = data.partition(b'\n')
    if separator:
        offset = tail.find(first + separator)
        while offset >= 0:
            if (offset == 0 or tail[offset - 1] == 10) and data.startswith(tail[offset:]):
                return data[len(tail) - offset:]
            offset = tail.find(first + separator, offset + 1)
    return data if not tail or tail.endswith(b'\n') else b'\n' + data


def _read_tail(path: Path, size: int, limit: int) -> bytes:
    with path.open('rb') as handle:
        handle.seek(max(0, size - limit))
        return handle.read(min(size, limit))


def read_history_tail(path: Path, limit: int = 512 * 1024) -> tuple[bytes, bool, bool]:
    """Return complete recent rows, whether older rows were cut, and a read-error flag."""
    pending = _pending_path(path)
    # A writer copies pending rows before truncating them. Read that file first
    # and retry once if a transfer completed during the read. No locks or writes.
    for attempt in range(2):
        failed = False
        backlog = b''
        try:
            before = _stamp(pending)
            if before and before[2]:
                if before[2] > RUN_HISTORY_MAX_BYTES:
                    raise OSError('Слишком большой файл отложенной истории.')
                backlog = _read_tail(pending, before[2], RUN_HISTORY_MAX_BYTES)
        except OSError:
            failed = True
        size = 0
        raw = b''
        try:
            size = _size(path)
            if size:
                raw = _read_tail(path, size, max(limit, len(backlog)) + 1)
        except OSError:
            # A locked main file has no prefix to discard from the pending rows.
            size = 0
            failed = True
        if not backlog or attempt:
            break
        try:
            if _stamp(pending) == before:
                break
        except OSError:
            failed = True
            break

    if not raw and not backlog and failed:
        raise OSError('История недоступна.')
    truncated = size > len(raw)
    if backlog:
        raw += _unwritten(raw, backlog)
    if truncated or len(raw) > limit:
        separator = raw.find(b'\n', max(0, len(raw) - limit - 1))
        raw = raw[separator + 1:] if separator >= 0 else b''
        truncated = True
    return raw, truncated, failed


def _append(path: Path, data: bytes, *, replay=False) -> None:
    size = _size(path)
    with path.open('a+b') as handle:
        if size:
            handle.seek(-min(size, len(data) + 1) if replay else -1, os.SEEK_END)
            tail = handle.read()
            if replay:
                data = _unwritten(tail, data)
            elif not tail.endswith(b'\n'):
                data = b'\n' + data
        handle.write(data)


def _drain(path: Path, pending: Path) -> bool:
    # Preserve a damaged backlog for inspection without blocking the main file.
    try:
        if not _size(pending):
            return True
    except OSError:
        return False
    with file_lock(pending, timeout=0.1), pending.open('r+b') as stream:
        backlog = stream.read(RUN_HISTORY_MAX_BYTES + 1)
        if len(backlog) > RUN_HISTORY_MAX_BYTES:
            return False
        if backlog:
            _append(path, backlog, replay=True)
            stream.truncate(0)
    return True


def append_run_event(path: Path, payload: dict) -> None:
    data = json.dumps(redact_value(payload), ensure_ascii=False, separators=(',', ':')).encode('utf-8') + b'\n'
    pending = _pending_path(path)
    try:
        with file_lock(path, timeout=0.25):
            drained = _drain(path, pending)
            _append(path, data)
            if not drained and payload.get('event') == 'run_finished':
                logger.warning('Не удалось перенести отложенные записи. Итог текущего запуска сохранён.')
            trim_run_history(path)
    except OSError:
        # Short-lived workers cannot wait for the journal to become writable.
        # The next writer drains the bounded backlog before its own event.
        with file_lock(pending, timeout=0.1):
            if _size(pending) + len(data) + 1 > RUN_HISTORY_MAX_BYTES:
                raise OSError('Нет места для отложенной истории.') from None
            _append(pending, data)
