"""Compatible per-profile settings on top of the existing profiles file."""
from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Callable
from typing import NamedTuple
from urllib.parse import unquote, urlparse

RECOVERY_NOTICE = 'Прежние настройки не найдены. Проверьте профиль расписания и режим перед снятием паузы.'


def is_archived(record) -> bool:
    return isinstance(record, dict) and bool(record.get('archived'))


def first_profile_key(profiles, default='') -> str:
    if isinstance(profiles, list):
        profiles = legacy_profile_mapping(profiles)
    if not isinstance(profiles, dict):
        return default
    return next((key for key, raw in profiles.items() if not is_archived(raw)), default)


def recovery_defaults(profiles) -> dict:
    """Never infer permission to send from an old recipient list alone."""
    if isinstance(profiles, list):
        profiles = legacy_profile_mapping(profiles)
    if not isinstance(profiles, dict):
        raise ValueError('Не удалось прочитать список профилей.')
    for record in profiles.values():
        if is_archived(record):
            continue
        targets = record.get('targets') if isinstance(record, dict) else record
        if targets:
            return {'active_profile': first_profile_key(profiles), 'dry_run': True, 'paused': True, 'settings_recovered_at': time.time()}
    return {}


def recipient_url(value: str, *, allow_query: bool = False) -> str:
    value = str(value or '').strip()
    if value.startswith('@'):
        value = 'https://www.tiktok.com/' + value
    parsed = urlparse(value)
    if (parsed.scheme != 'https' or parsed.netloc not in ('www.tiktok.com', 'tiktok.com')
            or not re.fullmatch(r'/@[A-Za-z0-9._]{1,64}/?', parsed.path)
            or not allow_query and (parsed.query or parsed.fragment)):
        raise ValueError('Укажите @username или ссылку вида https://www.tiktok.com/@username.')
    return 'https://www.tiktok.com/' + parsed.path.strip('/')


def profile_handle(value: str | None) -> str:
    """Compare saved handles and profile links the same way as the chat check."""
    value = str(value or '').strip()
    if not value.startswith('@'):
        try:
            parsed = urlparse(value)
        except ValueError:
            return ''
        if parsed.scheme != 'https' or (parsed.hostname or '').lower() not in {'www.tiktok.com', 'tiktok.com'}:
            return ''
        value = unquote(parsed.path).rstrip('/')
        if not value.startswith('/@'):
            return ''
        value = value[1:]
    handle = value[1:]
    return handle.casefold() if handle and not any(c.isspace() or c in '/?#' for c in handle) else ''


def legacy_profile_mapping(records: list) -> dict[str, dict]:
    """Keep references to the original records so editing preserves the list format."""
    profiles = {}
    seen = set()
    for index, record in enumerate(records):
        if not isinstance(record, dict):
            raise ValueError('Не удалось прочитать запись в списке профилей.')
        key = str(record.get('key') or record.get('id') or record.get('name') or f'profile_{index}')
        if key.casefold() in seen:
            raise ValueError('В списке совпадают имена папок профилей. Проверьте настройки.')
        seen.add(key.casefold())
        profiles[key] = record
    return profiles


def active_profile_record(raw) -> dict:
    if isinstance(raw, list):
        return {'targets': raw}
    if isinstance(raw, dict) and not is_archived(raw):
        return raw
    raise ValueError('Профиль не найден. Обновите список профилей.')


def profile_record(payload, key: str, *, update: bool = False) -> dict:
    if isinstance(payload, list):
        payload = legacy_profile_mapping(payload)
    record = active_profile_record(payload.get(key) if isinstance(payload, dict) else None)
    if update:
        payload[key] = record
    return record


class _PoolRows(NamedTuple):
    lines: list[str]
    blank: int
    comments: int
    duplicates: int


def _parse_pool(text: str, *, keep_comments: bool = False) -> _PoolRows:
    """Preserve first occurrences in file order. Repeated comments are not duplicates."""
    lines: list[str] = []
    seen: set[str] = set()
    blank = comments = duplicates = 0
    for raw in text.lstrip('\ufeff').splitlines():
        line = raw.strip()
        if not line:
            blank += 1
        elif line.startswith('#'):
            comments += 1
            if keep_comments:
                lines.append(line)
        elif line in seen:
            duplicates += 1
        else:
            seen.add(line)
            lines.append(line)
    return _PoolRows(lines, blank, comments, duplicates)


def shared_message_lines(text: str) -> list[str]:
    return _parse_pool(text).lines


def message_pool_stats(text: str, *, exists: bool = True) -> dict:
    rows = _parse_pool(text)
    count = len(rows.lines)
    usable = count + rows.duplicates
    return {
        'exists': exists,
        'count': count,
        'unique_count': count,
        'raw_lines': usable + rows.blank + rows.comments,
        'usable_count': usable,
        'duplicates': rows.duplicates,
        'duplicate_count': rows.duplicates,
        'blank_lines': rows.blank,
        'comment_lines': rows.comments,
        'max_length': max(map(len, rows.lines), default=0),
        'avg_length': round(sum(map(len, rows.lines)) / count) if count else 0,
        'sample': rows.lines[:8],
    }


def message_pool_payload(text: str, *, normalize: bool = False) -> str:
    """Match read_text's universal newlines before computing a saved revision."""
    if normalize:
        lines = _parse_pool(text, keep_comments=True).lines
        return '\n'.join(lines) + ('\n' if lines else '')
    text = text.lstrip('\ufeff').replace('\r\n', '\n').replace('\r', '\n')
    return text + '\n' if text and not text.endswith('\n') else text


def message_lines(text: str) -> list[str]:
    if len(text) > 500_000:
        raise ValueError('Слишком много текста. Оставьте до 1000 сообщений.')
    values = shared_message_lines(text)
    if not values or len(values) > 1000 or any(len(value) > 3000 for value in values):
        raise ValueError('Введите от 1 до 1000 сообщений, каждое с новой строки и не длиннее 3000 символов.')
    return values


def effective_messages(record: dict, read_shared: Callable[[], str] | None = None) -> tuple[str, list[str]]:
    """Read shared text only for profiles using it. Omit the reader for a source-only check."""
    settings = record.get('message_settings')
    if settings is None or isinstance(settings, dict) and settings.get('source', 'shared') == 'shared':
        return 'shared', shared_message_lines(read_shared()) if read_shared else []
    if not isinstance(settings, dict) or settings.get('source') != 'personal':
        raise ValueError('Не удалось прочитать настройки сообщений профиля. Данные сохранены.')
    values = settings.get('messages')
    if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
        raise ValueError('Личные сообщения профиля повреждены. Данные сохранены.')
    return 'personal', message_lines('\n'.join(values))


def messages_revision(source: str, values: list[str]) -> str:
    return hashlib.sha256(json.dumps([source, values], ensure_ascii=False).encode('utf-8')).hexdigest()


def profile_message_snapshot(key: str, source: str, values: list[str]) -> dict:
    return {'profile_key': key, 'source': source, 'text': '\n'.join(values),
            'count': len(values), 'revision': messages_revision(source, values)}
