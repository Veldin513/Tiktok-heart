"""Desktop setup for a BotFather bot. Never returns stored credentials to the UI."""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import ssl
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from yara_app.fileio import atomic_write_text, file_lock, read_json
from yara_app.https import verified_context

TOKEN_PATTERN = re.compile(r"\d{5,16}:[A-Za-z0-9_-]{20,200}\Z")
ACCESS_CONFIRMATION_SECONDS = 600


def parse_chat_ids(value: Any) -> list[int]:
    if isinstance(value, str):
        value = re.split(r"[,;\s]+", value.strip()) if value.strip() else []
    if not isinstance(value, list):
        raise ValueError('Укажите Telegram ID числами через запятую или с новой строки.')
    result = set()
    for item in value:
        if isinstance(item, bool) or not re.fullmatch(r'-?\d{1,16}', str(item)) or int(item) == 0:
            raise ValueError('Telegram ID должен быть ненулевым целым числом.')
        result.add(int(item))
    return sorted(result)


def access_scope(user_id: int, allowed: set[int], admins: set[int], owners: dict) -> tuple[bool, bool, frozenset[str]]:
    """Only invalidate a role confirmation when this person's access changed."""
    profiles = frozenset(key for key, ids in owners.items() if user_id in parse_chat_ids(ids))
    return user_id in allowed or user_id in admins, user_id in admins, profiles


class ProfileAccess:
    """Parse shared Telegram settings once per read, never across queue operations."""

    def __init__(self, config: dict):
        if not isinstance(config, dict) or not isinstance(config.get('profile_owners') or {}, dict):
            raise ValueError('Не удалось проверить доступ. Проверьте настройки Telegram.')
        self.allowed = set(parse_chat_ids(config.get('allowed_chat_ids', [])))
        self.admins = (set(parse_chat_ids(config['admin_chat_ids']))
                       if 'admin_chat_ids' in config else self.allowed)
        self._owners = config.get('profile_owners') or {}
        self._grants = config.get('queue_grants', {})

    def owners(self, profile: str | None) -> set[int]:
        return self.allowed.intersection(parse_chat_ids(self._owners.get(profile, [])))

    def queue_grant(self, profile: str, actor: int) -> str | None:
        """Return the revision, absent on unchanged legacy grants."""
        owners = self.owners(profile)
        if type(actor) is not int or actor <= 0 or (actor not in self.admins and actor not in owners):
            raise PermissionError('Доступ к профилю изменился. Запуск из очереди отменён.')
        key = str(actor) if actor in self.admins else f'{actor}:{profile}'
        if not isinstance(self._grants, dict) or not isinstance(self._grants.get(key, ''), str):
            raise ValueError('Не удалось проверить доступ. Проверьте настройки Telegram.')
        return self._grants.get(key)


def profile_chat_ids(config: dict, profile: str | None) -> set[int]:
    """Current private chats with access to this profile, including administrators."""
    access = ProfileAccess(config)
    return {chat for chat in access.admins | access.owners(profile) if chat > 0}


class TelegramSetup:
    def __init__(self, adapter):
        self.adapter = adapter
        self.path = adapter.telegram_config_path

    def _read(self) -> dict:
        data = read_json(self.path, {})
        if not isinstance(data, dict):
            raise ValueError('Некорректный конфиг Telegram. Исходный файл сохранён.')
        return data

    def public_settings(self) -> dict:
        return self._public_settings(self._read())

    @staticmethod
    def _public_settings(data: dict) -> dict:
        token = str(data.get('token') or '').strip()
        allowed = parse_chat_ids(data.get('allowed_chat_ids', []))
        admins = parse_chat_ids(data.get('admin_chat_ids', allowed))
        revision = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
        return {'revision': revision, 'token_configured': bool(TOKEN_PATTERN.fullmatch(token)),
                'allowed_chat_ids': allowed, 'admin_chat_ids': admins,
                'profile_owners': data.get('profile_owners') or {},
                'admin_name': str(data.get('admin_name') or 'Admin')}

    def _require_stopped(self):
        if self.adapter.get_telegram_bot_status().running:
            raise ValueError('Сначала нажмите «Выключить бота».')

    @staticmethod
    def _reinvite_permissions(config: dict) -> dict[str, list[int]]:
        # A Windows folder can have different spellings in old lists and backups.
        eligible = {}
        for key, ids in (config.get('profile_reinvite_ids') or {}).items():
            folded = key.casefold()
            values = parse_chat_ids(ids)
            if folded in eligible:
                values = sorted(set(values).intersection(eligible[folded]))
            eligible[folded] = values
        return eligible

    @classmethod
    def _replace_access(cls, config: dict, owners: dict, allowed: set[int], admins: set[int], *,
                        bot_changed: bool = False) -> None:
        before = set(parse_chat_ids(config.get('allowed_chat_ids', [])))
        prior_admins = set(parse_chat_ids(config.get('admin_chat_ids', list(before))))
        before.update(prior_admins)
        current = allowed | admins
        changed = (before ^ current) | (prior_admins ^ admins)
        # A waiting job can outlive a button. Keep a revision only for each
        # active grant. A second profile must not invalidate the first one.
        previous_grants = config.get('queue_grants', {})
        if not isinstance(previous_grants, dict):
            raise ValueError('Не удалось прочитать права очереди Telegram.')
        grants = {}

        def keep_grant(key, unchanged):
            if bot_changed or not unchanged:
                grants[key] = secrets.token_hex(12)
            elif key in previous_grants:
                grants[key] = previous_grants[key]

        for uid in admins:
            keep_grant(str(uid), uid in prior_admins)
        old_owners = config.get('profile_owners') or {}
        # Revoking access can be undone by an invitation. Explicitly removing
        # an assignment while the user is still allowed requires a new grant.
        eligible = cls._reinvite_permissions(config)
        occupied = set()
        for key in old_owners.keys() | owners.keys():
            previous = set(parse_chat_ids(old_owners.get(key, []))) & before
            assigned = set(parse_chat_ids(owners.get(key, []))) & current
            changed.update(previous ^ assigned)
            for uid in assigned - admins:
                keep_grant(f'{uid}:{key}', uid in previous and uid not in prior_admins)
            if assigned:
                occupied.add(key.casefold())
            elif previous:
                # Legacy grants outside the previous allowlist cannot be revived.
                eligible[key.casefold()] = sorted(previous - current)
        for key in occupied:
            eligible.pop(key, None)
        if eligible:
            config['profile_reinvite_ids'] = eligible
        else:
            config.pop('profile_reinvite_ids', None)
        if grants:
            config['queue_grants'] = grants
        else:
            config.pop('queue_grants', None)
        # A confirmation must not survive a revoke followed by a new grant
        # even if the final rights match. Expire this history with the buttons.
        now = time.time_ns()
        cutoff = now - ACCESS_CONFIRMATION_SECONDS * 1_000_000_000
        recent = {key: stamp for key, stamp in (config.get('access_changed_ns') or {}).items() if stamp >= cutoff}
        recent.update({str(user_id): now for user_id in changed})
        if recent:
            config['access_changed_ns'] = recent
        else:
            config.pop('access_changed_ns', None)
        config.update(profile_owners=owners, allowed_chat_ids=sorted(current), admin_chat_ids=sorted(admins))

    @classmethod
    def prepare_restored_access(cls, live: Path, staged: Path) -> None:
        """Restore assignments without reviving old queue jobs or button confirmations."""
        restored = read_json(staged)
        if not isinstance(restored, dict) or not isinstance(restored.get('profile_owners') or {}, dict):
            raise ValueError('Не удалось прочитать права Telegram в резервной копии.')
        owners = restored.get('profile_owners') or {}
        allowed = parse_chat_ids(restored.get('allowed_chat_ids', []))
        admins = parse_chat_ids(restored.get('admin_chat_ids', allowed))
        try:
            current = read_json(live, {})
            cls._replace_access(current, owners, set(allowed), set(admins),
                                bot_changed=current.get('token') != restored.get('token'))
        except (ValueError, TypeError, AttributeError):
            # Damaged live settings cannot establish continuity of a grant.
            current = {}
            cls._replace_access(current, owners, set(allowed), set(admins))
        fields = ('queue_grants', 'access_changed_ns')
        if any(restored.get(name) != current.get(name) for name in fields):
            for name in fields:
                restored.pop(name, None)
                if name in current:
                    restored[name] = current[name]
            atomic_write_text(staged, json.dumps(restored, ensure_ascii=False, indent=2) + '\n')

    def _restore_invited_profiles(self, config: dict, owners: dict, invited: set[int]) -> None:
        """Only an explicit invitation can restore an unassigned personal profile."""
        if not invited:
            return
        # Older configurations can retain grants for IDs no longer on the
        # allowlist. Reinviting a person must not reactivate those grants.
        for key, ids in owners.items():
            owners[key] = [item for item in parse_chat_ids(ids) if item not in invited]
        candidates = {}
        for profile in self.adapter.get_profiles():
            source = profile.raw.get('source')
            creator = source.get('telegram_owner_id') if isinstance(source, dict) else None
            if type(creator) is int and creator in invited:
                candidates.setdefault(creator, []).append(profile.key)
        eligible = self._reinvite_permissions(config)
        occupied = {key.casefold() for key, ids in owners.items() if ids}
        for user_id, keys in candidates.items():
            if len(keys) != 1 or keys[0].casefold() in occupied:
                continue
            key = keys[0]
            # Older settings have no history for a released personal profile.
            if key.casefold() not in eligible or user_id in eligible[key.casefold()]:
                owners[key] = [user_id]
                occupied.add(key.casefold())

    def save(self, payload: dict) -> dict:
        self._require_stopped()
        with file_lock(self.path):
            data = self._read()
            if 'revision' in payload and payload['revision'] != self._public_settings(data)['revision']:
                raise ValueError('Настройки изменились. Загрузите их заново и проверьте список доступа.')
            token = str(payload.get('token') or data.get('token') or '').strip()
            if not TOKEN_PATTERN.fullmatch(token):
                raise ValueError('Введите токен, полученный от BotFather.')
            ids = parse_chat_ids(payload.get('allowed_chat_ids', data.get('allowed_chat_ids', [])))
            admins = parse_chat_ids(payload.get('admin_chat_ids', data.get('admin_chat_ids', ids)))
            if not admins or any(item <= 0 for item in admins):
                raise ValueError('Укажите хотя бы один положительный ID администратора из личного чата.')
            owners = dict(data.get('profile_owners') or {})
            if 'profile_owners' in payload:
                raw_owners = payload['profile_owners']
                if not isinstance(raw_owners, dict):
                    raise ValueError('Некорректный список владельцев профилей.')
                active, archived = self.adapter.get_profiles_with_archived()
                keys = {profile.key for profile in active}
                # Hidden rows must survive saving the visible list. Revoking a user
                # still removes all their assignments in the allowlist pass below.
                owners = {p.key: owners[p.key] for p in archived if p.key in owners}
                for key, raw_ids in raw_owners.items():
                    if key not in keys:
                        if key in owners and parse_chat_ids(raw_ids) == parse_chat_ids(owners[key]):
                            continue
                        raise ValueError('Выбранный профиль больше не существует. Обновите список.')
                    owner_ids = parse_chat_ids(raw_ids)
                    if any(item <= 0 for item in owner_ids):
                        raise ValueError('Владельцу профиля нужен ID из личного чата.')
                    if owner_ids:
                        owners[key] = owner_ids
            ids = sorted(set(ids) | set(admins))
            if 'profile_owners' not in payload:
                previous = self._public_settings(data)
                invited = set(ids) - set(previous['allowed_chat_ids']) - set(previous['admin_chat_ids'])
                self._restore_invited_profiles(data, owners, invited)
            owners = {key: [item for item in parse_chat_ids(owner_ids) if item in ids]
                      for key, owner_ids in owners.items()}
            owners = {key: owner_ids for key, owner_ids in owners.items() if owner_ids}
            admin = str(payload.get('admin_name', data.get('admin_name', 'Admin'))).strip()
            if not 1 <= len(admin) <= 80:
                raise ValueError('Имя владельца должно содержать от 1 до 80 символов.')
            self._replace_access(data, owners, set(ids), set(admins), bot_changed=token != data.get('token'))
            data.update(token=token, admin_name=admin,
                        state_file='control/telegram_bot_v2_state.json')
            atomic_write_text(self.path, json.dumps(data, ensure_ascii=False, indent=2) + '\n')
            return self._public_settings(data)

    def _call(self, method: str, payload: dict, token: str = '', *, photo_path: Path | None = None):
        token = (token or str(self._read().get('token') or '')).strip()
        if not TOKEN_PATTERN.fullmatch(token):
            raise ValueError('Сначала вставьте токен BotFather.')
        body = json.dumps(payload).encode()
        content_type = 'application/json'
        if photo_path is not None:
            if method != 'sendPhoto':
                raise ValueError('Вложение поддерживается только для отправки фото.')
            with Path(photo_path).open('rb') as photo:
                image = photo.read(8 * 1024 * 1024 + 1)
            if not image.startswith(b'\x89PNG\r\n\x1a\n') or len(image) > 8 * 1024 * 1024:
                raise ValueError('Скриншот должен быть PNG размером до 8 МБ.')
            boundary = 'TikTokHeart' + secrets.token_hex(16)
            chunks = []
            for key, value in payload.items():
                if key not in {'chat_id', 'caption', 'reply_markup'}:
                    raise ValueError('Неизвестный параметр вложения.')
                if key == 'reply_markup':
                    value = json.dumps(value, ensure_ascii=False)
                chunks.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode())
            chunks += [f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; filename="error.png"\r\nContent-Type: image/png\r\n\r\n'.encode(),
                       image, f'\r\n--{boundary}--\r\n'.encode()]
            body = b''.join(chunks)
            content_type = f'multipart/form-data; boundary={boundary}'
        request = urllib.request.Request(f'https://api.telegram.org/bot{token}/{method}',
                                         data=body, headers={'Content-Type': content_type})
        try:
            with urllib.request.urlopen(request, timeout=10, context=verified_context()) as response:
                data = json.loads(response.read(1024 * 1024))
        except urllib.error.HTTPError as exc:
            messages = {401: 'Токен не принят Telegram.', 404: 'Токен не принят Telegram.',
                        409: 'У бота включён webhook или запущен другой экземпляр polling. Остановите его.'}
            raise ValueError(messages.get(exc.code, f'Telegram вернул HTTP {exc.code}.')) from None
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, ssl.SSLCertVerificationError):
                raise ValueError('Не удалось проверить сертификат Telegram. Обновите зависимости приложения и проверьте дату Windows.') from None
            raise ValueError('Не удалось подключиться к Telegram. Проверьте соединение и повторите.') from None
        except (OSError, ValueError):
            raise ValueError('Не удалось получить ответ Telegram. Проверьте соединение и повторите.') from None
        if not isinstance(data, dict) or not data.get('ok'):
            raise ValueError('Telegram отклонил запрос. Проверьте токен и настройки бота.')
        return data.get('result')

    def check(self, token: str = '') -> dict:
        user = self._call('getMe', {}, token)
        return {'username': str(user.get('username') or ''), 'name': str(user.get('first_name') or '')}

    def test_notification(self, revision: str) -> dict:
        data = self._read()
        if self._public_settings(data)['revision'] != revision:
            raise ValueError('Настройки изменились. Загрузите их заново и проверьте список доступа.')
        ids = parse_chat_ids(data.get('allowed_chat_ids', []))
        if not ids:
            raise ValueError('Сначала сохраните разрешённый Telegram ID.')
        token = str(data.get('token') or '').strip()
        if not TOKEN_PATTERN.fullmatch(token):
            raise ValueError('Сначала вставьте токен BotFather.')
        text = ('🔧 Проверка TikTok Heart: связь с Telegram работает.\n'
                'Это тестовое уведомление. TikTok не запускался, сообщения в TikTok не отправлялись.')
        for delivered, chat_id in enumerate(ids):
            # Do not hold the settings lock during a network call. Stop at any change
            # and never switch to a different bot between the check and the call.
            try:
                if delivered and self._read() != data:
                    return {'delivered_count': delivered, 'total_count': len(ids), 'interrupted': 'settings_changed'}
                result = self._call('sendMessage', {'chat_id': chat_id, 'text': text}, token)
                if not isinstance(result, dict) or not result.get('message_id'):
                    raise ValueError('Telegram не подтвердил доставку теста.')
            except (OSError, ValueError):
                if not delivered:
                    raise
                return {'delivered_count': delivered, 'total_count': len(ids), 'interrupted': 'unconfirmed'}
        return {'delivered_count': len(ids)}

    def ensure_user_profile(self, user_id: int, username: str, display_name: str = ''):
        with file_lock(self.path):
            config = self._read()
            allowed = parse_chat_ids(config.get('allowed_chat_ids', []))
            admins = parse_chat_ids(config.get('admin_chat_ids', allowed))
            if user_id not in set(allowed) | set(admins):
                raise PermissionError('Администратор ещё не разрешил этому ID доступ.')
            owners = dict(config.get('profile_owners') or {})
            owned_keys = {key for key, ids in owners.items() if user_id in parse_chat_ids(ids)}
            profile = self.adapter.ensure_telegram_profile(user_id, username, display_name, owned_keys=owned_keys)
            if profile is None or profile.key in owned_keys:
                return profile
            owners[profile.key] = [user_id]
            self._replace_access(config, owners, set(allowed), set(admins))
            atomic_write_text(self.path, json.dumps(config, ensure_ascii=False, indent=2) + '\n')
        return profile

    def change_access(self, actor_id: int, user_id: int, role: str, *, expected_scope=None, issued_ns=None) -> None:
        if user_id <= 0 or role not in {'admin', 'user', 'revoke'}:
            raise ValueError('Нужен положительный Telegram ID пользователя.')
        with file_lock(self.path):
            config = self._read()
            allowed = set(parse_chat_ids(config.get('allowed_chat_ids', [])))
            admins = set(parse_chat_ids(config.get('admin_chat_ids', list(allowed))))
            if actor_id not in admins:
                raise PermissionError('Доступ может менять только администратор.')
            owners = dict(config.get('profile_owners') or {})
            recent = config.get('access_changed_ns') or {}
            if ((expected_scope is not None and expected_scope != access_scope(user_id, allowed, admins, owners))
                    or (issued_ns is not None and any(recent.get(str(uid), 0) > issued_ns for uid in (actor_id, user_id)))):
                raise ValueError('Подтверждение устарело. Права изменились. Выберите пользователя заново.')
            if role != 'revoke' and user_id not in allowed | admins:
                self._restore_invited_profiles(config, owners, {user_id})
            if role == 'admin':
                admins.add(user_id)
                allowed.add(user_id)
            else:
                admins.discard(user_id)
                if not admins:
                    raise ValueError('Нельзя удалить последнего администратора.')
                if role == 'user':
                    allowed.add(user_id)
                else:
                    allowed.discard(user_id)
                    owners = {key: [item for item in parse_chat_ids(values) if item != user_id]
                              for key, values in (config.get('profile_owners') or {}).items()}
            self._replace_access(config, owners, allowed, admins)
            atomic_write_text(self.path, json.dumps(config, ensure_ascii=False, indent=2) + '\n')

    def bind_existing_profile(self, user_id: int, profile_key: str, username: str, display_name: str = '') -> None:
        with file_lock(self.path):
            config = self._read()
            allowed = parse_chat_ids(config.get('allowed_chat_ids', []))
            if user_id not in allowed:
                raise PermissionError('Пользователю не разрешён доступ.')
            removed = self.adapter.bind_telegram_profile(profile_key, user_id, username, display_name)
            owners = {key: ids for key, ids in (config.get('profile_owners') or {}).items() if key not in removed}
            owners[profile_key] = sorted(set(parse_chat_ids(owners.get(profile_key, []))) | {user_id})
            self._replace_access(config, owners, set(allowed), set(parse_chat_ids(config.get('admin_chat_ids', allowed))))
            atomic_write_text(self.path, json.dumps(config, ensure_ascii=False, indent=2) + '\n')

    def discover_chats(self, token: str = '') -> list[dict]:
        self._require_stopped()
        # No offset: preview updates without acknowledging them or running commands.
        updates = self._call('getUpdates', {'timeout': 0, 'limit': 100}, token)
        chats = {}
        for update in updates or []:
            message = update.get('message') or {}
            chat = message.get('chat') or {}
            if chat.get('type') != 'private' or str(message.get('text') or '').split(' ', 1)[0] != '/start':
                continue
            chat_id = int(chat['id'])
            chats[chat_id] = {'id': chat_id, 'name': str(chat.get('first_name') or ''),
                              'username': str(chat.get('username') or '')}
        return list(chats.values())
