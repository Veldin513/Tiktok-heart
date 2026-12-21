from __future__ import annotations

import atexit
import copy
import hashlib
import json
import logging
import os
import time
import urllib.error
import urllib.request
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from threading import Thread
from typing import Any

from yara_app.fileio import atomic_write_text, file_lock, read_json
from yara_app.https import verified_context
from yara_app.journal_writer import JournalHandler, append_event
from yara_app.project_adapter import ProjectAdapter
from yara_app.telegram_errors import POLLING_ISSUES, TERMINAL_ISSUES, TelegramAPIError, record_polling_issue
from yara_app.telegram_login import TelegramLoginControls
from yara_app.telegram_profiles import UNKNOWN_LAUNCH, PersonalProfileControls, profile_token, run_token
from yara_app.telegram_setup import access_scope, parse_chat_ids
from yara_app.worker_queue import launch_revision, resume_token

CONFIG_NAME = "telegram_bot_v2.json"
LOCK_NAME = "telegram_bot_v2.lock"


class _BotReplaced(RuntimeError):
    """The process must not apply updates from its old Telegram session."""


@dataclass(slots=True)
class BotSettings:
    token: str
    allowed_chat_ids: set[int]
    poll_timeout: int = 50
    connect_timeout: int = 65
    page_size: int = 6
    state_file: str = "control/telegram_bot_v2_state.json"
    admin_name: str = "Admin"
    admin_chat_ids: set[int] | None = None
    profile_owners: dict[str, list[int]] = field(default_factory=dict)
    access_changed_ns: dict[str, int] = field(default_factory=dict)


class TelegramAPI:
    def __init__(self, token: str, timeout: int) -> None:
        self.base_url = f"https://api.telegram.org/bot{token}/"
        self.timeout = timeout

    def call(self, method: str, payload: dict[str, Any] | None = None, timeout: int | None = None) -> dict[str, Any]:
        body = json.dumps(payload or {}).encode("utf-8")
        request = urllib.request.Request(
            self.base_url + method,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout or self.timeout, context=verified_context()) as response:
                data = json.loads(response.read(1024 * 1024).decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                error = json.loads(exc.read(65536))
                description = str(error.get('description') or exc.reason)
            except (ValueError, OSError, AttributeError):
                description = str(exc.reason)
            if method == 'getUpdates':
                raise  # Keep polling's conflict/backoff handling.
            raise TelegramAPIError(method, exc.code, description) from None
        if not data.get("ok"):
            raise TelegramAPIError(method, int(data.get('error_code') or 400), str(data.get('description') or 'Request rejected'))
        return data["result"]

    def send_message(self, chat_id: int, text: str, reply_markup: dict[str, Any] | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"chat_id": chat_id, "text": text}
        if reply_markup:
            payload["reply_markup"] = reply_markup
        return self.call("sendMessage", payload)

    def edit_message_text(self, chat_id: int, message_id: int, text: str, reply_markup: dict[str, Any] | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        return self.call("editMessageText", payload)

    def answer_callback(self, callback_query_id: str, text: str | None = None) -> None:
        payload: dict[str, Any] = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = text
        self.call("answerCallbackQuery", payload)

    def get_updates(self, offset: int | None, timeout: int) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {"timeout": timeout}
        if offset is not None:
            payload["offset"] = offset
        return self.call("getUpdates", payload, timeout=timeout + 15)


class MenuBuilder:
    @staticmethod
    def inline(button_rows: list[list[tuple[str, str]]]) -> dict[str, Any]:
        keyboard: list[list[dict[str, str]]] = []
        for row in button_rows:
            keyboard.append([{"text": text, "callback_data": callback} for text, callback in row])
        return {"inline_keyboard": keyboard}

    @classmethod
    def main_inline(cls, *, admin: bool = True) -> dict[str, Any]:
        rows = [[("👤 Все профили" if admin else "👤 Мои профили", "nav:recipients"),
                 ("📋 Очередь", "nav:queue")]]
        if admin:
            rows += [[("▶ Управление", "nav:control"), ("🔑 Пользователи и права", "nav:access")],
                     [("💬 Общие тексты", "nav:messages"), ("🧪 Диагностика", "nav:diag")]]
        rows += [[("📊 Статус", "nav:status"), ("🆔 Мой ID", "nav:myid"), ("❔ Помощь", "nav:help")]]
        return cls.inline(rows)

    @classmethod
    def control(cls, actions: dict[str, str], paused: bool, *, resume=None, dry_run=False) -> dict[str, Any]:
        labels = {"stop": "⏹ Остановить отправку", "start": "▶ Запустить отправку", "restart": "🔁 Перезапуск"}
        if dry_run:
            labels = {"stop": "⏹ Остановить проверку", "start": "▶ Запустить проверку", "restart": "🔁 Перезапустить проверку"}
        rows = [[(labels[op], command)] for op, command in actions.items()]
        if not paused:
            rows.append([("⏸ Общая пауза", "act:pause:on")])
        elif resume is not None:
            rows.append([("▶ Снять общую паузу", f"act:pause:off:{resume or '-'}")])
        rows.append([("⬅ Меню", "nav:main"), ("Обновить", "nav:control")])
        return cls.inline(rows)

    @classmethod
    def profiles(cls, profiles_text_chunk: list[tuple[int, str, bool]], page: int, total_pages: int) -> dict[str, Any]:
        rows: list[list[tuple[str, str]]] = []
        for index, label, enabled in profiles_text_chunk:
            icon = "🟢" if enabled else "⚪"
            rows.append([(f"{icon} {label[:28]}", f"act:profile:toggle:{index}")])

        pager: list[tuple[str, str]] = []
        if page > 0:
            pager.append(("⬅", f"nav:profiles:{page - 1}"))
        pager.append((f"{page + 1}/{total_pages}", "noop"))
        if page < total_pages - 1:
            pager.append(("➡", f"nav:profiles:{page + 1}"))
        rows.append(pager)
        rows.append([("⬅ Назад", "nav:main"), ("♻ Обновить", f"nav:profiles:{page}")])
        return cls.inline(rows)

    @classmethod
    def secondary(cls, route: str = "status") -> dict[str, Any]:
        row = [("⬅ Главное меню", "nav:main")]
        if route != "help":
            row.append(("Обновить", f"nav:{route}"))
        return cls.inline([row])


class TelegramControlBot(TelegramLoginControls, PersonalProfileControls):
    def __init__(self, base_dir: Path | str | None = None) -> None:
        self.adapter = ProjectAdapter(base_dir)
        self.settings = self._load_settings()
        self.api = TelegramAPI(self.settings.token, self.settings.connect_timeout)
        self.state_path = self.adapter.base_dir / 'control' / 'telegram_bot_v2_state.json'
        self.lock_path = self.adapter.control_dir / LOCK_NAME
        self.instance_pid = os.getpid()
        self._lock_acquired = False
        self._instance_lease = None
        self.offset, self.known_chat_ids = self._load_state()
        self.pending_profile_inputs = {}
        self.pending_access_inputs = {}
        self.access_confirmations = {}
        self._running_panels = {}
        self._restoring_menu_for = None
        self.logger = self._configure_logger()
        self._init_login()

    def _configure_logger(self) -> logging.Logger:
        # A global named logger keeps the first project's file even after switching roots.
        logger = logging.Logger("telegram_control_bot_v2", logging.INFO)
        logger.propagate = False
        logger.addHandler(JournalHandler(self.adapter.telegram_log_path))
        return logger

    def _load_settings(self) -> BotSettings:
        path = self.adapter.control_dir / CONFIG_NAME
        if not path.exists():
            raise FileNotFoundError(f"Config not found: {path}")

        payload = read_json(path)
        token = str(payload.get("token") or "").strip()
        if hasattr(self, 'settings') and token != self.settings.token:
            raise _BotReplaced('Настройки Telegram изменились. Старое подключение закрыто.')
        if not token or token == "PUT_YOUR_TELEGRAM_BOT_TOKEN_HERE":
            raise ValueError("Не заполнен token в control/telegram_bot_v2.json")

        allowed = set(parse_chat_ids(payload.get("allowed_chat_ids", [])))
        if not allowed:
            raise ValueError('Укажите allowed_chat_ids: без списка владельцев запуск Telegram закрыт.')
        admins = set(parse_chat_ids(payload.get('admin_chat_ids', list(allowed))))
        if not admins or any(item <= 0 for item in admins):
            raise ValueError('Нужен хотя бы один ID администратора из личного чата.')
        owners = payload.get('profile_owners') or {}
        if not isinstance(owners, dict):
            raise ValueError('Некорректная привязка пользователей к профилям.')
        owners = {str(key): parse_chat_ids(ids) for key, ids in owners.items()}
        changes = payload.get('access_changed_ns', {})
        if not isinstance(changes, dict) or any(type(stamp) is not int or stamp < 0 for stamp in changes.values()):
            raise ValueError('Некорректная история изменений доступа Telegram.')
        return BotSettings(
            token=token,
            allowed_chat_ids=allowed | admins,
            admin_chat_ids=admins,
            profile_owners=owners,
            access_changed_ns=changes,
            poll_timeout=int(payload.get("poll_timeout", 50)),
            connect_timeout=int(payload.get("connect_timeout", 65)),
            page_size=int(payload.get("page_size", 6)),
            state_file=str(payload.get("state_file", "control/telegram_bot_v2_state.json")),
            admin_name=str(payload.get("admin_name", "Admin")),
        )

    def _load_state(self) -> tuple[int | None, set[int]]:
        payload = read_json(self.state_path)
        if payload is None:
            return None, set()
        if not isinstance(payload, dict):
            raise ValueError('Состояние Telegram повреждено. Запуск остановлен, чтобы не повторить старые команды.')
        fingerprint = hashlib.sha256(self.settings.token.encode()).hexdigest()
        if payload.get('token_fingerprint') not in (None, fingerprint):
            return None, set()
        offset = payload.get("offset")
        if offset is not None and (type(offset) is not int or offset < 0):
            raise ValueError('Некорректный offset Telegram. Исходный файл сохранён.')
        chats = set(parse_chat_ids(payload.get('known_chat_ids', [])))
        return offset, chats

    def _try_create_lock_file(self) -> bool:
        lease = file_lock(self.lock_path, timeout=0)
        try:
            lease.__enter__()
        except TimeoutError:
            return False
        existing_pid = self.adapter._read_pid_file(self.lock_path)
        if (existing_pid and existing_pid not in (self.instance_pid, os.getppid())
                and self.adapter._pid_matches_script(existing_pid, self.adapter.telegram_script_path)):
            lease.__exit__(None, None, None)
            return False
        try:
            atomic_write_text(self.lock_path, json.dumps({'pid': self.instance_pid, 'updated_at': time.time()}))
        except Exception:
            lease.__exit__(None, None, None)
            raise
        self._instance_lease = lease
        return True

    def _acquire_instance_lock(self) -> bool:
        if not self._try_create_lock_file():
            return False
        try:
            self.adapter.update_control_state({"telegram_bot_pid": self.instance_pid, "telegram_bot_started_at": time.time()})
        except Exception:
            self._instance_lease.__exit__(None, None, None)
            self._instance_lease = None
            raise
        self._lock_acquired = True
        return True

    def _release_instance_lock(self) -> None:
        if not self._lock_acquired:
            return
        try:
            current_pid = self.adapter._read_pid_file(self.lock_path)
            if current_pid == self.instance_pid:
                self.adapter._clear_pid_file(self.lock_path)
            state = self.adapter.get_control_state()
            if state.get("telegram_bot_pid") == self.instance_pid:
                self.adapter.update_control_state({"telegram_bot_pid": None, "telegram_bot_started_at": None})
        finally:
            self._lock_acquired = False
            if self._instance_lease is not None:
                self._instance_lease.__exit__(None, None, None)
                self._instance_lease = None

    def _save_state(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "offset": self.offset,
            "known_chat_ids": sorted(self.known_chat_ids),
            'token_fingerprint': hashlib.sha256(self.settings.token.encode()).hexdigest(),
        }
        atomic_write_text(self.state_path, json.dumps(payload, ensure_ascii=False, indent=2))

    def _authorized(self, chat_id: int) -> bool:
        return chat_id in self.settings.allowed_chat_ids

    def _remember_chat(self, chat_id: int) -> None:
        if chat_id not in self.known_chat_ids:
            self.known_chat_ids.add(chat_id)
            self._save_state()

    def _check_access_snapshot(self, chat_id: int, *, profile_key: str | None = None) -> None:
        # A profile can change owners while the panel is being assembled or
        # while Telegram is answering editMessageText. Never hold a lock over HTTP.
        def scope(settings):
            return access_scope(chat_id, settings.allowed_chat_ids, settings.admin_chat_ids or set(),
                                settings.profile_owners)

        try:
            # A profile can disappear while its old Telegram assignment remains.
            if profile_key is not None:
                self._profile_by_token(chat_id, profile_token(profile_key))
            current = self._load_settings()
        except (ValueError, OSError, RuntimeError):
            self._clear_pending(chat_id)
            raise
        if (scope(current) != scope(self.settings) or
                current.access_changed_ns.get(str(chat_id), 0) > self.settings.access_changed_ns.get(str(chat_id), 0)):
            self._clear_pending(chat_id)
            self.settings = current
            raise PermissionError('Права доступа изменились. Откройте главное меню заново.')

    def _safe_edit_or_send(
        self,
        chat_id: int,
        text: str,
        reply_markup: dict[str, Any],
        message_id: int | None = None,
        *, home: bool = False, profile_key: str | None = None,
    ) -> bool:
        """Return True only when the original message still displays this menu."""
        reply_markup = copy.deepcopy(reply_markup)
        rows = reply_markup.get('inline_keyboard', [])
        if rows and not home and not any(b['callback_data'] == 'nav:main' for row in rows for b in row):
            rows.append([{'text': '🏠 Главное меню', 'callback_data': 'nav:main'}])
        self._check_access_snapshot(chat_id, profile_key=profile_key)
        if self._restoring_menu_for == chat_id:
            text = 'Команды за время отключения пропущены. Выберите действие заново.\n\n' + text
        if message_id is None:
            self.api.send_message(chat_id, text, reply_markup)
            return False
        try:
            self.api.edit_message_text(chat_id, message_id, text, reply_markup)
            return True
        except TelegramAPIError as exc:
            if exc.unchanged:
                return True
            if exc.code != 400:
                raise
        except urllib.error.HTTPError as exc:
            if exc.code != 400:
                raise
        self._check_access_snapshot(chat_id, profile_key=profile_key)
        self.api.send_message(chat_id, text, reply_markup)
        return False

    def _watch_launch_panel(self, chat_id, message_id, started, profile_key=None):
        # Один раз после запуска, без опроса очереди и ожидания в потоке команд.
        if not getattr(started, 'pid', None) or not started.running:
            return
        marker = self._running_panels[chat_id] = object()
        token = self.settings.token

        def finish():
            try:
                # Не редактируем карточку сразу после ответа Telegram на нажатие.
                time.sleep(1.1)
                if self._running_panels.get(chat_id) is not marker:
                    return
                current = self.adapter.get_worker_status()
                if current.running and current.pid != started.pid:
                    return
                # После загрузки модулей тот же процесс уточняет время старта в control_state.
                started_at = current.started_at if current.running else started.started_at
                if not self.adapter.wait_for_worker_exit(started.pid, started_at):
                    return
                if self.adapter.get_worker_status().running:
                    return
                settings = self._load_settings()
                if settings.token != token or chat_id not in settings.allowed_chat_ids:
                    return
                if chat_id not in settings.admin_chat_ids and chat_id not in settings.profile_owners.get(profile_key, []):
                    return
                route = ('Открыть профиль', f'p:{profile_token(profile_key)}:open') if profile_key else ('Управление', 'nav:control')
                if self._running_panels.get(chat_id) is marker:
                    # При удалении сообщения или отказе Telegram не отправляем новое.
                    self.api.edit_message_text(chat_id, message_id, 'Запуск больше не активен. Проверьте итог в истории.',
                                               MenuBuilder.inline([[route, ('Главное меню', 'nav:main')]]))
            except (OSError, ValueError, RuntimeError) as exc:
                self.logger.warning('Не удалось обновить карточку запуска: %s', type(exc).__name__)
            finally:
                if self._running_panels.get(chat_id) is marker:
                    self._running_panels.pop(chat_id, None)

        Thread(target=finish, daemon=True).start()

    def _render_main_text(self, chat_id: int) -> str:
        if self._is_admin(chat_id):
            return 'TikTok Heart · Администратор\nВыберите профиль для отправки или откройте общие настройки.'
        return 'TikTok Heart\nВыберите свой профиль.'

    def _send_main_entry(self, chat_id: int, message_id=None) -> None:
        self._remember_chat(chat_id)
        self._clear_pending(chat_id)
        admin = self._is_admin(chat_id)
        if not admin:
            profiles = self._user_profiles(chat_id)
            if not profiles:
                self._send_profile_list(chat_id, message_id)
                return
            if len(profiles) == 1:
                self._send_profile_panel(chat_id, profiles[0], message_id, personal_home=True)
                return
        markup = MenuBuilder.main_inline(admin=admin)
        self._safe_edit_or_send(chat_id, self._render_main_text(chat_id), markup, message_id, home=True)

    def _send_help(self, chat_id: int, message_id=None) -> None:
        self._safe_edit_or_send(chat_id,
            '1. В профиле войдите в TikTok и добавьте адресата.\n'
            '2. В «Мой текст» выберите, что отправить.\n'
            '3. Нажмите «Запустить отправку». Если идёт другая отправка, ваша подождёт.\n\n'
            'Результат появится в «Истории». Остановка одной отправки сохраняет расписание.',
            MenuBuilder.secondary("help"), message_id)

    def _cancel_input(self, chat_id: int, message_id=None) -> None:
        pending = self.pending_profile_inputs.get(chat_id)
        self._clear_pending(chat_id)
        if pending:
            profile = next((p for p in self._user_profiles(chat_id) if p.key == pending['profile']), None)
            if profile:
                self._send_profile_panel(chat_id, profile, message_id, notice='Изменение отменено.')
                return
        self._send_main_entry(chat_id, message_id)

    def _send_profiles(self, chat_id: int, message_id: int | None = None, page: int = 0) -> None:
        self._send_profile_list(chat_id, message_id, page)

    def _control_snapshot(self):
        # Подписи и кнопки должны относиться к одному и тому же профилю и запуску.
        state = self.adapter.get_control_state()
        worker = self.adapter.get_worker_status()
        profiles = self.adapter.get_profiles()
        text = self._admin_status(state, worker.running, profiles)
        actions = {}
        run = run_token(worker.pid, worker.started_at) if worker.running else '-'
        if worker.running and run:
            actions['stop'] = f'act:worker:stop:{run}'
        elif worker.running:
            text += '\n' + UNKNOWN_LAUNCH
        # При ошибке очереди нельзя прервать текущую работу ради заведомо неудачного перезапуска.
        resume = None
        try:
            queue = self.adapter.worker_queue().read()
            if not state.get('stop_requested'):
                resume = resume_token(queue['waiting'], state)
        except (ValueError, OSError):
            text += '\nНе удалось прочитать очередь. Проверьте её в приложении.'
        if resume is not None and not state.get('paused'):
            profile = next((p for p in profiles if p.key == state.get('active_profile')), None)
            messages = None
            if profile and profile.enabled and profile.raw.get('targets') and not profile.raw.get('duplicate_targets'):
                # Остановка доступна даже при ошибке чтения текста.
                with suppress(ValueError, OSError):
                    messages = self.adapter.get_profile_messages(profile.key)
            if messages and messages['count']:
                revision = launch_revision(profile, messages, state.get('dry_run'))
                if not worker.running:
                    actions['start'] = f'act:worker:start:{revision}'
                if run:
                    actions['restart'] = f'act:worker:restart:{run}:{revision}'
            else:
                text += '\nДля запуска проверьте профиль расписания, адресатов и текст.'
        return state, text, actions, resume

    def _send_control(self, chat_id: int, message_id: int | None = None, notice: str = '') -> bool:
        state, text, actions, resume = self._control_snapshot()
        self._require_current_admin(chat_id)
        if notice:
            text = notice + '\n\n' + text
        markup = MenuBuilder.control(actions, bool(state.get('paused')), resume=resume, dry_run=state.get('dry_run'))
        return self._safe_edit_or_send(chat_id, text, markup, message_id) and 'stop' in actions

    def _handle_text_action(self, chat_id: int, text: str) -> bool:
        """Handle slash commands only — reply keyboard removed, inline only."""
        normalized = text.strip()
        if normalized in {'/start', '/menu', '/help', '/status', '/profiles', '/control', '/diag'}:
            self._clear_pending(chat_id)
        if normalized == "/help":
            self._send_help(chat_id)
            return True
        if normalized in {"/start", "/menu"}:
            self._send_main_entry(chat_id)
            return True
        if normalized in {"/status"}:
            self._safe_edit_or_send(chat_id, self._view_status(chat_id), MenuBuilder.secondary())
            return True
        if normalized in {"/profiles"}:
            self._send_profiles(chat_id)
            return True
        if normalized in {"/control"}:
            self._send_control(chat_id)
            return True
        if normalized in {"/diag"}:
            self._safe_edit_or_send(chat_id, self.adapter.render_diagnostics_text(), MenuBuilder.secondary("diag"))
            return True
        return False

    def _handle_command(self, message: dict[str, Any]) -> None:
        chat_id = int(message["chat"]["id"])
        if message['chat'].get('type', 'private') != 'private':
            return
        text = str(message.get('text') or '').strip()
        command = text.split(' ', 1)[0].split('@', 1)[0].lower()
        if command in {'/cancel', '/start', '/menu', '/help', '/status', '/id', '/profiles', '/recipients',
                       '/myprofile', '/control', '/diag', '/access', '/user', '/admin', '/revoke'}:
            self.login.cancel(chat_id)
        elif self._handle_login_input(message):
            return
        if command == '/id' or text == '🆔 Мой ID':
            self._clear_pending(chat_id)
            self._send_id(chat_id)
            return
        if not self._authorized(chat_id):
            self._clear_pending(chat_id)
            self.api.send_message(chat_id, f'Ваш Telegram ID: {chat_id}. Передайте его администратору для доступа.')
            return
        # A reply belongs to an existing form. Creating a personal profile here
        # could change the administrator's own access while inviting someone.
        if not text.startswith('/') and self._handle_access_input(chat_id, text):
            return
        if not text.startswith('/') and self._handle_profile_input(chat_id, text):
            return
        self._ensure_user_profile(message)
        self._remember_chat(chat_id)
        if command == '/cancel':
            self._cancel_input(chat_id)
            return
        if command in {'/user', '/admin', '/revoke'}:
            if not self._is_admin(chat_id):
                raise PermissionError('Доступ меняет только администратор.')
            parts = text.split()
            if len(parts) != 2 or not parts[1].isdigit():
                raise ValueError(f'Укажите команду и ID, например {command} 123456789.')
            self._change_access(chat_id, int(parts[1]), command[1:])
            notice = 'Доступ отозван.' if command == '/revoke' else 'Права сохранены. Пользователь может отправить /start.'
            self.api.send_message(chat_id, notice)
            return
        if command in {'/myprofile', '/recipients'}:
            self._send_profile_list(chat_id)
            return
        if command == '/access':
            self._send_access(chat_id)
            return
        if not self._is_admin(chat_id) and command not in {'/start', '/menu', '/help', '/status'}:
            self._send_profile_list(chat_id)
            return
        if self._handle_text_action(chat_id, command):
            return
        self._send_main_entry(chat_id)

    def _handle_navigation(self, chat_id: int, message_id: int, command: str) -> None:
        parts = command.split(":")
        route = parts[1]
        self.login.cancel(chat_id)
        self._clear_pending(chat_id)
        if route == 'queue':
            self._send_worker_queue(chat_id, message_id)
            return

        if route == 'help':
            self._send_help(chat_id, message_id)
            return
        if route == 'recipients':
            self._send_profile_list(chat_id, message_id, int(parts[2]) if len(parts) > 2 else 0)
            return
        if route == 'access':
            self._send_access(chat_id, message_id)
            return
        if not self._is_admin(chat_id) and route not in {'main', 'status', 'refresh'}:
            raise PermissionError('Общие настройки доступны только администратору.')
        if route == "main":
            self._send_main_entry(chat_id, message_id)
            return
        if route in {"refresh", "status"}:
            self._safe_edit_or_send(chat_id, self._view_status(chat_id), MenuBuilder.secondary(), message_id)
            return
        if route == "messages":
            self._safe_edit_or_send(chat_id, self.adapter.render_messages_text(), MenuBuilder.secondary("messages"), message_id)
            return
        if route == "diag":
            self._safe_edit_or_send(chat_id, self.adapter.render_diagnostics_text(), MenuBuilder.secondary("diag"), message_id)
            return
        if route == "control":
            self._send_control(chat_id, message_id)
            return
        if route == "profiles":
            page = int(parts[2]) if len(parts) > 2 else 0
            self._send_profiles(chat_id, message_id, page)
            return

    def _require_current_admin(self, chat_id: int) -> None:
        self.settings = self._load_settings()
        if not self._is_admin(chat_id):
            self._clear_pending(chat_id)
            raise PermissionError('Права администратора отозваны.')

    def _handle_action(self, chat_id: int, message_id: int, command: str) -> None:
        if not self._is_admin(chat_id):
            raise PermissionError('Это действие доступно только администратору.')
        parts = command.split(":")
        target = parts[1]

        if target == "worker":
            op = parts[2]
            notice = ''
            started = None
            with file_lock(self.adapter.control_dir / 'worker_launch'):
                state, _, actions, _ = self._control_snapshot()
                self._require_current_admin(chat_id)
                if actions.get(op) != command:
                    notice = 'Кнопка устарела. Проверьте состояние и выберите действие заново.'
                else:
                    if op in {'stop', 'restart'} and 'stop' in actions:
                        stopped = self.adapter.stop_worker()
                        if op == 'restart' and getattr(stopped, 'running', False):
                            raise ValueError('Остановка ещё не завершена. Повторный запуск отменён.')
                    if op in {'start', 'restart'}:
                        if op == 'restart':
                            self._require_current_admin(chat_id)
                        started = self.adapter.start_profile_worker(state['active_profile'], ignore_cooldown=True, requester_id=chat_id)
            if self._send_control(chat_id, message_id, notice) and started:
                self._watch_launch_panel(chat_id, message_id, started)
            return

        if target == "pause":
            op = parts[2]
            with file_lock(self.adapter.control_dir / 'worker_launch'):
                state = self.adapter.get_control_state()
                self._require_current_admin(chat_id)
                if op == 'off' and state.get('paused') and not state.get('stop_requested'):
                    if len(parts) != 4 or not parts[3]:
                        raise ValueError('Кнопка устарела. Обновите меню управления.')
                    self.adapter.set_paused(False, expected_token='' if parts[3] == '-' else parts[3])
                elif op == 'on' and not state.get('paused'):
                    self.adapter.set_paused(True)
            self._send_control(chat_id, message_id)
            return

        if target == "profile":
            # Legacy buttons use list indexes, which can now point to another
            # profile. Ask the administrator to select a stable profile button.
            self._send_profile_list(chat_id, message_id)
            return

    def _handle_callback(self, callback: dict[str, Any]) -> None:
        query_id = callback["id"]
        message = callback.get("message") or {}
        chat = message.get("chat") or {}
        if not chat.get('id') or not message.get('message_id'):
            return
        chat_id = int(chat['id'])
        message_id = int(message['message_id'])
        data = str(callback.get("data") or "")
        actor_id = (callback.get('from') or {}).get('id')
        if actor_id is not None and int(actor_id) != chat_id:
            return
        if chat.get('type', 'private') != 'private':
            self._answer_callback(query_id, 'Откройте личный чат с ботом.')
            return
        if data == 'nav:myid':
            self._answer_callback(query_id)
            self.login.cancel(chat_id)
            self._clear_pending(chat_id)
            self._send_id(chat_id, message_id)
            return

        if not self._authorized(chat_id):
            self._clear_pending(chat_id)
            self._answer_callback(query_id, "Доступ запрещён")
            return

        self._remember_chat(chat_id)
        fresh = self._answer_callback(query_id)
        # Acknowledging a button can block on the network. The desktop or another
        # administrator may have revoked access while we were waiting for Telegram.
        self.settings = self._load_settings()
        if not self._authorized(chat_id):
            self._clear_pending(chat_id)
            self.login.cancel(chat_id)
            return
        if not fresh and (data.startswith(('act:', 'access:', 'auth:', 'q:')) or
                          (data.startswith('p:') and data.split(':')[2:3] != ['open'])):
            self._safe_edit_or_send(chat_id, 'Эта кнопка нажата слишком давно. Выберите действие ещё раз.',
                                    MenuBuilder.main_inline(admin=self._is_admin(chat_id)), message_id)
            return

        if data == "noop":
            return
        if data == 'input:cancel':
            self.login.cancel(chat_id)
            self._cancel_input(chat_id, message_id)
            return
        if data.startswith('access:'):
            self._handle_access_callback(chat_id, message_id, data)
            return
        if data.startswith('auth:'):
            self._handle_login_callback(chat_id, data)
            return
        if data.startswith('q:'):
            self._clear_pending(chat_id)
            self._handle_worker_queue_callback(chat_id, message_id, data)
            return
        if data.startswith('p:'):
            self._handle_profile_callback(chat_id, message_id, data)
            return
        if data.startswith("nav:"):
            self._handle_navigation(chat_id, message_id, data)
            return
        if data.startswith("act:"):
            self._clear_pending(chat_id)
            self._handle_action(chat_id, message_id, data)
            return
        self._safe_edit_or_send(chat_id, 'Меню обновилось. Выберите нужный пункт.',
                                MenuBuilder.main_inline(admin=self._is_admin(chat_id)), message_id)

    def _answer_callback(self, query_id: str, text: str | None = None) -> bool:
        try:
            self.api.answer_callback(query_id, text)
            return True
        except (TelegramAPIError, urllib.error.URLError, OSError) as exc:
            # Telegram's spinner acknowledgement must not break navigation.
            self.logger.warning('Не удалось подтвердить нажатие кнопки Telegram (%s).', type(exc).__name__)
            return False

    def process_update(self, update: dict[str, Any]) -> None:
        # Права могли измениться между показом меню и нажатием кнопки или вводом ответа.
        self.settings = self._load_settings()
        message = update.get('message') or (update.get('callback_query') or {}).get('message') or {}
        chat_id = (message.get('chat') or {}).get('id')
        if isinstance(chat_id, int):
            self._running_panels.pop(chat_id, None)
        try:
            if isinstance(update.get('message'), dict) and message.get('text'):
                self._handle_command(message)
            elif isinstance(update.get('callback_query'), dict):
                self._handle_callback(update['callback_query'])
        except _BotReplaced:
            raise
        except (ValueError, PermissionError, RuntimeError, OSError, KeyError, IndexError) as exc:
            self.logger.warning('Действие Telegram отклонено (%s).', type(exc).__name__)
            private = (message.get('chat') or {}).get('type', 'private') == 'private'
            if chat_id is not None and private:
                if isinstance(exc, TelegramAPIError):
                    text = exc.user_message()
                elif isinstance(exc, (KeyError, IndexError)):
                    text = 'Этот пункт уже изменился. Откройте профиль заново.'
                elif isinstance(exc, OSError) and (not isinstance(exc, PermissionError) or exc.filename):
                    text = 'Не удалось выполнить действие. Проверьте интернет и доступность приложения на компьютере.'
                else:
                    from yara_app.redaction import redact_secrets
                    text = redact_secrets(str(exc)).replace('worker', 'отправку').replace('Worker', 'Отправка')
                try:
                    self.api.send_message(int(chat_id), '⚠ ' + text, MenuBuilder.inline([
                        [('↩ Отменить ввод', 'input:cancel'), ('🏠 Главное меню', 'nav:main')]]))
                except (RuntimeError, OSError) as send_error:
                    self.logger.warning('Не удалось отправить пояснение ошибки (%s).', type(send_error).__name__)

    def _consume_startup_updates(self, updates: list[dict]) -> None:
        """Coalesce old menu requests; never execute commands queued while offline."""
        latest = {}
        skipped = set()
        previous = self.offset
        for update in sorted(updates, key=lambda event: event['update_id']):
            if self.offset is not None and update['update_id'] < self.offset:
                continue
            message = update.get('message')
            callback = update.get('callback_query')
            if callback:
                original = callback.get('message') or {}
                message = {'chat': original.get('chat') or {}, 'from': callback.get('from') or {}, 'text': '/start'}
            if isinstance(message, dict) and (message.get('chat') or {}).get('type') == 'private':
                chat_id = int(message['chat']['id'])
                latest[chat_id] = message
                if callback or str(message.get('text') or '').strip().lower() not in {'/start', '/menu', '/id'}:
                    skipped.add(chat_id)
            self.offset = update['update_id'] + 1
        if self.offset != previous:
            self._save_state()
        for chat_id, message in latest.items():
            # Only /id remains a command here. Everything else becomes a menu
            # request so a stale worker/login/access button cannot fire on boot.
            command = str(message.get('text') or '').split(' ', 1)[0].lower()
            safe_message = {**message, 'text': '/id' if command == '/id' else '/start'}
            try:
                self._restoring_menu_for = chat_id if chat_id in skipped else None
                self.process_update({'message': safe_message})
            except _BotReplaced:
                raise
            except Exception as exc:
                self.logger.warning('Не удалось восстановить меню Telegram (%s).', type(exc).__name__)
            finally:
                self._restoring_menu_for = None

    def _drain_startup_updates(self, first: list[dict]) -> list[dict]:
        """Every backlog page is stale, including those received after an outage."""
        updates = list(first)
        batch = first
        while len(batch) >= 100:
            offset = max(int(item['update_id']) for item in batch) + 1
            batch = self.api.get_updates(offset, 0)
            fresh = [item for item in batch if item['update_id'] >= offset]
            if not fresh:
                break
            updates.extend(fresh)
        return updates

    def _consume_live_updates(self, updates: list[dict]) -> None:
        for update in sorted(updates, key=lambda event: event['update_id']):
            update_id = update['update_id']
            if self.offset is not None and update_id < self.offset:
                continue
            try:
                self.process_update(update)
            except _BotReplaced:
                raise
            except Exception as exc:
                self.logger.error('Не удалось обработать событие Telegram (%s). Повтора не будет.', type(exc).__name__)
            self.offset = update_id + 1
            self._save_state()

    def _show_issue(self, reason: str | None) -> None:
        try:
            record_polling_issue(self.adapter, reason)
        except OSError:
            self.logger.warning('Не удалось обновить состояние подключения Telegram.')

    def run_forever(self) -> None:
        if not self._acquire_instance_lock():
            return
        atexit.register(self._release_instance_lock)
        self.logger.info("Бот Telegram запущен.")
        try:
            backoff = 2
            catch_up = True
            issue = None
            self._show_issue(None)
            while True:
                reading = False
                try:
                    if issue == 'storage':
                        # Retry only the saved cursor, never the action it belongs to.
                        self._save_state()
                    reading = True
                    updates = self.api.get_updates(self.offset, 0 if catch_up else self.settings.poll_timeout)
                    if catch_up:
                        updates = self._drain_startup_updates(updates)
                    reading = False
                    # Live commands reload settings individually. Check an empty
                    # poll and the backlog too, before committing any update IDs.
                    if catch_up or not updates:
                        self.settings = self._load_settings()
                    if catch_up:
                        self._consume_startup_updates(updates)
                    else:
                        self._consume_live_updates(updates)
                except _BotReplaced as exc:
                    self.logger.info('%s', exc)
                    break
                except (urllib.error.HTTPError, TelegramAPIError) as exc:
                    failure = {401: 'token', 404: 'token', 409: 'conflict'}.get(exc.code, 'service')
                except OSError:
                    failure = 'offline' if reading else 'storage'
                except KeyboardInterrupt:
                    self.logger.info("Получена команда остановки бота.")
                    raise
                except Exception:
                    failure = 'service'
                else:
                    if issue:
                        self._show_issue(None)
                        if issue == 'storage':
                            self.logger.info('Запись состояния Telegram восстановлена.')
                        else:
                            self.logger.info('Связь с Telegram восстановлена.')
                    issue = None
                    backoff = 2
                    catch_up = False
                    continue

                # On reconnect, turn queued inputs into one menu per chat. An
                # older button or reply cannot be applied to a newer profile.
                catch_up = True
                if issue != failure:
                    issue = failure
                    self._show_issue(issue)
                    title, detail = POLLING_ISSUES[issue]
                    if issue in TERMINAL_ISSUES:
                        self.logger.error('%s. %s', title, detail)
                        break
                    self.logger.warning('%s. %s', title, detail)
                time.sleep(backoff)
                backoff = min(backoff * 2, 60)
        finally:
            try:
                self.login.close()
            finally:
                self._release_instance_lock()
                self.logger.info("Бот Telegram остановлен.")


def main(base_dir: Path | None = None) -> None:
    try:
        TelegramControlBot(base_dir).run_forever()
    except Exception as exc:
        # Never put raw configuration errors or a traceback in the bot journal.
        append_event(ProjectAdapter(base_dir).telegram_log_path,
                     f"Бот Telegram не работает ({type(exc).__name__}). Проверьте настройки и перезапустите бота.",
                     "ERROR")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
