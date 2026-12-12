"""Profile-scoped Telegram controls. Every callback rechecks ownership."""
from __future__ import annotations

import hashlib
import re
import secrets
import time

from yara_app.fileio import file_lock, read_json
from yara_app.native_login import LOGIN_PENDING
from yara_app.telegram_setup import TelegramSetup
from yara_app.worker_queue import cancellation_token, launch_revision

STOPPING_NOTICE = 'Дождитесь завершения остановки. Если ожидание затянулось, проверьте диагностику на компьютере.'


def keyboard(rows):
    return {'inline_keyboard': [[{'text': label, 'callback_data': data} for label, data in row] for row in rows]}


def profile_token(key: str) -> str:
    # Короткий идентификатор для кнопок. Права проверяет _profile_by_token при нажатии.
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def target_token(target: dict) -> str:
    return hashlib.sha256(repr((target['name'], target.get('url'))).encode()).hexdigest()[:10]


def run_token(pid, started_at) -> str:
    # Windows может повторно использовать тот же PID для следующего запуска.
    return hashlib.sha256(repr((pid, started_at)).encode()).hexdigest()[:16]


class PersonalProfileControls:
    def _clear_pending(self, chat_id: int) -> None:
        self.pending_profile_inputs.pop(chat_id, None)
        self.pending_access_inputs.pop(chat_id, None)
        self.access_confirmations.pop(chat_id, None)

    def _is_admin(self, chat_id: int) -> bool:
        admins = getattr(self.settings, 'admin_chat_ids', None)
        return chat_id in (self.settings.allowed_chat_ids if admins is None else admins)

    def _can_access_profile(self, chat_id: int, key: str) -> bool:
        return self._is_admin(chat_id) or chat_id in getattr(self.settings, 'profile_owners', {}).get(key, [])

    def _user_profiles(self, chat_id: int):
        return [profile for profile in self.adapter.get_profiles() if self._can_access_profile(chat_id, profile.key)]

    def _ensure_user_profile(self, message: dict) -> None:
        chat_id = int(message['chat']['id'])
        user = message.get('from') or message['chat']
        TelegramSetup(self.adapter).ensure_user_profile(chat_id, str(user.get('username') or ''),
                                                      str(user.get('first_name') or ''))
        self.settings = self._load_settings()

    def _send_id(self, chat_id: int, message_id=None) -> None:
        role = 'администратор' if self._is_admin(chat_id) else ('пользователь' if self._authorized(chat_id) else 'доступ не выдан')
        text = f'🆔 Ваш Telegram ID: {chat_id}\nПрава: {role}.'
        if not self._authorized(chat_id):
            text += '\nПередайте этот ID администратору приложения, чтобы получить доступ.'
        rows = [[('🏠 Главное меню', 'nav:main')]] if self._authorized(chat_id) else []
        self._safe_edit_or_send(chat_id, text, keyboard(rows), message_id)

    @staticmethod
    def _admin_status(state, running, profiles) -> str:
        active = next((p.label for p in profiles if p.key == state.get('active_profile')), 'не выбран')
        activity = 'Проверка' if state.get('dry_run') else 'Отправка'
        notice = STOPPING_NOTICE if state.get('stop_requested') else 'Остановка завершает текущий запуск. Общая пауза запрещает новые запуски.'
        return ('Общее состояние\n'
                f'{activity}: {"выполняется" if running else "не запущена"}\n'
                f'Профиль общего расписания: {active}\n'
                f'Режим: {"проверка" if state.get("dry_run") else "отправка"}\n'
                f'Общая пауза: {"включена" if state.get("paused") else "выключена"}\n'
                f'Профилей: {len(profiles)}\n\n'
                f'{notice}')

    def _view_status(self, chat_id: int) -> str:
        if self._is_admin(chat_id):
            return self._admin_status(self.adapter.get_control_state(), self.adapter.get_worker_status().running,
                                      self.adapter.get_profiles())
        profiles = self._user_profiles(chat_id)
        if not profiles:
            return 'Ваш личный профиль ещё не создан. Отправьте /start.'
        lines = []
        state = self.adapter.get_control_state()
        if state.get('stop_requested'):
            lines.append(STOPPING_NOTICE)
        elif state.get('paused'):
            lines.append('Запуски на общей паузе.')
        activity = 'Проверка' if state.get('dry_run') else 'Отправка'
        for profile in profiles:
            status = self.adapter.get_profile_worker_status(profile.key)
            queue = self.adapter.queue_snapshot(profile.key)
            lines.append(f'{profile.label}\n{activity}: {"выполняется" if status.running else "не запущена"}\n'
                         f'Адресатов: {queue.get("target_count", 0)}; готовы: {queue.get("ready_count", 0)}')
        return '\n\n'.join(lines)

    def _profile_by_token(self, chat_id: int, token: str):
        profile = next((item for item in self.adapter.get_profiles() if profile_token(item.key) == token), None)
        if profile is None or not self._can_access_profile(chat_id, profile.key):
            raise PermissionError('Этот профиль вам недоступен. Обновите меню.')
        return profile

    def _send_profile_list(self, chat_id: int, message_id=None, page: int = 0) -> None:
        self._clear_pending(chat_id)
        profiles = self._user_profiles(chat_id)
        if len(profiles) == 1 and not self._is_admin(chat_id):
            self._send_profile_panel(chat_id, profiles[0], message_id, personal_home=True)
            return
        pages = max(1, (len(profiles) + 5) // 6)
        page = min(max(0, page), pages - 1)
        rows = [[(profile.label[:55], f'p:{profile_token(profile.key)}:open')] for profile in profiles[page * 6:page * 6 + 6]]
        pager = []
        if page:
            pager.append(('⬅ Назад', f'nav:recipients:{page - 1}'))
        if page + 1 < pages:
            pager.append(('Далее ➡', f'nav:recipients:{page + 1}'))
        if pager:
            rows.append(pager)
        rows.append([('🆔 Мой ID', 'nav:myid'), ('⬅ Главное меню', 'nav:main')])
        text = 'Выберите профиль' if profiles else 'Личный профиль ещё не создан. Отправьте /start.'
        if pages > 1:
            text += f' · {page + 1}/{pages}'
        self._safe_edit_or_send(chat_id, text, keyboard(rows), message_id)

    def _send_profile_panel(self, chat_id: int, profile, message_id=None, notice: str = '', page: int = 0,
                            *, personal_home=None) -> bool:
        admin = self._is_admin(chat_id)
        if personal_home is None:
            personal_home = not admin and len(self._user_profiles(chat_id)) == 1
        prefix = f'p:{profile_token(profile.key)}:'
        targets = profile.raw.get('targets') or []
        lines = [notice, profile.label] if notice else [profile.label]
        snapshot = self.adapter.worker_queue().snapshot()
        current = snapshot.get('current') or {}
        running = current.get('profile') == profile.key
        waiting = next((i for i in snapshot['waiting'] if i['profile'] == profile.key), None)
        held = next((i for i in snapshot['awaiting_login'] if i['profile'] == profile.key), None)
        pending_file = self.adapter._bot_profile_root(profile.key) / 'browser' / LOGIN_PENDING
        pending = pending_file.exists()
        flow = (read_json(pending_file, {}) or {}).get('flow') if pending else None
        confirmed = not pending and self.adapter.profile_login_confirmed(profile.key)
        rows = []
        if snapshot.get('error'):
            lines.append(snapshot['error'])
            worker = self.adapter.get_profile_worker_status(profile.key)
            running = worker.running
            current = {'pid': worker.pid, 'started_at': worker.started_at}
        if not profile.enabled:
            lines.append('⏸ Профиль отключён администратором.')
        state = self.adapter.get_control_state()
        paused = bool(state.get('paused'))
        stopping = bool(state.get('stop_requested'))
        if running:
            lines.append('▶ Идёт проверка' if state.get('dry_run') else '▶ Идёт отправка')
            stop_label = '⏹ Остановить проверку' if state.get('dry_run') else '⏹ Остановить отправку'
            rows.append([(stop_label, prefix + 'stop:' + run_token(current['pid'], current['started_at']))])
        elif waiting:
            lines.append(f'📋 Место в очереди: {waiting["position"]}')
        elif held:
            lines.append('Заявка сохранена. Вход подтверждён.' if confirmed else 'Заявка сохранена. Нужен вход.')
        if stopping:
            lines.append(STOPPING_NOTICE)
        elif paused:
            lines.append('Запуски на общей паузе.')
        elif snapshot['paused'] and waiting and not snapshot.get('error'):
            lines.append('Очередь остановлена.')
        if pending:
            location = {'desktop': 'в приложении', 'telegram': 'в чате'}.get(flow, 'на компьютере')
            lines.append(f'Завершите вход {location}.')
            if flow not in {'telegram', 'desktop'}:
                rows.append([('Я вошёл — проверить', prefix + 'verify')])
            rows.append([('Отменить вход', prefix + 'cancel_login')])
        elif not confirmed and not running:
            rows.append([('🔐 Войти в TikTok', prefix + 'login_info')])
        elif confirmed and not (running or waiting or held):
            lines.append('✓ Вход выполнен')
        try:
            messages = self.adapter.get_profile_messages(profile.key)
        except (ValueError, OSError):
            messages = None
        if not running and not snapshot.get('error'):
            if profile.raw.get('duplicate_targets'):
                lines.append('Повторяется имя или ссылка адресата. Проверьте список перед запуском.')
            elif not waiting and confirmed and targets and profile.enabled and not (paused or stopping) and messages and messages['count']:
                revision = launch_revision(profile, messages, state.get('dry_run'))
                label = '▶ Запустить проверку' if state.get('dry_run') else ('▶ Продолжить отправку' if held else '▶ Запустить отправку')
                rows.append([(label, prefix + 'start:' + revision)])
            if waiting or held:
                rows.append([('Убрать из очереди', f'q:{profile_token(profile.key)}:cancel:{cancellation_token([waiting or held])}')])
        if messages is None:
            lines.append('Не удалось прочитать текст. Проверьте сообщения в приложении.')
        elif messages['source'] == 'personal':
            content = messages['text'].splitlines()[0] if messages['text'] else ''
            preview = content[:70] + ('…' if len(content) > 70 else '')
            lines.append(f'Текст: {preview}' if messages['count'] == 1 else f'Своих вариантов: {messages["count"]}')
        else:
            lines.append('Текст из общего набора' if messages['count'] else 'Добавьте текст сообщения.')
        pages = max(1, (len(targets) + 7) // 8)
        page = min(max(0, page), pages - 1)
        if not targets:
            rows.append([('＋ Добавить адресата', prefix + 'target:0')])
        rows.append([('✏ Мой текст', prefix + 'messages'), ('🕘 История', prefix + 'history')])
        for index, target in enumerate(targets[page * 8:page * 8 + 8], start=page * 8):
            state = self.adapter.get_target_state(target['name'], profile.key)
            label = (target.get('url') or target['name']).rstrip('/').split('/')[-1]
            number = f'{index + 1}. ' if len(targets) > 1 else ''
            lines.append(f'{number}{label} · 🔥 {state["streak_count"]}')
            suffix = f':{index}:{target_token(target)}'
            rows.append([(f'Изменить {index + 1}' if number else 'Изменить', prefix + 'target' + suffix),
                         (f'🔥 Серия {index + 1}' if number else '🔥 Серия', prefix + 'streak' + suffix),
                         (f'Удалить {index + 1}' if number else 'Удалить', prefix + 'remove' + suffix)])
        pager = []
        if page:
            pager.append(('⬅ Адресаты', prefix + f'open:{page - 1}'))
        if page + 1 < pages:
            pager.append(('Адресаты ➡', prefix + f'open:{page + 1}'))
        if pager:
            rows.append(pager)
        if targets:
            rows.append([('＋ Добавить адресата', prefix + 'add')])
        if admin:
            toggle = ('Отключить профиль', prefix + 'disable') if profile.enabled else ('Включить профиль', prefix + 'enable')
            if profile.active:
                lines.append('📅 Выбран для расписания')
                rows.append([toggle])
            else:
                rows.append([toggle, ('📅 Для расписания', prefix + 'activate')])
        tools = [('📋 Очередь', 'nav:queue'), ('Обновить', prefix + f'open:{page}')]
        if confirmed:
            tools.insert(0, ('Вход', prefix + 'login_info'))
        rows.append(tools)
        if personal_home:
            rows.append([('📊 Статус', 'nav:status'), ('🆔 Мой ID', 'nav:myid'), ('Помощь', 'nav:help')])
        else:
            rows.append([('⬅ Профили', 'nav:recipients'), ('Главное меню', 'nav:main')])
        return self._safe_edit_or_send(chat_id, '\n'.join(lines), keyboard(rows), message_id, home=personal_home) and running

    def _handle_profile_callback(self, chat_id: int, message_id: int, data: str) -> None:
        parts = data.split(':')
        if len(parts) < 3:
            raise ValueError('Кнопка устарела. Отправьте /start.')
        profile = self._profile_by_token(chat_id, parts[1])
        action = parts[2]
        self._clear_pending(chat_id)
        if action == 'open':
            self._send_profile_panel(chat_id, profile, message_id, page=int(parts[3]) if len(parts) == 4 else 0)
            return
        if action == 'messages':
            messages = self.adapter.get_profile_messages(profile.key)
            self.pending_profile_inputs[chat_id] = {'profile': profile.key, 'action': 'messages',
                'revision': messages['revision'], 'created_at': time.time()}
            source = 'свой текст' if messages['source'] == 'personal' else 'общий набор'
            preview = messages['text'][:600] + ('…' if len(messages['text']) > 600 else '')
            if messages['source'] != 'personal' and not self._is_admin(chat_id):
                preview = f'Вариантов: {messages["count"]}'
            rows = []
            if messages['source'] == 'personal':
                rows.append([('Вернуть общий набор', f'p:{parts[1]}:shared_messages:{messages["revision"][:12]}')])
            rows.append([('↩ Отмена', 'input:cancel')])
            self._safe_edit_or_send(chat_id, f'{profile.label} · {source}\n{preview or "Текста пока нет."}\n\n'
                'Пришлите новый текст для этого профиля. Каждый вариант пишите с новой строки.',
                keyboard(rows), message_id)
            return
        if action == 'shared_messages':
            current = self.adapter.get_profile_messages(profile.key)
            if len(parts) != 4 or parts[3] != current['revision'][:12]:
                raise ValueError('Текст изменился. Откройте «Мой текст» заново.')
            self.adapter.save_profile_messages(profile.key, use_shared=True, expected_revision=current['revision'])
            self._send_profile_panel(chat_id, profile, message_id, notice='✅ Используется общий набор сообщений.')
            return
        if action == 'history':
            history = self.adapter.get_run_history_snapshot(profile.key, limit=100)
            items = [item for item in history['items'] if item.get('event') == 'target_result'][-6:]
            lines = [profile.label, 'Последние отправки приложения']
            if history.get('message'):
                lines.append(history['message'])
            for item in reversed(items):
                result = item['outcome']
                lines.append(f"{item.get('time') or ''} · {item.get('target') or ''}: {result['label']}")
                if result['code'] == 'accepted' and item.get('message'):
                    lines.append(str(item['message'])[:400])
            if not items:
                lines.append('Записей отправки пока нет.' if history['status'] == 'empty' else 'В доступной части истории записей отправки нет.')
            self._safe_edit_or_send(chat_id, '\n'.join(lines)[:3800],
                keyboard([[('⬅ К профилю', f'p:{parts[1]}:open')]]), message_id)
            return
        if action in {'remove', 'delete'}:
            if len(parts) != 5 or not parts[3].isdigit():
                raise ValueError('Откройте профиль заново.')
            index = int(parts[3])
            targets = profile.raw.get('targets') or []
            if index >= len(targets):
                raise ValueError('Адресат уже удалён. Обновите профиль.')
            target = targets[index]
            fingerprint = target_token(target)
            if fingerprint != parts[4]:
                raise ValueError('Адресат изменён. Откройте профиль заново.')
            if action == 'remove':
                self._safe_edit_or_send(chat_id, f"Убрать {target['name']} из профиля? История сохранится.",
                    keyboard([[('Удалить', f'p:{parts[1]}:delete:{index}:{fingerprint}')],
                              [('↩ Отмена', f'p:{parts[1]}:open')]]), message_id)
                return
            self.adapter.remove_target(profile.key, index, expected_name=target['name'], expected_url=target.get('url'))
            profile = next(p for p in self.adapter.get_profiles() if p.key == profile.key)
            self._send_profile_panel(chat_id, profile, message_id, notice='✅ Адресат удалён.')
            return
        if action in {'add', 'target', 'streak'}:
            targets = profile.raw.get('targets') or []
            index = len(targets)
            target = None
            if action != 'add':
                if len(parts) not in {4, 5} or not parts[3].isdigit():
                    raise ValueError('Откройте профиль заново.')
                index = int(parts[3])
                if index >= len(targets) and (targets or index or action == 'streak' or len(parts) == 5):
                    raise ValueError('Адресат не найден. Обновите профиль.')
                target = targets[index] if targets else None
                if target and (len(parts) != 5 or parts[4] != target_token(target)):
                    raise ValueError('Список изменился. Откройте профиль заново.')
            self.pending_profile_inputs[chat_id] = {'profile': profile.key, 'action': action, 'index': index,
                'name': target['name'] if target else None, 'url': target.get('url') if target else None, 'created_at': time.time()}
            prompt = 'Пришлите @ник или ссылку на профиль TikTok.'
            if target:
                who = target.get('url') or target['name']
                prompt = (f'{who}\nСколько дней в серии? Напишите число.' if action == 'streak' else
                          f'Кто заменит {who}?\n{prompt}\nУ нового адресата серия начнётся с нуля.')
            self._safe_edit_or_send(chat_id, profile.label + '\n\n' + prompt,
                                    keyboard([[('↩ Отмена', 'input:cancel')]]), message_id)
            return
        if action == 'login_info':
            self._safe_edit_or_send(chat_id, 'Как войти в TikTok?\nДля QR-кода понадобится второй экран.', keyboard([
                    [('📱 По QR-коду', f'p:{parts[1]}:login_qr')],
                    [('🔑 По логину и паролю', f'p:{parts[1]}:login_password')],
                    [('На компьютере', f'p:{parts[1]}:login')],
                    [('⬅ К профилю', f'p:{parts[1]}:open')]]), message_id)
            return
        if action in {'login_qr', 'login_password'}:
            self.login.start(profile.key, chat_id, 'qr' if action == 'login_qr' else 'password')
            self.api.send_message(chat_id, 'Открываем вход…')
            return
        if action == 'start':
            # Проверка и запуск под одной блокировкой исключают смену адресата между ними.
            with file_lock(self.adapter.control_dir / 'worker_launch'):
                profile = self._profile_by_token(chat_id, parts[1])
                state = self.adapter.get_control_state()
                if state.get('stop_requested'):
                    raise ValueError(STOPPING_NOTICE)
                if state.get('paused'):
                    raise ValueError('Запуски на общей паузе.')
                messages = self.adapter.get_profile_messages(profile.key)
                revision = launch_revision(profile, messages, state.get('dry_run'))
                if (len(parts) != 4 or parts[3] != revision or not messages['count'] or not profile.raw.get('targets')
                        or not profile.enabled or profile.raw.get('duplicate_targets')):
                    raise ValueError('Кнопка устарела. Откройте /start и проверьте адресата и текст.')
                if not self.adapter.profile_login_confirmed(profile.key):
                    raise ValueError('Сначала подтвердите вход в TikTok для этого профиля.')
                result = self.adapter.start_profile_worker(profile.key, ignore_cooldown=True, requester_id=chat_id)
            activity = 'Проверка' if state.get('dry_run') else 'Отправка'
            text = (f'📋 Добавлено в очередь. Ваше место: {result.queue_position}. Запуск начнётся автоматически.'
                    if getattr(result, 'queued', False) else f'▶ {activity} запущена. Итог придёт сюда после завершения.'
                    if result.running else f'⚠ {activity} не запущена. Проверьте журнал в приложении.')
        elif action == 'stop':
            with file_lock(self.adapter.control_dir / 'worker_launch'):
                worker = self.adapter.get_profile_worker_status(profile.key)
                if not worker.running or parts[3:] != [run_token(worker.pid, worker.started_at)]:
                    raise ValueError('Кнопка устарела. Откройте профиль заново.')
                result = self.adapter.stop_profile_worker(profile.key)
            checking = self.adapter.get_control_state().get('dry_run')
            if result.running:
                text = 'Останавливаем проверку…' if checking else 'Останавливаем отправку…'
            else:
                text = '⏹ Проверка остановлена. Расписание сохранено.' if checking else '⏹ Отправка остановлена. Расписание сохранено.'
        elif action == 'login':
            self.login.cancel(chat_id)
            if self.login.for_profile(profile.key):
                raise ValueError('Вход ещё закрывается. Подождите немного и нажмите снова.')
            self.adapter.begin_dedicated_login(profile.key)
            text = 'На компьютере открылся TikTok. Войдите, закройте окно и нажмите «Я вошёл — проверить».'
        elif action == 'verify':
            result = self.adapter.finish_dedicated_login(profile.key)
            text = str(result.get('message') or ('✅ Вход подтверждён. Можно запускать отправку.' if result.get('verified') else
                                               'Проверка завершена. Обновите профиль, чтобы увидеть состояние входа.'))
        elif action == 'cancel_login':
            session = self.login.for_profile(profile.key)
            if session:
                self.login.cancel(session.owner)
            else:
                self.adapter.cancel_dedicated_login(profile.key)
            text = 'Незавершённый вход отменён.'
        elif action in {'enabled', 'enable', 'disable', 'activate'}:
            if not self._is_admin(chat_id):
                raise PermissionError('Эта настройка доступна только администратору.')
            if action == 'enabled':
                text = 'Меню обновилось. Проверьте состояние профиля и выберите действие.'
            elif action != 'activate':
                if profile.enabled != (action == 'enable'):
                    profile = self.adapter.toggle_profile_key(profile.key)
                text = 'Профиль включён.' if profile.enabled else 'Профиль отключён.'
            else:
                self.adapter.set_active_profile_key(profile.key)
                text = '📅 Этот профиль выбран для общего расписания на компьютере.'
        else:
            raise ValueError('Неизвестная кнопка. Обновите профиль.')
        profile = next(item for item in self.adapter.get_profiles() if item.key == profile.key)
        if self._send_profile_panel(chat_id, profile, message_id, notice=text) and action == 'start':
            self._watch_launch_panel(chat_id, message_id, result, profile.key)

    def _send_worker_queue(self, chat_id: int, message_id=None, notice=''):
        snapshot = self.adapter.worker_queue().snapshot()
        state = self.adapter.get_control_state()
        lines = [notice, '📋 Очередь отправки'] if notice else ['📋 Очередь отправки']
        rows = []
        if snapshot.get('error'):
            lines.append(snapshot['error'])
        current = snapshot.get('current')
        if current and self._can_access_profile(chat_id, current['profile']):
            activity = 'Сейчас проверяется' if state.get('dry_run') else 'Сейчас отправляет'
            lines.append(f"{activity}: {current['label']}")
            label = 'Текущая проверка' if state.get('dry_run') else 'Текущая отправка'
            rows.append([(label, f'p:{profile_token(current["profile"])}:open')])
        if state.get('stop_requested'):
            lines.append(STOPPING_NOTICE)
        elif state.get('paused'):
            lines.append('Очередь на общей паузе.')
        visible = [item for item in snapshot['waiting'] if self._can_access_profile(chat_id, item['profile'])]
        for item in visible[:30]:
            lines.append(f'{item["position"]}. {item["label"]}')
            rows.append([(f'Отменить: {item["label"][:35]}', f'q:{profile_token(item["profile"])}:cancel:{cancellation_token([item])}')])
        held = [item for item in snapshot.get('awaiting_login', []) if self._can_access_profile(chat_id, item['profile'])]
        for item in held[:30]:
            lines.append(f'{item["label"]}: {"вход подтверждён" if item["can_resume"] else "нужен вход"}. Заявка сохранена.')
            rows.append([(f'Открыть: {item["label"][:35]}', f'p:{profile_token(item["profile"])}:open'),
                         ('Отменить', f'q:{profile_token(item["profile"])}:cancel:{cancellation_token([item])}')])
        if not visible and not held and not snapshot.get('error'):
            lines.append('Ваших ожидающих запусков нет.' if not self._is_admin(chat_id) else 'Ожидающих запусков нет.')
        if visible:
            lines.append('Профили запускаются по очереди. Повторное нажатие не создаёт копию.')
        if self._is_admin(chat_id) and (visible or held):
            if not state.get('stop_requested') and not snapshot.get('error'):
                if state.get('paused'):
                    rows.append([('Управление паузой', 'nav:control')])
                elif visible and not current and not snapshot.get('paused') and snapshot.get('resume_token'):
                    rows.append([('Продолжить очередь', f'q:resume:run:{snapshot["resume_token"]}')])
            rows.append([('Отменить все ожидающие', f'q:all:cancel:{cancellation_token(visible + held)}')])
        rows.append([('Обновить', 'nav:queue'), ('Главное меню', 'nav:main')])
        self._safe_edit_or_send(chat_id, '\n'.join(lines), keyboard(rows), message_id)

    def _handle_worker_queue_callback(self, chat_id, message_id, data):
        parts = data.split(':')
        if len(parts) not in (3, 4):
            raise ValueError('Кнопка устарела. Откройте очередь заново.')
        token = parts[3] if len(parts) == 4 else ''
        if parts[1] in {'all', 'resume'}:
            if not self._is_admin(chat_id):
                raise PermissionError('Это действие доступно только администратору.')
            if parts[1] == 'all' and parts[2] == 'cancel':
                self.adapter.worker_queue().cancel(expected_token=token)
                text = 'Ожидающие запуски отменены.'
            elif parts[1] == 'resume' and parts[2] == 'run':
                if not self.adapter.resume_displayed_queue(token):
                    raise ValueError('Не удалось запустить очередь. Обновите приложение на компьютере.')
                text = 'Очередь продолжена.'
            else:
                raise ValueError('Кнопка устарела.')
        else:
            profile = self._profile_by_token(chat_id, parts[1])
            if parts[2] != 'cancel':
                raise ValueError('Кнопка устарела.')
            removed = self.adapter.worker_queue().cancel(profile.key, expected_token=token)
            text = 'Ожидающий запуск отменён.' if removed else 'Заявка уже вышла из очереди.'
        self._send_worker_queue(chat_id, message_id, text)

    def _handle_profile_input(self, chat_id: int, text: str) -> bool:
        pending = self.pending_profile_inputs.get(chat_id)
        if not pending:
            return False
        if time.time() - pending['created_at'] > 600:
            self.pending_profile_inputs.pop(chat_id, None)
            self.api.send_message(chat_id, 'Время ожидания истекло. Выберите кнопку ещё раз.')
            return True
        profile = next((item for item in self._user_profiles(chat_id) if item.key == pending['profile']), None)
        if profile is None:
            self.pending_profile_inputs.pop(chat_id, None)
            raise PermissionError('Доступ к этому профилю отозван.')
        if self.adapter.get_profile_worker_status(profile.key).running:
            raise ValueError('Дождитесь окончания отправки и повторите ввод.')
        if pending['action'] == 'messages':
            self.adapter.save_profile_messages(profile.key, text, expected_revision=pending['revision'])
            message = 'Свой текст сохранён.'
        elif pending['action'] == 'streak':
            if not re.fullmatch(r'\d{1,7}', text) or int(text) > 1000000:
                raise ValueError('Пришлите целое число от 0 до 1000000 или /cancel.')
            targets = profile.raw.get('targets') or []
            index = pending['index']
            if index >= len(targets) or targets[index]['name'] != pending['name'] or targets[index].get('url') != pending['url']:
                raise ValueError('Адресат уже изменён. Выберите его заново.')
            self.adapter.set_target_streak(pending['name'], int(text), profile.key)
            message = 'Серия сохранена.'
        else:
            if pending['name'] is None:
                if pending['action'] == 'target' and profile.raw.get('targets'):
                    self.pending_profile_inputs.pop(chat_id, None)
                    raise ValueError('Адресат уже добавлен. Откройте профиль заново.')
                normalized = text.strip().rstrip('/').split('@')[-1]
                self.adapter.add_target(profile.key, normalized, text)
            else:
                self.adapter.update_target_recipient(profile.key, pending['index'], text,
                    expected_name=pending['name'], expected_url=pending['url'])
            message = 'Адресат сохранён.'
        self.pending_profile_inputs.pop(chat_id, None)
        self._send_profile_panel(chat_id, next(item for item in self.adapter.get_profiles() if item.key == profile.key), notice='✅ ' + message)
        return True

    def _send_access(self, chat_id: int, message_id=None, page: int = 0) -> None:
        if not self._is_admin(chat_id):
            raise PermissionError('Только для администратора.')
        self._clear_pending(chat_id)
        ids = sorted(self.settings.allowed_chat_ids)
        pages = max(1, (len(ids) + 5) // 6)
        page = min(max(0, page), pages - 1)
        rows = [[('➕ Добавить пользователя', 'access:add')]]
        for user_id in ids[page * 6:page * 6 + 6]:
            role = 'Администратор' if self._is_admin(user_id) else 'Пользователь'
            rows.append([(f'{role} · {user_id}', f'access:user:{user_id}')])
        pager = []
        if page:
            pager.append(('⬅ Назад', f'access:page:{page - 1}'))
        if page + 1 < pages:
            pager.append(('Далее ➡', f'access:page:{page + 1}'))
        if pager:
            rows.append(pager)
        rows.append([('🏠 Главное меню', 'nav:main')])
        self._safe_edit_or_send(chat_id, 'Пользователи и права\n\n'
            'Пользователь управляет своим профилем. Администратор — всеми профилями и доступом.\n'
            'Для добавления узнайте ID человека кнопкой «Мой ID».\n'
            f'Страница {page + 1}/{pages}. Выберите человека или добавьте нового.', keyboard(rows), message_id)

    def _handle_access_callback(self, chat_id: int, message_id: int, data: str) -> None:
        if not self._is_admin(chat_id):
            raise PermissionError('Права пользователей меняет только администратор.')
        parts = data.split(':')
        action = parts[1]
        if action == 'confirm':
            pending = self.access_confirmations.pop(chat_id, None)
            if not pending or len(parts) != 3 or parts[2] != pending['nonce'] or time.time() - pending['created_at'] > 600:
                raise ValueError('Подтверждение устарело. Выберите пользователя заново.')
            TelegramSetup(self.adapter).change_access(chat_id, pending['user_id'], pending['role'])
            self.settings = self._load_settings()
            self._send_access(chat_id, message_id)
            return
        self._clear_pending(chat_id)
        if action == 'page' and len(parts) == 3 and parts[2].isdigit():
            self._send_access(chat_id, message_id, int(parts[2]))
        elif action == 'add':
            self.pending_access_inputs[chat_id] = {'created_at': time.time()}
            self._safe_edit_or_send(chat_id, 'Напишите Telegram ID человека — только цифры.\n'
                'Он может узнать его в этом боте кнопкой «Мой ID».\n'
                'После подтверждения он получит доступ к своему профилю.',
                keyboard([[('↩ Отмена', 'input:cancel')]]), message_id)
        elif action == 'user' and len(parts) == 3 and parts[2].isdigit():
            user_id = int(parts[2])
            if user_id not in self.settings.allowed_chat_ids:
                raise ValueError('Доступ этого пользователя уже отозван.')
            profiles = self._user_profiles(user_id) if not self._is_admin(user_id) else [
                p for p in self.adapter.get_profiles() if user_id in self.settings.profile_owners.get(p.key, [])]
            rows = [[('👤 Оставить только личный доступ' if self._is_admin(user_id) else '👑 Сделать администратором',
                      f'access:role:{user_id}:{"user" if self._is_admin(user_id) else "admin"}')],
                    [('🚫 Отозвать доступ', f'access:role:{user_id}:revoke')],
                    [('⬅ Пользователи', 'nav:access')]]
            self._safe_edit_or_send(chat_id, f'Telegram ID: {user_id}\n'
                f'Права: {"администратор" if self._is_admin(user_id) else "личный профиль"}\n'
                + '\n'.join(p.label for p in profiles)[:1800], keyboard(rows), message_id)
        elif action == 'role' and len(parts) == 4 and parts[2].isdigit() and parts[3] in {'user', 'admin', 'revoke'}:
            if int(parts[2]) not in self.settings.allowed_chat_ids:
                raise ValueError('Пользователь больше не имеет доступа. Обновите список.')
            self._confirm_access(chat_id, int(parts[2]), parts[3], message_id)
        else:
            raise ValueError('Кнопка устарела. Откройте пользователей заново.')

    def _confirm_access(self, chat_id: int, user_id: int, role: str, message_id=None) -> None:
        nonce = secrets.token_hex(6)
        self.access_confirmations[chat_id] = {'user_id': user_id, 'role': role, 'created_at': time.time(), 'nonce': nonce}
        meaning = {'user': 'Доступ только к своему профилю.', 'admin': 'Полный доступ ко всем профилям и настройкам.',
                   'revoke': 'Доступ будет закрыт. Профиль, вход и история останутся на компьютере.'}[role]
        self._safe_edit_or_send(chat_id, f'Telegram ID: {user_id}\n{meaning}\n\nСохранить эти права?', keyboard([
            [('✅ Подтвердить', f'access:confirm:{nonce}')], [('↩ Отмена', 'nav:access')]]), message_id)

    def _handle_access_input(self, chat_id: int, text: str) -> bool:
        pending = self.pending_access_inputs.get(chat_id)
        if not pending:
            return False
        if not self._is_admin(chat_id):
            self._clear_pending(chat_id)
            raise PermissionError('Права администратора отозваны.')
        if time.time() - pending['created_at'] > 600:
            self._clear_pending(chat_id)
            raise ValueError('Время ввода истекло. Нажмите «Добавить пользователя» ещё раз.')
        if not re.fullmatch(r'[1-9]\d{0,15}', text):
            raise ValueError('Нужен Telegram ID из цифр, например 123456789. Имя с @ сюда не подходит.')
        self.pending_access_inputs.pop(chat_id, None)
        self._confirm_access(chat_id, int(text), 'user')
        return True
