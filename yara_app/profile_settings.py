"""Compatible per-profile settings on top of the existing profiles file."""
from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable
from urllib.parse import unquote, urlparse

RECOVERY_NOTICE = 'Прежние настройки не найдены. Проверьте профиль расписания и режим перед снятием паузы.'


def recovery_defaults(profiles) -> dict:
    """Never infer permission to send from an old recipient list alone."""
    if isinstance(profiles, list):
        profiles = legacy_profile_mapping(profiles)
    if not isinstance(profiles, dict):
        raise ValueError('Не удалось прочитать список профилей.')
    for record in profiles.values():
        targets = record.get('targets') if isinstance(record, dict) else record
        if targets:
            return {'active_profile': next(iter(profiles)), 'dry_run': True, 'paused': True, 'settings_recovered_at': time.time()}
    return {}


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


def profile_record(payload, key: str, *, update: bool = False) -> dict:
    if isinstance(payload, list):
        payload = legacy_profile_mapping(payload)
    if isinstance(payload, dict) and key in payload:
        raw = payload[key]
        if isinstance(raw, list):
            raw = {'targets': raw}
            if update:
                payload[key] = raw
        if isinstance(raw, dict):
            return raw
    raise ValueError('Профиль не найден. Обновите список профилей.')


def shared_message_lines(text: str) -> list[str]:
    # Метка UTF-8 в начале файла не должна превращать комментарий в сообщение.
    lines = (line.strip() for line in text.removeprefix('\ufeff').splitlines())
    return list(dict.fromkeys(line for line in lines if line and not line.startswith('#')))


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
