"""Profile-scoped journal pages, filtering and compatibility with older worker output."""
from __future__ import annotations

import hashlib
import os
import re
from collections import Counter
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from yara_app.journal_watch import revision_for
from yara_app.journal_writer import pending_events
from yara_app.log_events import (
    LOG_PAGE_BYTES,
    classify_log_line,
    latest_worker_lines,
    log_line_details,
    visible_worker_lines,
    worker_page,
)
from yara_app.redaction import redact_secrets

LOG_LABELS = {
    "log": "Сводка отправки",
    "worker_stdout": "Технические",
    "auth_debug": "Вход в TikTok",
    "worker_scheduler": "Планировщик Windows",
    "worker_queue": "Очередь",
    "launcher_log": "Приложение",
    "installation": "Установка",
    "telegram_log": "Бот Telegram",
    "app_shell_perf": "Быстродействие",
}
PROFILE_LOGS = {"worker_stdout", "log", "auth_debug"}
LOG_FILTERS = {"all", "errors", "warnings", "success", "important"}
_LOG_RECORD = re.compile(
    r"^(?P<timestamp>(?:\d{2}\.\d{2}\.\d{4}|\d{4}-\d{2}-\d{2}) \d{2}:\d{2}:\d{2} )\[\w+\] (?=.)"
)
_DETAIL_ONLY = re.compile(r"#[a-f0-9]{8} · |\[(?:lifecycle|phase:[a-z_]+)\] .* run=[a-f0-9]{8}$")
_LOG_CURSOR_KEY = os.urandom(16)


def normalize_log_filter(value: str) -> str:
    mode = str(value or "all").strip().lower()
    aliases = {
        "error": "errors",
        "warning": "warnings",
        "successes": "success",
        "ok": "success",
        "critical": "important",
    }
    mode = aliases.get(mode, mode)
    return mode if mode in LOG_FILTERS else "all"


def journal_filters(line: str, kind: str) -> set[str]:
    categories = {"all"}
    severity = {"error": "errors", "warning": "warnings", "success": "success"}.get(kind)
    if severity:
        categories.update((severity, "important"))
    elif any(token in line for token in ("auth", "login", "captcha", "409")):
        categories.add("important")
    return categories


@dataclass
class JournalPage:
    lines: list[str]
    modified_at: float | None
    older: str = ""
    truncated: bool = False
    reset: bool = False
    revision: str = ""


class _JournalChanged(ValueError):
    def __init__(self):
        super().__init__("Файл журнала изменился. Обновите записи.")


@contextmanager
def _journal_stream(path: Path):
    with path.open("rb") as stream:
        stat = os.fstat(stream.fileno())
        yield stream, stat
    # A rotated file can still be readable through the original handle.
    current = path.stat()
    if (not os.path.samestat(stat, current) or current.st_size < stat.st_size
            or (current.st_size == stat.st_size and current.st_mtime_ns != stat.st_mtime_ns)):
        raise _JournalChanged


def _journal_cursor(path: Path, stream, stat: os.stat_result, end: int, initial: tuple[int, int]) -> str:
    """Allow appends but invalidate a page on rotation, rewrites or source changes."""
    digest = hashlib.blake2b(key=_LOG_CURSOR_KEY, digest_size=16)
    digest.update(os.fsencode(path))
    initial_size, modified = initial
    digest.update(f":{stat.st_dev}:{stat.st_ino}:{end}:{initial_size}:{modified}:".encode())
    # Keep the original tail across all pages. Truncating just the displayed
    # rows leaves the bytes before the cursor intact, unlike a normal append.
    for offset in sorted({0, max(0, end - 128), max(0, initial_size - 256)}):
        size = min(initial_size - offset, 256)
        stream.seek(offset)
        sample = stream.read(size)
        if len(sample) != size:
            raise _JournalChanged
        digest.update(sample)
    return f"{end}-{initial_size}-{modified}-{digest.hexdigest()}"


def journal_page(path: Path, limit: int, before: str = "") -> JournalPage:
    """Read backwards, bounding the byte budget and never showing partial lines."""
    try:
        return _read_page(path, limit, before)
    except _JournalChanged:
        # A writer cleared the file after fstat. Retry once from the latest
        # records instead of combining rows from different versions.
        page = _read_page(path, limit, "")
        page.reset = bool(before)
        return page


def _read_page(path: Path, limit: int, before: str) -> JournalPage:
    try:
        with _journal_stream(path) as (stream, stat):
            end = stat.st_size
            initial = end, stat.st_mtime_ns
            reset = False
            partial = False
            if before:
                try:
                    offset, original, modified, _ = before.split("-", 3)
                    pos, original_size, stamp = int(offset), int(original), int(modified)
                except ValueError:
                    pos = original_size = stamp = 0
                if (0 < pos <= original_size <= end
                        and (original_size < end or stamp == stat.st_mtime_ns)
                        and before == _journal_cursor(path, stream, stat, pos, (original_size, stamp))):
                    initial = original_size, stamp
                    end = pos
                    stream.seek(end - 1)
                    partial = stream.read(1) != b"\n"
                else:
                    reset = True
            page = JournalPage([], stat.st_mtime, reset=reset)
            start = max(0, end - LOG_PAGE_BYTES)
            aligned = False
            if start:
                stream.seek(start - 1)
                aligned = stream.read(1) == b"\n"
            offset = end
            pending = b""
            # A short tail usually fits in one small read. Grow for long records
            # without changing line boundaries or the overall byte budget.
            block_size = min(65536, max(4096, (limit * 160 + 4095) // 4096 * 4096))
            while offset > start:
                size = min(offset - start, block_size)
                block_size = min(65536, block_size * 2)
                offset -= size
                stream.seek(offset)
                block = stream.read(size)
                if len(block) != size:
                    raise _JournalChanged
                data = block + pending
                stop = len(data)
                while stop:
                    sep = data.rfind(b"\n", 0, stop)
                    if sep < 0 and offset and (offset != start or not aligned):
                        break
                    boundary = offset + stop + 1  # byte after this record's newline
                    raw = data[sep + 1:stop]
                    stop = max(sep, 0)
                    if partial:
                        partial = False
                        page.truncated = True
                        continue
                    line = raw.removeprefix(b"\xef\xbb\xbf").decode("utf-8", errors="replace").rstrip("\r")
                    if not line.strip():
                        continue
                    if len(page.lines) == limit:
                        page.older = _journal_cursor(path, stream, stat, boundary, initial)
                        page.lines.reverse()
                        return page
                    # Searching and counting must never reveal the hidden part of a secret.
                    # The fixed timestamp and following space contain no user data.
                    # Its colons would force a full credential scan of every plain message.
                    record = _LOG_RECORD.match(line)
                    start_text = record.end("timestamp") if record else 0
                    page.lines.append(line[:start_text] + redact_secrets(line[start_text:]))
                pending = data[:stop]
            if start:
                # Retry the first incomplete record in full on the next page.
                # Only a single record larger than the entire budget is skipped.
                boundary = start if aligned else start + len(pending) + 1
                if boundary >= end:
                    boundary = start
                    page.truncated = True
                page.older = _journal_cursor(path, stream, stat, boundary, initial)
            page.lines.reverse()
            return page
    except FileNotFoundError:
        return JournalPage([], None, reset=bool(before))


def _mirror_candidate(line: str) -> bool:
    # Current run-tagged detail records are written only to the technical log.
    record = _LOG_RECORD.match(line)
    return bool(record and not _DETAIL_ONLY.match(line, record.end()))


def _mirrors(lines: list[str], events: list[str]) -> set[int]:
    # A single summary event can account for only one console copy.
    remaining = Counter(events)
    copies = set()
    for i in reversed(range(len(lines))):
        line = lines[i]
        if remaining[line] and _LOG_RECORD.match(line):
            remaining[line] -= 1
            copies.add(i)
    return copies


def _journal_row(text: str, include_filters: bool, mirrored: bool) -> tuple[dict, set[str]]:
    kind, keywords = log_line_details(text)
    categories = journal_filters(keywords, kind)
    item = {"text": text, "kind": kind}
    if include_filters:
        item["filters"] = sorted(categories - {"all"})
    if mirrored:
        item["mirrored"] = True
    return item, categories


def journal_paths(adapter, name, profile_key):
    if name not in LOG_LABELS:
        raise ValueError("Выберите доступный источник журнала.")
    return adapter.log_files(profile_key) if name in PROFILE_LOGS else adapter.common_log_files()


def read_journal(adapter, params: dict[str, list[str]], lines: int) -> dict:
    name = str((params.get("name") or ["worker_stdout"])[0]).strip()
    mode = normalize_log_filter(str((params.get("filter") or ["all"])[0]))
    search = str((params.get("search") or [""])[0]).strip().lower()
    before = (params.get("before") or [""])[0]
    paths = journal_paths(adapter, name, (params.get("profile_key") or [None])[0])
    snapshots = {}

    def snapshot(source, cursor=""):
        # A concurrent append can cause one extra refresh, never a missing
        # line. The compatibility path may select a different source below.
        if source not in snapshots:
            path = paths[source]
            revision = revision_for(path)
            page = journal_page(path, lines, cursor)
            page.revision = revision
            snapshots[source] = page
        return snapshots[source]

    try:
        page = snapshot(name, before)
    except OSError:
        raise ValueError("Файл журнала недоступен. Проверьте права чтения и обновите записи.") from None
    alternate = None
    process_error_at = None
    newest = not before and params.get("newest") == ["1"]
    if newest and name in {"worker_stdout", "log"}:
        other = "log" if name == "worker_stdout" else "worker_stdout"
        try:
            candidate = paths[other].stat()
            if candidate.st_size and (not page.lines or candidate.st_mtime > page.modified_at):
                fresh = snapshot(other)
                if fresh.lines and (not page.lines or fresh.modified_at > page.modified_at):
                    name, page = other, fresh
        except (OSError, ValueError):
            pass
    # Older workers copied formatted events to stdout. Only mark full matches
    # from this profile's bounded recent events. Keep raw output recoverable.
    copies = set()
    if name == "worker_stdout" and page.lines and ("log" in snapshots or any(map(_mirror_candidate, page.lines))):
        with suppress(OSError, ValueError):
            events = snapshot("log")
            copies = _mirrors(page.lines, events.lines)
            if newest and not page.truncated and len(copies) == len(page.lines):
                name, page = "log", events
                copies.clear()
    if name == "worker_stdout":
        alternate = "log"
    elif name == "log":
        # Keep the regular journal stable even if the worker crashes.
        # Only inspect a short tail when output is at least as recent.
        with suppress(OSError, ValueError):
            process = paths["worker_stdout"]
            stat = process.stat()
            if stat.st_size:
                alternate = "worker_stdout"
                if not before and (not page.lines or stat.st_mtime >= page.modified_at):
                    tail = snapshots.get("worker_stdout") if lines >= 40 else None
                    if tail is None:
                        tail = journal_page(process, 40)
                    recent = tail.lines[-40:]
                    matched = _mirrors(recent, page.lines)
                    extra = [line for i, line in enumerate(recent) if i not in matched]
                    if not extra and len(tail.lines) <= 40 and not tail.older and not tail.truncated:
                        alternate = None
                    elif any(classify_log_line(line) == "error"
                             for line in latest_worker_lines(visible_worker_lines(extra, 40))):
                        process_error_at = tail.modified_at
    # Cursors always address the original file. Build the readable view from
    # this same masked page so pausing or toggling views cannot mix versions.
    display = page.lines
    if name in {"log", "worker_stdout"}:
        display = worker_page(page.lines, newest=not before or page.reset, older=bool(page.older))
    include_filters = params.get("include_filters") == ["1"]
    include_raw = include_filters and mode == "all" and not search and display != page.lines
    raw_rows = []
    filtered = []
    counts = dict.fromkeys(LOG_FILTERS, 0)
    total = 0
    for index, (original, line) in enumerate(zip(page.lines, display, strict=True)):
        mirrored = index in copies
        if include_raw and original != line:
            raw_rows.append(_journal_row(original, True, mirrored)[0])
        if line is None:
            continue
        total += 1
        if search and search not in line.lower():
            continue
        item, categories = _journal_row(line, include_filters, mirrored)
        for entry in categories:
            counts[entry] += 1
        if mode in categories:
            if original != line:
                item["converted"] = True
            elif include_raw:
                raw_rows.append(item.copy())
            if include_raw:
                item["raw_index"] = index
            filtered.append(item)
    path = paths[name]
    return {
        "name": name,
        "revision": page.revision,
        "label": LOG_LABELS[name],
        "profile_key": path.parent.parent.name if name in PROFILE_LOGS else None,
        "path": str(path),
        "exists": page.modified_at is not None,
        "modified_at": page.modified_at,
        "truncated": page.truncated,
        "older": page.older,
        "reset": page.reset,
        "alternate": alternate,
        "process_error_at": process_error_at,
        "pending": pending_events(path),
        "counts": counts,
        "line_limit": lines,
        "filter": mode,
        "shown": len(filtered),
        "total": total,
        **({"raw_lines": raw_rows} if include_raw else {}),
        "options": [{"value": key, "label": label, "profile": key in PROFILE_LOGS}
                    for key, label in LOG_LABELS.items()],
        "filters": sorted(LOG_FILTERS),
        "lines": filtered,
    }
