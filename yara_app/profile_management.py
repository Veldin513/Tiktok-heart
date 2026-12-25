"""Profile definitions, recipient updates and message editing for ProjectAdapter."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import time
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from threading import RLock
from typing import Any
from urllib.parse import urlparse

from yara_app.delivery import guard_deadline, read_send_guard, send_guard_seconds
from yara_app.fileio import atomic_write_text, file_lock, missing_file, read_text
from yara_app.journal_writer import LOG_NAME, append_event
from yara_app.native_login import LOGIN_PENDING, browser_lease, chrome_profile_running
from yara_app.profile_settings import (
    effective_messages,
    is_archived,
    legacy_profile_mapping,
    message_lines,
    message_pool_payload,
    message_pool_stats,
    messages_revision,
    profile_handle,
    profile_message_snapshot,
    profile_record,
    shared_message_lines,
)
from yara_app.project_types import DamagedSettings, ProfileEntry, WorkerBusyError
from yara_app.ttbot.models import (
    InvalidSendTime,
    cooldown_seconds,
    has_duplicate_recipients,
    normalize_display_name,
    read_last_send,
    read_streak_stats,
    remaining_seconds,
    safe_name_key,
    target_state_keys,
)

_UNCHECKED_STREAK = object()


class ProfileManagement:
    """Manage profile definitions, recipients and shared or personal message pools."""

    # One lock for all adapters sharing the same settings files in this process.
    _profile_edit_lock = RLock()

    def _extract_targets(self, raw: Any) -> list[dict[str, Any]]:
        targets = raw.get("targets") if isinstance(raw, dict) else raw
        if not isinstance(targets, list):
            return []
        return [item for item in targets if isinstance(item, dict)]

    def profiles_from_data(self, payload: dict[str, Any] | list[Any], active_name: str) -> list[ProfileEntry]:
        """Read a snapshot without editing or migrating the original profile records."""
        return self._profile_groups(payload, active_name)[0]

    def _profile_groups(self, payload, active_name) -> tuple[list[ProfileEntry], list[ProfileEntry]]:
        legacy = isinstance(payload, list)
        if legacy:
            payload = legacy_profile_mapping(payload)
        groups: tuple[list[ProfileEntry], list[ProfileEntry]] = ([], [])
        for key, raw in payload.items():
            archived = is_archived(raw)
            items = groups[archived]
            key_text = str(key)
            targets = self._extract_targets(raw)
            settings = raw if isinstance(raw, dict) else {}
            items.append(
                ProfileEntry(
                    key=key_text,
                    label=str(settings.get("name") or key_text),
                    enabled=not archived and bool(settings.get("enabled", True)),
                    active=not archived and key_text == active_name,
                    raw={
                        "target_count": len(targets),
                        "targets": targets,
                        "duplicate_targets": has_duplicate_recipients(targets),
                        "index": len(items),
                        "supports_enabled": legacy or "enabled" in settings,
                        "source": raw,
                    },
                )
            )
        return groups

    def get_profiles_with_archived(self) -> tuple[list[ProfileEntry], list[ProfileEntry]]:
        payload = self._read_json(self.profiles_path, {})
        active_name = str(self.get_control_state().get("active_profile") or "")
        return self._profile_groups(payload, active_name) if isinstance(payload, (dict, list)) else ([], [])

    def get_profiles(self) -> list[ProfileEntry]:
        return self.get_profiles_with_archived()[0]

    def get_archived_profiles(self) -> list[ProfileEntry]:
        return self.get_profiles_with_archived()[1]

    @staticmethod
    def profile_edit_revision(key: str, raw: Any) -> str:
        snapshot = json.dumps([key, raw], sort_keys=True, separators=(',', ':'))
        return hashlib.sha256(snapshot.encode()).hexdigest()[:24]

    def rename_profile(self, key: str, name: str, revision: str) -> ProfileEntry:
        if not isinstance(name, str) or not name.isprintable() or not 1 <= len(name.strip()) <= 96:
            raise ValueError('Укажите отображаемое имя от 1 до 96 символов без переносов строк.')
        return self._edit_profile(key, revision, 'rename', name.strip())

    def archive_profile(self, key: str, revision: str) -> ProfileEntry:
        return self._edit_profile(key, revision, 'archive')

    def restore_profile(self, key: str, revision: str) -> ProfileEntry:
        return self._edit_profile(key, revision, 'restore')

    @contextmanager
    def _archive_guard(self, key: str, records: dict, active: str) -> Iterator[None]:
        if key.casefold() == active.casefold() or not any(
                other != key and not is_archived(value) for other, value in records.items()):
            raise ValueError('Сначала выберите другой профиль для расписания.')
        status = self.get_worker_status()
        if status.running and (self._running_worker_profile(status) or key).casefold() == key.casefold():
            raise WorkerBusyError()
        queue = self.worker_queue().read()
        jobs = [queue['current'], *queue['waiting'], *queue['awaiting_login']]
        if any(job and job['profile'].casefold() == key.casefold() for job in jobs):
            raise WorkerBusyError('Профиль занят в очереди. Дождитесь окончания запуска или отмените заявку.')
        browser = self._bot_profile_root(key) / 'browser'
        if browser.resolve() != browser:
            raise ValueError('Проверьте папку браузера выбранного профиля.')
        with browser_lease(browser, lock_only=True):
            if (browser / LOGIN_PENDING).exists() or chrome_profile_running(browser / 'user_data'):
                raise WorkerBusyError('Завершите или отмените вход в TikTok для этого профиля.')
            yield

    def _edit_profile(self, key: str, revision: str, action: str, name: str = '') -> ProfileEntry:
        with self._locked_profile_edit():
            payload = self._read_json(self.profiles_path, None)
            records = legacy_profile_mapping(payload) if isinstance(payload, list) else payload
            raw = records.get(key) if isinstance(records, dict) else None
            if (not key or not isinstance(raw, (list, dict)) or is_archived(raw) != (action == 'restore')
                    or revision != self.profile_edit_revision(key, raw)):
                raise ValueError('Профиль изменился. Обновите список и выберите его заново.')
            if any(other != key and other.casefold() == key.casefold() for other in records):
                raise ValueError('У профилей совпадают имена папок. Проверьте настройки.')
            active = self._active_profile_name()
            with self._archive_guard(key, records, active) if action == 'archive' else nullcontext():
                record = {'targets': raw} if isinstance(raw, list) else raw
                if action == 'archive':
                    if 'enabled' in record:
                        record['archived_enabled'] = record['enabled']
                    record.update(archived=True, enabled=False)
                elif action == 'restore':
                    record.pop('archived')
                    record.pop('enabled', None)
                    if 'archived_enabled' in record:
                        record['enabled'] = record.pop('archived_enabled')
                else:
                    # In older list files the display name doubled as the folder key.
                    if isinstance(payload, list) and not (record.get('key') or record.get('id')):
                        record['key'] = key
                    record.update(name=name, custom_name=True)
                # Even an archive–restore cycle must invalidate old confirmation dialogs.
                record['edit_id'] = os.urandom(12).hex()
                records[key] = record
                self._write_json(self.profiles_path, payload)
            entries = self._profile_groups(payload, active)[action == 'archive']
            return next(entry for entry in entries if entry.key == key)

    def create_profile(self, profile_key: str) -> ProfileEntry:
        key = str(profile_key or '').strip()
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,47}', key) or key.upper() in {
            'CON', 'PRN', 'AUX', 'NUL', *(f'COM{i}' for i in range(10)), *(f'LPT{i}' for i in range(10)),
        }:
            raise ValueError('Название профиля: 1–48 латинских букв, цифр, дефисов или подчёркиваний. Например: main.')
        with self._profile_edit_lock, file_lock(self.profiles_path):
            if self.get_worker_status().running:
                raise WorkerBusyError()
            payload = self._read_json(self.profiles_path, None)
            if not isinstance(payload, dict):
                raise ValueError('Создание профиля требует стандартного формата profiles.json: объект профилей.')
            for existing, raw in payload.items():
                if existing.casefold() == key.casefold():
                    if is_archived(raw):
                        raise ValueError('Профиль с таким ключом уже есть в «Удалённых». Восстановите его.')
                    raise ValueError('Профиль с таким названием уже существует.')
            payload[key] = []
            self._write_json(self.profiles_path, payload)
        return next(item for item in self.get_profiles() if item.key == key)

    @staticmethod
    def _check_duplicate_recipient(targets, name, url, *, skip_index=None):
        display = normalize_display_name(name).casefold()
        handle = profile_handle(url)
        for index, target in enumerate(targets):
            if index == skip_index:
                continue
            if (normalize_display_name(target.get('name')).casefold() == display
                    or handle and profile_handle(target.get('url')) == handle):
                raise ValueError('Этот адресат уже добавлен в выбранный профиль.')

    def _recipient_hold_path(self, profile_key, target):
        handle = profile_handle(target.get('url'))
        if not handle:
            return None
        # A display name can change when a recipient is removed and later added again.
        key = hashlib.sha256(handle.encode('utf-8')).hexdigest()
        return self._get_profile_state_dir(profile_key) / 'recipient_holds' / f'{key}.json'

    def _remember_recipient_hold(self, profile_key, target):
        path = self._recipient_hold_path(profile_key, target)
        if path is None:
            return
        name = target.get('name') or target['url']
        state = self.get_target_state(name, profile_key)
        now = time.time()
        if state['delivery_unconfirmed']:
            payload = {'status': 'unconfirmed'}
        elif state['reviewed_pause']:
            payload = {'status': 'reviewed', 'reviewed_at': now, 'until': state['next_send_at']}
        elif (state.get('next_send_at') or 0) > now:
            guard = read_send_guard(self._recipient_guard_path(profile_key, name))
            # Keep the ordinary interval separate from the short duplicate protection.
            payload = {'status': 'sent', 'sent_at': (guard or {}).get('started_at') or state['last_send_at'],
                       'has_guard': bool(guard), 'last_send_at': state['last_send_at']}
        else:
            path.unlink(missing_ok=True)
            return
        atomic_write_text(path, json.dumps(payload))

    def _recipient_guard_path(self, profile_key, name):
        return self._get_profile_state_dir(profile_key) / 'target_send_guards' / (safe_name_key(name) + '.json')

    def _restore_recipient_hold(self, profile_key, target):
        path = self._recipient_hold_path(profile_key, target)
        hold = read_send_guard(path) if path else None
        if not hold:
            return
        name = target['name']
        state = self.get_target_state(name, profile_key)
        if state['delivery_unconfirmed']:
            return
        guard_path = self._recipient_guard_path(profile_key, name)
        now = time.time()
        if hold['status'] == 'sent':
            stamp = hold.get('last_send_at')
            if stamp is not None and not (type(stamp) in (float, int) and 0 <= stamp < 32_503_680_000):
                raise ValueError('Не удалось восстановить время отправки. Проверьте данные адресата.')
            if stamp and stamp > (state['last_send_at'] or 0) and stamp + state['cooldown_total_s'] > now:
                atomic_write_text(self._iter_target_state_paths(name, profile_key)['last_send'][0], str(stamp))
            if not hold.get('has_guard') or state['reviewed_pause']:
                return
            previous = read_send_guard(guard_path)
            if guard_deadline(hold, send_guard_seconds()) <= now or (
                    previous and previous.get('started_at', 0) >= hold['started_at']):
                return
            hold = {'status': 'sent', 'sent_at': hold['started_at']}
        elif hold['status'] == 'reviewed':
            if hold['until'] <= now or state['reviewed_pause'] and state['next_send_at'] >= hold['until']:
                return
        else:
            # The old UI must not be able to clear this reattached recipient.
            hold = {'status': 'unconfirmed', 'review_id': os.urandom(16).hex()}
        atomic_write_text(guard_path, json.dumps(hold))

    @contextmanager
    def _locked_profile_edit(self) -> Iterator[None]:
        """Prevent a launch between validating an edit and committing its queue changes."""
        with file_lock(self.control_dir / 'worker_launch'), self._profile_edit_lock, file_lock(self.profiles_path):
            yield

    def add_target(self, profile_key: str, target_name: str, profile_url: str) -> dict[str, str]:
        name = str(target_name or '').strip()
        value = str(profile_url or '').strip()
        if not normalize_display_name(name) or len(name) > 80 or any(ord(c) < 32 or ord(c) == 127 for c in name):
            raise ValueError('Укажите имя адресата из списка чатов TikTok (до 80 символов).')
        if value.startswith('@'):
            value = 'https://www.tiktok.com/' + value
        url = urlparse(value)
        if url.scheme != 'https' or url.netloc not in ('www.tiktok.com', 'tiktok.com') or not re.fullmatch(r'/@[A-Za-z0-9._]{1,64}/?', url.path):
            raise ValueError('Укажите @username или ссылку вида https://www.tiktok.com/@username.')
        target = {'name': name, 'url': 'https://www.tiktok.com/' + url.path.strip('/')}
        with self._locked_profile_edit():
            if self.get_worker_status().running:
                raise WorkerBusyError()
            payload = self._read_json(self.profiles_path, {})
            raw = profile_record(payload, profile_key)
            targets = raw.setdefault('targets', [])
            if not isinstance(targets, list) or any(not isinstance(item, dict) for item in targets):
                raise ValueError('Неподдерживаемый формат списка адресатов.')
            self._check_duplicate_recipient(targets, name, target['url'])
            self._restore_recipient_hold(profile_key, target)
            targets.append(target)
            self._write_json(self.profiles_path, payload)
        return target

    def update_target_recipient(self, profile_key: str, target_index: int, profile_url: str,
                                *, expected_name: str, expected_url: str | None = None) -> dict:
        """Replace one recipient, rejecting stale buttons and changes during a run."""
        value = str(profile_url).strip()
        if value.startswith('@'):
            value = 'https://www.tiktok.com/' + value
        parsed = urlparse(value)
        if (parsed.scheme != 'https' or parsed.netloc not in ('www.tiktok.com', 'tiktok.com')
                or not re.fullmatch(r'/@[A-Za-z0-9._]{1,64}/?', parsed.path) or parsed.query or parsed.fragment):
            raise ValueError('Пришлите @username или ссылку https://www.tiktok.com/@username.')
        normalized = 'https://www.tiktok.com/' + parsed.path.strip('/')
        with self._locked_profile_edit():
            if self.get_worker_status().running:
                raise WorkerBusyError()
            data = self._read_json(self.profiles_path, None)
            targets = profile_record(data, profile_key).get('targets')
            if (not isinstance(targets, list) or target_index < 0 or target_index >= len(targets)
                    or any(not isinstance(item, dict) for item in targets)):
                raise ValueError('Адресат больше не существует. Обновите меню.')
            target = targets[target_index]
            if target.get('name') != expected_name or target.get('url') != expected_url:
                raise ValueError('Адресат уже изменён. Обновите меню и выберите его снова.')
            if profile_handle(target.get('url')) == profile_handle(normalized):
                return dict(target)
            name = parsed.path.strip('/').lstrip('@')
            self._check_duplicate_recipient(targets, name, normalized, skip_index=target_index)
            updated = {**target, 'name': name, 'url': normalized}
            self._remember_recipient_hold(profile_key, target)
            self._restore_recipient_hold(profile_key, updated)
            targets[target_index] = updated
            self._write_json(self.profiles_path, data)
            return updated

    def ensure_telegram_profile(self, user_id: int, username: str, display_name: str = '', *,
                                owned_keys: set[str]) -> ProfileEntry | None:
        if user_id <= 0:
            raise ValueError('Для личного профиля нужен Telegram ID пользователя.')
        nick = re.sub(r'[^A-Za-z0-9_]', '', username).strip('_') or 'user'
        label = f'@{username} · {user_id}' if username else f'{display_name or "Telegram"} · {user_id}'
        key = f'tg_{user_id}_{nick}'[:48]
        with self._profile_edit_lock, file_lock(self.profiles_path):
            data = self._read_json(self.profiles_path, None)
            if not isinstance(data, (dict, list)):
                if not missing_file(self.profiles_path):
                    raise DamagedSettings(self.profiles_path)
                data = {}
            if not isinstance(data, dict):
                raise ValueError('Сначала переведите старый список профилей в формат объекта.')
            existing_key = next((name for name, raw in data.items() if isinstance(raw, dict)
                                 and raw.get('telegram_owner_id') == user_id), None)
            if existing_key:
                # The original creator is not necessarily the current owner.
                if existing_key not in owned_keys or is_archived(data[existing_key]):
                    return None
                key = existing_key
                name = f'default · {label}' if key == 'default' else label
                if not data[key].get('custom_name') and data[key].get('name') != name:
                    data[key]['name'] = name
                    self._write_json(self.profiles_path, data)
            else:
                # An older list may omit a profile whose browser remains on disk.
                if any(name.casefold() == key.casefold() for name in data) or not missing_file(self._bot_profile_root(key)):
                    return None
                data[key] = {'name': label, 'enabled': True, 'telegram_owner_id': user_id, 'targets': []}
                self._write_json(self.profiles_path, data)
        return next((profile for profile in self.get_profiles() if profile.key == key), None)

    def bind_telegram_profile(self, profile_key: str, user_id: int, username: str, display_name: str = '') -> list[str]:
        """Attach an existing account to a user; discard only empty duplicate entries."""
        if self.get_worker_status().running:
            raise WorkerBusyError()
        with self._profile_edit_lock, file_lock(self.profiles_path):
            data = self._read_json(self.profiles_path, None)
            if not isinstance(data, dict) or profile_key not in data or is_archived(data[profile_key]):
                raise ValueError('Профиль для объединения не найден.')
            target = data[profile_key]
            if isinstance(target, list):
                target = {'name': profile_key, 'enabled': True, 'targets': target}
            if not isinstance(target, dict) or target.get('telegram_owner_id') not in (None, user_id):
                raise ValueError('У этого профиля уже другой владелец.')
            duplicates = [key for key, raw in data.items() if key != profile_key and isinstance(raw, dict)
                          and raw.get('telegram_owner_id') == user_id]
            for key in duplicates:
                if is_archived(data[key]):
                    raise ValueError('Сначала восстановите удалённый профиль владельца Telegram.')
                browser = self._bot_profile_root(key) / 'browser'
                user_data = browser / 'user_data'
                if (self._extract_targets(data[key]) or self.profile_login_confirmed(key)
                        or (browser / LOGIN_PENDING).exists() or (user_data.exists() and any(user_data.iterdir()))):
                    raise ValueError('Другой личный профиль уже настроен. Автоматическое объединение отменено.')
            nick = '@' + username if username else display_name or 'Telegram'
            target['telegram_owner_id'] = user_id
            if not target.get('custom_name'):
                target['name'] = f'{profile_key} · {nick} · {user_id}'
            data[profile_key] = target
            for key in duplicates:
                del data[key]  # The directories are retained; no cookies/state are moved or deleted.
            self._write_json(self.profiles_path, data)
        if self._active_profile_name() in duplicates:
            self.set_active_profile_key(profile_key)
        return duplicates

    def set_active_profile_key(self, profile_key: str) -> ProfileEntry:
        key = str(profile_key or "").strip()
        with file_lock(self.control_dir / 'worker_launch'):
            if not any(item.key == key for item in self.get_profiles()):
                raise ValueError(f"Unknown profile: {key}")
            self.update_control_state({"active_profile": key})
            return next(item for item in self.get_profiles() if item.key == key)

    def toggle_profile(self, index: int) -> ProfileEntry:
        with file_lock(self.profiles_path):
            return self._toggle_profile_locked(index)

    def _toggle_profile_locked(self, index: int) -> ProfileEntry:
        payload = self._read_json(self.profiles_path, {})
        profiles = self.get_profiles()
        if index < 0 or index >= len(profiles):
            raise IndexError("profile index out of range")
        profile = profiles[index]
        raw = profile_record(payload, profile.key, update=True)
        raw["enabled"] = not profile.enabled
        self._write_json(self.profiles_path, payload)
        return self.get_profiles()[index]

    def toggle_profile_key(self, profile_key: str) -> ProfileEntry:
        return self._change_profile_enabled(profile_key, None)

    def set_profile_enabled(self, profile_key: str, enabled: bool) -> ProfileEntry:
        """Repeating the same enable/disable request must not reverse the first one."""
        if not isinstance(enabled, bool):
            raise ValueError('Укажите, должен ли профиль быть включён.')
        return self._change_profile_enabled(profile_key, enabled)

    def _change_profile_enabled(self, profile_key: str, enabled: bool | None) -> ProfileEntry:
        key = str(profile_key or "").strip()
        # A concurrent edit can change the order of profiles. Resolve the index
        # under the same lock as the write, including for legacy list files.
        with file_lock(self.profiles_path):
            for index, profile in enumerate(self.get_profiles()):
                if profile.key == key:
                    if profile.enabled == enabled:
                        return profile
                    return self._toggle_profile_locked(index)
        raise ValueError(f"Unknown profile: {key}")

    def _get_profile_state_dir(self, profile_key: str | None = None) -> Path:
        """Return the state dir for a profile (profiles/<key>/state/)."""
        if profile_key is None:
            state = self.get_control_state()
            profile_key = str(state.get("active_profile") or "default")
        return self._bot_profile_root(profile_key) / 'state'

    def _iter_target_state_paths(self, target_name: str, profile_key: str | None = None) -> dict[str, list[Path]]:
        """Return candidate state files for the target.

        Keys are derived exactly like the runtime does so UI actions affect the
        same files that ``StateStore`` reads and writes.
        """
        state_dir = self._get_profile_state_dir(profile_key)
        keys = target_state_keys(target_name)
        return {
            'last_send': [state_dir / f'last_send_{key}.txt' for key in keys],
            'stats': [state_dir / f'stats_{key}.txt' for key in keys],
        }

    def get_target_state(
        self,
        target_name: str,
        profile_key: str | None = None,
        *,
        cooldown_hours: float | None = None,
    ) -> dict[str, Any]:
        """Read runtime state for a target using the same file rules as worker."""
        import time

        paths = self._iter_target_state_paths(target_name, profile_key)

        last_send_at: float | None = None

        invalid_time = None
        try:
            last_send_at = read_last_send(paths['last_send'])
        except InvalidSendTime as exc:
            invalid_time = exc

        try:
            _, streak_count, streak_date = read_streak_stats(paths['stats'])
        except OSError:
            streak_count, streak_date = None, ''

        if cooldown_hours is None:
            cooldown_hours = self.get_control_state().get('cooldown_hours')
        cooldown_total_s = cooldown_seconds(cooldown_hours)
        cooldown_left_h: float = 0.0
        cooldown_left_s: int = 0
        next_send_at: float | None = None
        if last_send_at is not None:
            cooldown_left_s = remaining_seconds(last_send_at, cooldown_total_s, time.time())
            cooldown_left_h = cooldown_left_s / 3600
            next_send_at = last_send_at + cooldown_total_s

        existing_last_send = [str(path) for path in paths['last_send'] if path.exists()]
        existing_stats = [str(path) for path in paths['stats'] if path.exists()]
        delivery_guard = read_send_guard(
            self._recipient_guard_path(profile_key, target_name)
        )
        delivery_unconfirmed = invalid_time is not None or (delivery_guard or {}).get('status') == 'unconfirmed'
        reviewed = False
        if delivery_guard and delivery_guard['status'] in {'sent', 'reviewed'}:
            until = guard_deadline(delivery_guard, send_guard_seconds())
            now = time.time()
            reviewed = delivery_guard['status'] == 'reviewed' and until > now
            if until > max(next_send_at or 0, now):
                next_send_at = until
                cooldown_left_s = math.ceil(until - now)
                cooldown_left_h = cooldown_left_s / 3600
        cooldown_progress = 100.0 - cooldown_left_s / cooldown_total_s * 100.0

        return {
            'last_send_at': last_send_at,
            'streak_count': streak_count,
            'streak_date': streak_date,
            'cooldown_left_h': round(cooldown_left_h, 2),
            'cooldown_left_s': cooldown_left_s,
            'cooldown_total_s': cooldown_total_s,
            'cooldown_progress_percent': round(max(0.0, min(100.0, cooldown_progress)), 1),
            'cooldown_left_text': self._format_seconds_short(cooldown_left_s),
            'next_send_at': next_send_at,
            'next_send_at_text': time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(next_send_at)) if next_send_at else '',
            'ready': cooldown_left_s <= 0 and not delivery_unconfirmed,
            'delivery_unconfirmed': delivery_unconfirmed,
            'can_review_delivery': delivery_unconfirmed and invalid_time is None and bool((delivery_guard or {}).get('revision')),
            'reviewed_pause': reviewed,
            'guard_revision': self._review_revision(delivery_guard, invalid_time),
            'state_files': {
                'last_send': existing_last_send,
                'stats': existing_stats,
            },
        }

    @staticmethod
    def _format_seconds_short(seconds: int) -> str:
        seconds = max(0, int(seconds))
        if not seconds:
            return 'сейчас'
        hours, minutes = divmod(seconds // 60, 60)
        parts = [f'{hours} ч'] if hours else []
        if minutes:
            parts.append(f'{minutes} мин')
        return ' '.join(parts) or 'меньше минуты'

    @staticmethod
    def _review_revision(guard, invalid_time):
        guard = guard or {}
        if guard.get('status') == 'unconfirmed' and not guard.get('revision'):
            return ''
        if invalid_time is not None and not invalid_time.revision:
            return ''
        return guard.get('revision', '') + ('.' + invalid_time.revision if invalid_time is not None else '')

    @contextmanager
    def displayed_target(self, profile_key: str, name: str, url: str):
        """Keep the displayed recipient stable until its state has been updated."""
        if not profile_key:
            raise ValueError('Выберите профиль адресата.')
        with self._locked_profile_edit():
            record = profile_record(self._read_json(self.profiles_path, {}), profile_key)
            matches = [t for t in self._extract_targets(record)
                       if str(t.get('name') or t.get('url') or '').strip() == name]
            if len(matches) != 1 or str(matches[0].get('url') or '') != url:
                raise ValueError('Адресат изменился. Обновите список и проверьте профиль.')
            yield

    def _check_target_profile(self, profile_key: str | None) -> None:
        # Low-level state tools also support folders left by earlier versions.
        key = (profile_key or self._active_profile_name()).strip().casefold()
        profiles = self._read_json(self.profiles_path, None)
        if isinstance(profiles, list):
            profiles = legacy_profile_mapping(profiles)
        if not isinstance(profiles, dict):
            if missing_file(self.profiles_path):
                return
            raise DamagedSettings(self.profiles_path)
        if any(name.casefold() == key and is_archived(raw) for name, raw in profiles.items()):
            raise ValueError('Профиль удалён. Сначала восстановите его.')

    def confirm_visible_message(self, target_name: str, profile_key: str, reviewed_guard: str) -> float:
        """A manual review protects the interval. It is not a TikTok receipt or a streak update."""
        with file_lock(self.control_dir / 'worker_launch'):
            self._check_target_profile(profile_key)
            if self.get_worker_status().running:
                raise WorkerBusyError('Дождитесь окончания отправки или проверки и обновите страницу.')
            state = self.get_target_state(target_name, profile_key)
            if not state['can_review_delivery'] or not reviewed_guard or reviewed_guard != state['guard_revision']:
                raise ValueError('Результат изменился. Обновите список и снова проверьте чат.')
            path = self._recipient_guard_path(profile_key, target_name)
            now = time.time()
            until = now + max(send_guard_seconds(), state['cooldown_total_s'])
            atomic_write_text(path, json.dumps({'status': 'reviewed', 'reviewed_at': now, 'until': until}))
            append_event(self._profile_logs_dir(profile_key) / LOG_NAME,
                         f'[{target_name}] Пользователь нашёл сообщение в чате. Включена пауза до '
                         + time.strftime('%d.%m.%Y %H:%M', time.localtime(until)) + '.')
            return until

    def reset_target_cooldown(self, target_name: str, profile_key: str | None = None, *,
                              reviewed_guard: str = '') -> tuple[int, str]:
        with file_lock(self.control_dir / 'worker_launch'):
            self._check_target_profile(profile_key)
            if self.get_worker_status().running:
                raise WorkerBusyError('Дождитесь окончания отправки или проверки и обновите страницу.')
            return self._reset_target_locked(target_name, profile_key, reviewed_guard)

    def _reset_target_locked(self, target_name, profile_key, reviewed_guard):
        guard_path = self._recipient_guard_path(profile_key, target_name)
        guard = read_send_guard(guard_path) or {}
        if guard.get('status') == 'reviewed' and guard_deadline(guard, send_guard_seconds()) > time.time():
            raise ValueError('После проверки чата действует пауза до следующей отправки.')
        cleared_guard = guard.get('status') == 'unconfirmed'
        # Согласие относится к одной конкретной попытке, даже если окно давно открыто.
        paths = self._iter_target_state_paths(target_name, profile_key)['last_send']
        invalid_time = None
        try:
            read_last_send(paths)
        except InvalidSendTime as exc:
            invalid_time = exc
        if (cleared_guard or invalid_time is not None or reviewed_guard) and (
                not reviewed_guard or reviewed_guard != self._review_revision(guard, invalid_time)):
            raise ValueError('Обновите страницу и проверьте чат TikTok перед новой попыткой.')
        if cleared_guard:
            guard_path.unlink(missing_ok=True)
        for path in paths:
            if path.exists():
                try:
                    path.unlink()
                except FileNotFoundError:
                    return 0, ''
                return 1, str(path)
        return (1, str(guard_path)) if cleared_guard else (0, '')

    def set_target_streak(self, target_name: str, new_count: int, profile_key: str | None = None,
                          *, expected_count=_UNCHECKED_STREAK) -> tuple[int, str]:
        if type(new_count) is not int or not 0 <= new_count <= 1_000_000:
            raise ValueError('Введите целое число от 0 до 1000000.')
        with file_lock(self.control_dir / 'worker_launch'):
            self._check_target_profile(profile_key)
            with file_lock(self._iter_target_state_paths(target_name, profile_key)['stats'][0]):
                return self._set_target_streak_locked(target_name, new_count, profile_key, expected_count)

    def _set_target_streak_locked(self, target_name: str, new_count: int,
                                  profile_key: str | None, expected_count) -> tuple[int, str]:
        """Preserve the day marker unless today's send missed the counter update."""
        import datetime

        paths = self._iter_target_state_paths(target_name, profile_key)
        path, count, date = read_streak_stats(paths['stats'])
        if expected_count is not _UNCHECKED_STREAK and (
                type(expected_count) is not type(count) or expected_count != count):
            raise ValueError('Серия уже изменилась. Откройте её заново и проверьте число дней.')
        target_path = path or paths['stats'][0]
        today = datetime.date.today()
        marker = date or today.isoformat()
        if marker != today.isoformat():
            try:
                sent_at = read_last_send(paths['last_send'])
                if sent_at is not None and datetime.date.fromtimestamp(sent_at) == today:
                    marker = today.isoformat()
            except InvalidSendTime:
                # A damaged timestamp never proves a send and is handled separately.
                pass
        if count == new_count and date == marker:
            return 0, str(target_path)
        payload = f'{int(new_count)}|{marker}'
        with file_lock(target_path):
            atomic_write_text(target_path, payload)
        return 1, str(target_path)

    def _message_pool_version(self) -> tuple[int, int, int] | None:
        try:
            info = self.message_pool_path.stat()
        except FileNotFoundError:
            return None
        return info.st_ino, info.st_size, info.st_mtime_ns

    def get_message_pool_stats(self) -> dict[str, Any]:
        version = self._message_pool_version()
        if version is None:
            return message_pool_stats("", exists=False)
        raw = self.get_message_pool_text()
        stats = message_pool_stats(raw, exists=True)
        self._shared_message_count = (version, stats['count'])
        return stats

    def normalize_message_pool_text(self, text: str) -> str:
        return message_pool_payload(str(text or ''), normalize=True)

    def get_message_pool_text(self) -> str:
        try:
            return read_text(self.message_pool_path)
        except FileNotFoundError:
            return self.DEFAULT_MESSAGE_POOL

    def get_message_pool_snapshot(self) -> dict[str, Any]:
        # Сохраняем в версии также комментарии, пустые строки и дубликаты.
        text = self.get_message_pool_text()
        return {'text': text, 'stats': message_pool_stats(text),
                'revision': messages_revision('pool', [text])}

    def save_message_pool_text_raw(self, text: str, *, expected_revision: str | None = None,
                                   backup: bool = False) -> dict[str, Any]:
        payload = message_pool_payload(str(text or ''))
        with file_lock(self.control_dir / 'worker_launch'), file_lock(self.message_pool_path):
            if self.get_worker_status().running:
                raise WorkerBusyError('Дождитесь окончания отправки или проверки, затем сохраните общий текст.')
            previous = self.get_message_pool_text() if expected_revision is not None or backup else None
            if expected_revision is not None and expected_revision != messages_revision('pool', [previous]):
                raise ValueError('Общий текст уже изменён. Сохраните копию черновика и заново откройте общий набор.')
            if previous != payload or missing_file(self.message_pool_path):
                if backup:
                    self.create_message_pool_backup(previous)
                atomic_write_text(self.message_pool_path, payload)
        return {**message_pool_stats(payload), 'revision': messages_revision('pool', [payload])}

    def create_message_pool_backup(self, text: str | None = None) -> Path:
        backup_dir = self.base_dir / "backups" / "message_pool"
        # Manual drafts and automatic pre-save copies share the same filename sequence.
        with file_lock(self.message_pool_path):
            payload = self.get_message_pool_text() if text is None else str(text)
            stamp = time.strftime("%Y%m%d_%H%M%S")
            target = backup_dir / f"message_pool_{stamp}.txt"
            counter = 1
            while not missing_file(target):
                target = backup_dir / f"message_pool_{stamp}_{counter}.txt"
                counter += 1
            atomic_write_text(target, payload.replace("\r\n", "\n"))
            return target

    def get_profile_messages(self, profile_key: str) -> dict[str, Any]:
        record = profile_record(self._read_json(self.profiles_path, {}), profile_key)
        source, values = effective_messages(record, self.get_message_pool_text)
        return profile_message_snapshot(profile_key, source, values)

    def save_profile_messages(self, profile_key: str, text: str = '', *, use_shared: bool = False,
                              expected_revision: str | None = None,
                              expected_shared_revision: str | None = None) -> dict[str, Any]:
        values = None if use_shared else message_lines(text)
        # Блокируем запуск до сохранения и отмены старой заявки. revision защищает
        # от перезаписи правок, внесённых через другое окно или Telegram.
        with self._locked_profile_edit():
            if self.get_profile_worker_status(profile_key).running:
                raise WorkerBusyError('Дождитесь окончания отправки или проверки этого профиля, затем сохраните текст.')
            current = self.get_profile_messages(profile_key)
            if expected_revision is not None and current['revision'] != expected_revision:
                raise ValueError('Сообщения уже изменены. Сравните черновик с сохранённым текстом.')
            # A normalized draft can equal the saved set. Do not invalidate
            # queued work unless the effective text or its source changes.
            if (use_shared and current['source'] == 'shared'
                    or values is not None and current['source'] == 'personal' and current['text'] == '\n'.join(values)):
                return {**current, 'cancelled_jobs': 0}
            payload = self._read_json(self.profiles_path, {})
            record = profile_record(payload, profile_key, update=True)
            previous = record.get('message_settings')
            settings = dict(previous) if isinstance(previous, dict) else {}
            settings['source'] = 'shared' if use_shared else 'personal'
            if values is None:
                # Read before switching. A busy shared file must not erase a usable personal set.
                shared = self.get_message_pool_text()
                if expected_shared_revision is not None and expected_shared_revision != messages_revision('pool', [shared]):
                    raise ValueError('Общий набор изменился. Проверьте его и подтвердите переход заново.')
                values = shared_message_lines(shared)
                if not values:
                    raise ValueError('В общем наборе нет сообщений. Личный текст сохранён без изменений.')
                settings.pop('messages', None)
            else:
                settings['messages'] = values
            record['message_settings'] = settings
            self._write_json(self.profiles_path, payload)
            return {**profile_message_snapshot(profile_key, settings['source'], values),
                    **self._cancel_after_profile_edit(profile_key)}

    def _cancel_after_profile_edit(self, profile_key: str) -> dict[str, Any]:
        # The profile is already committed. Dispatch independently rechecks both
        # the recipients and messages, even if removing an old job fails here.
        try:
            return {'cancelled_jobs': self.worker_queue().cancel(profile_key)}
        except (OSError, ValueError):
            return {'queue_update_failed': True}

    def remove_target(self, profile_key: str, target_index: int, *, expected_name: str,
                      expected_url: str | None = None) -> dict[str, Any]:
        with self._locked_profile_edit():
            if self.get_profile_worker_status(profile_key).running:
                raise WorkerBusyError('Дождитесь окончания отправки или проверки этого профиля, затем удалите адресата.')
            payload = self._read_json(self.profiles_path, {})
            record = profile_record(payload, profile_key, update=True)
            targets = record.get('targets')
            if not isinstance(targets, list) or not 0 <= target_index < len(targets):
                raise ValueError('Адресат больше не существует. Обновите список.')
            target = targets[target_index]
            if target.get('name') != expected_name or target.get('url') != expected_url:
                raise ValueError('Адресат уже изменён. Обновите список.')
            self._remember_recipient_hold(profile_key, target)
            targets.pop(target_index)
            self._write_json(self.profiles_path, payload)
            return {'removed': True, **self._cancel_after_profile_edit(profile_key)}
