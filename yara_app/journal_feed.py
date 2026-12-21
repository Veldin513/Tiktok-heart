"""Read the desktop event feed without starting workers or changing the active profile."""
from __future__ import annotations

import os
import re
from contextlib import suppress
from datetime import datetime
from pathlib import Path

from yara_app.journal_reader import journal_page
from yara_app.log_events import classify_log_line
from yara_app.project_adapter import AUTH_DEBUG_LOG_NAME, LOG_NAME
from yara_app.run_activity import profile_activity
from yara_app.run_history import run_file_stat

_LIMIT = 120
_PROFILE_BUDGET = 16
_COMMON = ('launcher_log', 'telegram_log', 'worker_queue', 'worker_scheduler', 'installation')
_HEADER = re.compile(
    r'^(?:(?P<stamp>(?:\d{2}\.\d{2}\.\d{4}|\d{4}-\d\d-\d\d)[ T]\d\d:\d\d:\d\d(?:[.,]\d{1,6})?)\s+)?'
    r'(?:\[(?:INFO|DEBUG|ERROR|WARNING|WARN|CRITICAL|SUCCESS|FATAL)\]\s*)?', re.IGNORECASE,
)


def _timestamp(stamp: str | None) -> float:
    # Old output sometimes lacks a timestamp. Never present the file's last
    # modification time as the moment each of its events happened.
    if not stamp:
        return 0
    if stamp[2] == '.':
        stamp = f'{stamp[6:10]}-{stamp[3:5]}-{stamp[:2]}{stamp[10:]}'
    try:
        return datetime.fromisoformat(stamp.replace(',', '.')).timestamp()
    except (ValueError, OverflowError, OSError):
        return 0


def _file_event(line: str, source: str, key: str) -> dict:
    header = _HEADER.match(line)
    kind = classify_log_line(line)
    if kind not in ('error', 'warning', 'success'):
        kind = 'warning' if '[WARN]' in line else 'info'
    return {'at': _timestamp(header['stamp']), 'source': source, 'profile_key': key,
            'message': line[header.end():].strip(), 'kind': kind, 'count': 1}


def _latest(entries: list[dict]) -> list[dict]:
    # File timestamps can have only second precision. At the page boundary,
    # keep the run results before any same-second stream of diagnostic lines.
    entries.sort(key=lambda entry: (entry['at'], entry['source'] == 'runs'), reverse=True)
    visible = []
    for item in entries:
        if visible and item['source'] != 'runs':
            last = visible[-1]
            if (item['source'] == last['source'] and item['profile_key'] == last['profile_key']
                    and item['kind'] == last['kind'] and item['message'] == last['message']
                    and last['at'] - item['at'] <= 60):
                last['count'] += 1
                continue
        visible.append(item)
        if len(visible) > _LIMIT:
            break
    return visible


def _last_change(root: Path) -> int:
    latest = 0
    for name in ('run_history.jsonl', 'run_history.jsonl.pending'):
        with suppress(OSError):
            info = run_file_stat(root / 'artifacts' / name)
            if info.st_size:
                latest = max(latest, info.st_mtime_ns)
    for path in (root / 'artifacts/run_summary.json', root / 'artifacts/run_state.json',
                 root / 'logs' / AUTH_DEBUG_LOG_NAME, root / 'logs' / LOG_NAME):
        with suppress(OSError):
            latest = max(latest, path.lstat().st_mtime_ns)
    return latest


def _candidates(directory: Path, interruptions: dict[str, list[dict]]) -> list[str]:
    # Inspect metadata of direct children only, without resolving all possible
    # paths or loading settings again for profiles with no files on disk.
    if len(interruptions) <= _PROFILE_BUDGET:
        return sorted(interruptions)
    # A recovered job may have only a queue marker and no profile files.
    times = {key: int(max((row['timestamp'] for row in rows), default=0) * 1_000_000_000)
             for key, rows in interruptions.items()}
    with suppress(OSError), os.scandir(directory) as folders:
        for folder in folders:
            if folder.name in times:
                times[folder.name] = max(times[folder.name], _last_change(Path(folder.path)))
    return sorted(times, key=lambda key: (-times[key], key))[:_PROFILE_BUDGET]


def journal_feed(adapter, profile_key: str = '') -> dict:
    """The all-profiles view alone can include files shared by the installation."""
    keys = {profile.key for profile in adapter.get_profiles()}
    if not isinstance(profile_key, str) or (profile_key and profile_key not in keys):
        raise ValueError('Выберите существующий профиль.')
    entries = []
    limited = False
    unavailable = 0

    def add_file(path: Path, source: str, key: str = '') -> None:
        nonlocal limited, unavailable
        try:
            if key and path.resolve() != path:
                raise ValueError('Журнал находится вне папки профиля.')
            page = journal_page(path, _LIMIT)
        except (OSError, ValueError, RuntimeError):
            unavailable += 1
            return
        limited |= bool(page.older or page.truncated)
        # journal_page masks sensitive fields and returns oldest first.
        for line in reversed(page.lines):
            event = _file_event(line, source, key)
            if event['message']:
                if len(event['message']) > 2000:
                    event['message'] = event['message'][:2000] + '…'
                    limited = True
                entries.append(event)

    if not profile_key:
        try:
            paths = adapter.log_files()
        except (OSError, ValueError, RuntimeError):
            unavailable += len(_COMMON)
        else:
            for source in _COMMON:
                add_file(paths[source], source)

    selected = {profile_key} if profile_key else keys
    limited |= len(selected) > _PROFILE_BUDGET
    directory = adapter.base_dir / 'profiles'
    interruptions = adapter.worker_queue().interruptions_by_profile(selected)
    for key in _candidates(directory, interruptions):
        try:
            root = adapter._bot_profile_root(key)
            if root != directory / key:
                raise ValueError('Недоступная папка профиля.')
        except (OSError, ValueError, RuntimeError):
            unavailable += 1
            continue
        add_file(root / 'logs' / AUTH_DEBUG_LOG_NAME, 'auth_debug', key)
        try:
            history = root / 'artifacts/run_history.jsonl'
            if history.resolve() != history:
                raise ValueError('История находится вне папки профиля.')
            activity = profile_activity(adapter, key, known_profiles=keys, interruptions=interruptions[key])
            limited |= activity['limited']
            unavailable += int(bool(activity['notice']))
            runs = activity['runs']
        except (OSError, ValueError, RuntimeError, TypeError, OverflowError):
            runs = []
            unavailable += 1
        if runs:
            # profile_activity already groups terminal markers by run ID and
            # strips private result fields. Do not copy summary lines as well.
            entries.extend({'at': row['at'] or 0, 'source': 'runs', 'profile_key': key, 'run': row}
                           for row in runs[:_LIMIT])
            limited |= len(runs) > _LIMIT
        else:
            add_file(root / 'logs' / LOG_NAME, 'log', key)

    visible = _latest(entries)
    return {'entries': visible[:_LIMIT], 'limited': limited or len(visible) > _LIMIT, 'unavailable': unavailable}
