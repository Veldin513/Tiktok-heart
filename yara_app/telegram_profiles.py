"""Profile-scoped Telegram controls. Every callback rechecks ownership."""
from __future__ import annotations

import hashlib
import re
import secrets
import time
from contextlib import contextmanager

from yara_app.fileio import file_lock
from yara_app.native_login import LOGIN_PENDING, read_login_attempt
from yara_app.notifications import report_priority, telegram_text
from yara_app.profile_settings import RECOVERY_NOTICE
from yara_app.run_activity import activity_from_history
from yara_app.telegram_setup import ACCESS_CONFIRMATION_SECONDS, TelegramSetup, access_scope
from yara_app.worker_queue import cancellation_token, launch_revision, valid_worker_identity

UNKNOWN_LAUNCH = 'Не удалось определить время запуска. Проверьте задание на компьютере.'
STOPPING_NOTICE = 'Дождитесь завершения остановки. Если ожидание затянулось, проверьте диагностику на компьютере.'
ACCESS_CHANGED_NOTICE = 'Права Telegram изменились. Отмените заявку.'


def keyboard(rows):
    return {'inline_keyboard': [[{'text': label, 'callback_data': data} for label, data in row] for row in rows]}


def profile_edit_notice(message: str, result: dict) -> str:
    if result.get('queue_update_failed'):
        return message + ' Не удалось обновить очередь. Проверьте ожидающие заявки.'
    if result.get('cancelled_jobs'):
        return message + ' Заявка с прежними настройками удалена из очереди.'
    return message


def profile_token(key: str) -> str:
    # Короткий идентификатор для кнопок. Права проверяет _profile_by_token при нажатии.
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def _new_input(**fields) -> dict:
    issued_ns = time.time_ns()
    return dict(fields, created_at=issued_ns / 1_000_000_000, issued_ns=issued_ns)


def target_token(target: dict) -> str:
    return hashlib.sha256(repr((target['name'], target.get('url'))).encode()).hexdigest()[:10]


def run_token(pid, started_at) -> str | None:
    if not valid_worker_identity(pid, started_at):
        return None
    return hashlib.sha256(repr((pid, started_at)).encode()).hexdigest()[:16]


class PersonalProfileControls:
    def _clear_pending(self, chat_id: int) -> None:
        self.pending_profile_inputs.pop(chat_id, None)
        self.pending_access_inputs.pop(chat_id, None)
        self.access_confirmations.pop(chat_id, None)

    def _input_expired(self, chat_id: int, pending: dict) -> bool:
        # A transfer followed by a return can leave the same owner but invalidate consent.
        return (time.time() - pending['created_at'] > ACCESS_CONFIRMATION_SECONDS or
                self.settings.access_changed_ns.get(str(chat_id), 0) > pending['issued_ns'])

    def _is_admin(self, chat_id: int) -> bool:
        admins = getattr(self.settings, 'admin_chat_ids', None)
        return chat_id in (self.settings.allowed_chat_ids if admins is None else admins)

    def _can_access_profile(self, chat_id: int, key: str) -> bool:
        return self._is_admin(chat_id) or (
            self._authorized(chat_id) and chat_id in getattr(self.settings, 'profile_owners', {}).get(key, [])
        )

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
        if state.get('settings_recovered_at') and state.get('paused') and not state.get('stop_requested'):
            notice = RECOVERY_NOTICE
        return ('Общее состояние\n'
                f'{activity}: {"выполняется" if running else "не запущена"}\n'
                f'Профиль общего расписания: {active}\n'
                f'Режим: {"проверка" if state.get("dry_run") else "отправка"}\n'
                f'Общая пауза: {"включена" if state.get("paused") else "выключена"}\n'
                f'Профилей: {len(profiles)}\n\n'
                f'{notice}')

    def _no_profiles_text(self, chat_id: int) -> str:
        for profile in self.adapter.get_profiles():
            source = profile.raw.get('source')
            if isinstance(source, dict) and source.get('telegram_owner_id') == chat_id:
                return 'Нет доступных профилей. Обратитесь к администратору и сообщите свой Telegram ID.'
        return 'Личный профиль ещё не создан. Отправьте /start.'

    def _view_status(self, chat_id: int) -> str:
        if self._is_admin(chat_id):
            return self._admin_status(self.adapter.get_control_state(), self.adapter.get_worker_status().running,
                                      self.adapter.get_profiles())
        profiles = self._user_profiles(chat_id)
        if not profiles:
            return self._no_profiles_text(chat_id)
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
        text = 'Выберите профиль' if profiles else self._no_profiles_text(chat_id)
        if pages > 1:
            text += f' · {page + 1}/{pages}'
        self._safe_edit_or_send(chat_id, text, keyboard(rows), message_id)

    def _login_attempt(self, profile_key: str) -> tuple[dict, str]:
        pending = self.adapter._bot_profile_root(profile_key) / 'browser' / LOGIN_PENDING
        return read_login_attempt(pending)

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
        access_changed = bool((waiting or held or {}).get('access_changed'))
        attempt, login_revision = self._login_attempt(profile.key)
        confirmed = not access_changed and not login_revision and self.adapter.profile_login_confirmed(profile.key)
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
            run = run_token(current.get('pid'), current.get('started_at'))
            if run:
                rows.append([(stop_label, prefix + 'stop:' + run)])
            else:
                lines.append(UNKNOWN_LAUNCH)
        elif access_changed:
            lines.append(ACCESS_CHANGED_NOTICE)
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
        if login_revision and not access_changed:
            flow = attempt.get('flow')
            location = {'desktop': 'в приложении', 'telegram': 'в чате'}.get(flow, 'на компьютере')
            lines.append(f'Завершите вход {location}.')
            if flow not in {'telegram', 'desktop'}:
                rows.append([('Я вошёл — проверить', prefix + 'verify:' + login_revision)])
            rows.append([('Отменить вход', prefix + 'cancel_login:' + login_revision)])
        elif not confirmed and not running and not access_changed:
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
                label = 'Отменить заявку' if access_changed else 'Убрать из очереди'
                rows.append([(label, f'q:{profile_token(profile.key)}:cancel:{cancellation_token([waiting or held])}')])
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
            count = state['streak_count']
            streak = f'🔥 {count}' if count is not None else 'серия недоступна'
            lines.append(f'{number}{label} · {streak}')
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
        return self._safe_edit_or_send(chat_id, '\n'.join(lines), keyboard(rows), message_id,
                                       home=personal_home, profile_key=profile.key) and running

    def _profile_history_text(self, profile) -> str:
        history = self.adapter.get_run_history_snapshot(profile.key, limit=300)
        activity = activity_from_history(self.adapter, profile.key, history, target_priority=report_priority)
        lines = [profile.label[:160], 'Последние запуски']
        if activity['notice']:
            lines.append(activity['notice'])
        for run in activity['runs'][:6]:
            view = run['outcome']
            start = len(lines)
            try:
                stamp = time.strftime('%d.%m.%Y %H:%M:%S', time.localtime(run['at'])) if run['at'] else 'Время неизвестно'
            except (OSError, OverflowError, ValueError):
                stamp = 'Время неизвестно'
            lines.append(f"\n{stamp} · {view['label']}")
            total = run['total'] or 0
            if total > 1 and not run['check'] and view['code'] not in {'skipped', 'stopped'}:
                lines.append(f"Принято TikTok: {view['confirmed_count']} из {total}")
            reason = run['reason']
            if reason:
                lines.append(reason)
            for target in run['targets'][:4]:
                detail = target['label']
                if detail == view['label'] or detail == reason:
                    detail = ''
                else:
                    detail = detail.removeprefix(view['label'] + '. ')
                name = target['name']
                if len(name) > 52:
                    name = name[:51] + '…'
                lines.append('• ' + name + (f' · {detail}' if detail else ''))
            if len(run['targets']) > 4:
                lines.append('Другие адресаты — в журнале приложения.')
            if len('\n'.join(lines).encode('utf-16-le', errors='replace')) > 3700 * 2:
                lines[start:] = ['Другие запуски — в журнале приложения.']
                break
        if not activity['runs']:
            # Older releases wrote individual receipts without a run boundary.
            items = [item for item in history['items'] if item.get('event') == 'target_result'][-6:]
            if not items:
                lines.append('Завершённых запусков пока нет.')
            for item in reversed(items):
                result = item['outcome']
                lines.append(f"{item.get('time') or ''} · {item.get('target') or ''}: {result['label']}")
                if result['code'] == 'accepted' and item.get('message'):
                    lines.append(str(item['message'])[:400])
        return telegram_text('\n'.join(lines), 3800)

    @contextmanager
    def _local_change(self, chat_id: int):
        # The menu was built under this scope. Keep it stable only for the
        # local mutation. Never retain the config lock while talking to Telegram.
        with file_lock(self.adapter.telegram_config_path):
            self._check_access_snapshot(chat_id)
            yield

    def _handle_profile_callback(self, chat_id: int, message_id: int, data: str) -> None:
        parts = data.split(':')
        if len(parts) < 3:
            raise ValueError('Кнопка устарела. Отправьте /start.')
        pending = self.pending_profile_inputs.get(chat_id)
        action = parts[2]
        if action in {'delete', 'shared_apply'} and pending and parts[-1] != pending.get('token'):
            raise ValueError('Подтверждение устарело. Откройте профиль заново.')
        self._clear_pending(chat_id)
        profile = self._profile_by_token(chat_id, parts[1])
        if action in {'delete', 'shared_apply'} and (
                not pending or pending['action'] != action or pending['profile'] != profile.key
                or self._input_expired(chat_id, pending)):
            raise ValueError('Подтверждение устарело. Откройте профиль заново.')
        if action == 'open':
            self._send_profile_panel(chat_id, profile, message_id, page=int(parts[3]) if len(parts) == 4 else 0)
            return
        if action == 'messages':
            messages = self.adapter.get_profile_messages(profile.key)
            self.pending_profile_inputs[chat_id] = _new_input(
                profile=profile.key, action='messages', revision=messages['revision'])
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
                keyboard(rows), message_id, profile_key=profile.key)
            return
        if action == 'shared_messages':
            current = self.adapter.get_profile_messages(profile.key)
            if len(parts) != 4 or current['source'] != 'personal' or parts[3] != current['revision'][:12]:
                raise ValueError('Текст изменился. Откройте «Мой текст» заново.')
            shared = self.adapter.get_message_pool_snapshot()
            count = shared['stats']['count']
            if not count:
                raise ValueError('В общем наборе нет сообщений. Личный текст сохранён без изменений.')
            token = secrets.token_hex(8)
            with self._local_change(chat_id):
                self.pending_profile_inputs[chat_id] = _new_input(
                    action='shared_apply', profile=profile.key, token=token,
                    revision=current['revision'], shared_revision=shared['revision'])
            rows = [[('Перейти на общий набор', f'p:{parts[1]}:shared_apply:{token}')], [('Отмена', 'input:cancel')]]
            self._safe_edit_or_send(chat_id, f'{profile.label} · В общем наборе сообщений: {count}.\n'
                'Личный текст будет удалён. Если профиль ждёт запуска, его заявка будет отменена.',
                keyboard(rows), message_id, profile_key=profile.key)
            return
        if action == 'shared_apply':
            if len(parts) != 4:
                raise ValueError('Подтверждение устарело. Откройте «Мой текст» заново.')
            with self._local_change(chat_id):
                result = self.adapter.save_profile_messages(profile.key, use_shared=True,
                    expected_revision=pending['revision'], expected_shared_revision=pending['shared_revision'])
            notice = profile_edit_notice('✅ Используется общий набор сообщений.', result)
            self._send_profile_panel(chat_id, profile, message_id, notice=notice)
            return
        if action == 'history':
            self._safe_edit_or_send(chat_id, self._profile_history_text(profile),
                keyboard([[('⬅ К профилю', f'p:{parts[1]}:open')]]), message_id, profile_key=profile.key)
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
            expected = parts[4] if action == 'remove' else pending['fingerprint']
            if fingerprint != expected or (action == 'delete' and pending['index'] != index):
                raise ValueError('Адресат изменён. Откройте профиль заново.')
            if action == 'remove':
                token = secrets.token_hex(8)
                self.pending_profile_inputs[chat_id] = _new_input(
                    action='delete', profile=profile.key, token=token, index=index, fingerprint=fingerprint)
                self._safe_edit_or_send(chat_id, f"Убрать {target['name']} из профиля? История сохранится.",
                    keyboard([[('Удалить', f'p:{parts[1]}:delete:{index}:{token}')],
                              [('↩ Отмена', f'p:{parts[1]}:open')]]), message_id, profile_key=profile.key)
                return
            with self._local_change(chat_id):
                result = self.adapter.remove_target(profile.key, index, expected_name=target['name'], expected_url=target.get('url'))
            profile = self._profile_by_token(chat_id, parts[1])
            self._send_profile_panel(chat_id, profile, message_id, notice=profile_edit_notice('✅ Адресат удалён.', result))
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
            pending = _new_input(profile=profile.key, action=action, index=index,
                                 name=target['name'] if target else None, url=target.get('url') if target else None)
            prompt = 'Пришлите @ник или ссылку на профиль TikTok.'
            if target:
                who = target.get('url') or target['name']
                if action == 'streak':
                    count = self.adapter.get_target_state(target['name'], profile.key)['streak_count']
                    pending['expected_streak'] = count
                    current = f'Сейчас дней в серии: {count}.' if count is not None else 'Число дней недоступно.'
                    prompt = f'{who}\n{current}\nСколько дней в серии? Напишите число.'
                else:
                    prompt = f'Кто заменит {who}?\n{prompt}\nУ нового адресата серия начнётся с нуля.'
            self.pending_profile_inputs[chat_id] = pending
            self._safe_edit_or_send(chat_id, profile.label + '\n\n' + prompt,
                                    keyboard([[('↩ Отмена', 'input:cancel')]]), message_id, profile_key=profile.key)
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
                self.settings = self._load_settings()
                profile = self._profile_by_token(chat_id, parts[1])
                run = run_token(worker.pid, worker.started_at)
                if not worker.running or not run or parts[3:] != [run]:
                    raise ValueError('Кнопка устарела. Откройте профиль заново.')
                result = self.adapter.stop_profile_worker(profile.key)
            checking = self.adapter.get_control_state().get('dry_run')
            if result.running:
                text = 'Останавливаем проверку…' if checking else 'Останавливаем отправку…'
            else:
                text = '⏹ Проверка остановлена. Расписание сохранено.' if checking else '⏹ Отправка остановлена. Расписание сохранено.'
        elif action == 'login':
            if self.login.current(chat_id) or self.login.for_profile(profile.key) or self._login_attempt(profile.key)[1]:
                raise ValueError('Вход уже начат. Завершите или отмените его в профиле.')
            self._check_access_snapshot(chat_id, profile_key=profile.key)
            self.adapter.begin_dedicated_login(profile.key)
            text = 'На компьютере открылся TikTok. Войдите, закройте окно и нажмите «Я вошёл — проверить».'
        elif action in {'verify', 'cancel_login'}:
            attempt, revision = self._login_attempt(profile.key)
            flow = attempt.get('flow')
            if not revision or parts[3:] != [revision] or (action == 'verify' and flow in {'telegram', 'desktop'}):
                raise ValueError('Кнопка устарела. Откройте профиль заново.')
            session = self.login.for_profile(profile.key) if action == 'cancel_login' else None
            self._check_access_snapshot(chat_id, profile_key=profile.key)
            if action == 'verify':
                result = self.adapter.finish_dedicated_login(profile.key, expected_revision=revision)
                text = str(result.get('message') or ('✅ Вход подтверждён. Можно запускать отправку.' if result.get('verified') else
                                                   'Проверка завершена. Обновите профиль, чтобы увидеть состояние входа.'))
            else:
                if session:
                    if flow != 'telegram' or session.id != attempt.get('id'):
                        raise ValueError('Кнопка устарела. Откройте профиль заново.')
                    self.login.cancel(session.owner, expected_session=session)
                else:
                    # After a restart only the marker may remain. The adapter checks
                    # the revision under the browser lease before removing it.
                    self.adapter.cancel_dedicated_login(profile.key, expected_revision=revision)
                text = 'Незавершённый вход отменён.'
        elif action in {'enabled', 'enable', 'disable', 'activate'}:
            if not self._is_admin(chat_id):
                raise PermissionError('Эта настройка доступна только администратору.')
            if action == 'enabled':
                text = 'Меню обновилось. Проверьте состояние профиля и выберите действие.'
            elif action != 'activate':
                with self._local_change(chat_id):
                    profile = self.adapter.set_profile_enabled(profile.key, action == 'enable')
                text = 'Профиль включён.' if profile.enabled else 'Профиль отключён.'
            else:
                with self._local_change(chat_id):
                    self.adapter.set_active_profile_key(profile.key)
                text = '📅 Этот профиль выбран для общего расписания на компьютере.'
        else:
            raise ValueError('Неизвестная кнопка. Обновите профиль.')
        # A long login verification may finish after reassignment or deletion.
        self.settings = self._load_settings()
        profile = self._profile_by_token(chat_id, parts[1])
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
            reason = f': {ACCESS_CHANGED_NOTICE}' if item.get('access_changed') else ''
            lines.append(f'{item["position"]}. {item["label"]}{reason}')
            rows.append([(f'Отменить: {item["label"][:35]}', f'q:{profile_token(item["profile"])}:cancel:{cancellation_token([item])}')])
        held = [item for item in snapshot.get('awaiting_login', []) if self._can_access_profile(chat_id, item['profile'])]
        for item in held[:30]:
            if item.get('access_changed'):
                lines.append(f'{item["label"]}: {ACCESS_CHANGED_NOTICE}')
            else:
                lines.append(f'{item["label"]}: {"вход подтверждён" if item["can_resume"] else "нужен вход"}. Заявка сохранена.')
            rows.append([(f'Открыть: {item["label"][:35]}', f'p:{profile_token(item["profile"])}:open'),
                         ('Отменить', f'q:{profile_token(item["profile"])}:cancel:{cancellation_token([item])}')])
        if not visible and not held and not snapshot.get('error'):
            lines.append('Ваших ожидающих запусков нет.' if not self._is_admin(chat_id) else 'Ожидающих запусков нет.')
        runnable = any(not item.get('access_changed') for item in visible)
        if runnable:
            lines.append('Профили запускаются по очереди. Повторное нажатие не создаёт копию.')
        if self._is_admin(chat_id) and (visible or held):
            if not state.get('stop_requested') and not snapshot.get('error'):
                if state.get('paused'):
                    rows.append([('Управление паузой', 'nav:control')])
                elif runnable and not current and not snapshot.get('paused') and snapshot.get('resume_token'):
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
                with self._local_change(chat_id):
                    self.adapter.worker_queue().cancel(expected_token=token)
                text = 'Ожидающие запуски отменены.'
            elif parts[1] == 'resume' and parts[2] == 'run':
                with self._local_change(chat_id):
                    resumed = self.adapter.resume_displayed_queue(token)
                if not resumed:
                    raise ValueError('Не удалось запустить очередь. Обновите приложение на компьютере.')
                text = 'Очередь продолжена.'
            else:
                raise ValueError('Кнопка устарела.')
        else:
            profile = self._profile_by_token(chat_id, parts[1])
            if parts[2] != 'cancel':
                raise ValueError('Кнопка устарела.')
            with self._local_change(chat_id):
                removed = self.adapter.worker_queue().cancel(profile.key, expected_token=token)
            text = 'Ожидающий запуск отменён.' if removed else 'Заявка уже вышла из очереди.'
        self._send_worker_queue(chat_id, message_id, text)

    def _handle_profile_input(self, chat_id: int, text: str) -> bool:
        pending = self.pending_profile_inputs.get(chat_id)
        if not pending:
            return False
        if self._input_expired(chat_id, pending):
            self.pending_profile_inputs.pop(chat_id, None)
            self.api.send_message(chat_id, 'Запрос устарел. Выберите кнопку ещё раз.')
            return True
        profile = next((item for item in self._user_profiles(chat_id) if item.key == pending['profile']), None)
        if profile is None:
            self.pending_profile_inputs.pop(chat_id, None)
            raise PermissionError('Доступ к этому профилю отозван.')
        if pending['action'] in {'shared_apply', 'delete'}:
            self.api.send_message(chat_id, 'Подтвердите действие кнопкой или отмените его командой /cancel.')
            return True
        if self.adapter.get_profile_worker_status(profile.key).running:
            raise ValueError('Дождитесь окончания отправки и повторите ввод.')
        # Ownership may change during the worker check. Use the same lock as
        # TelegramSetup for the last access check and local write, never for HTTP.
        with file_lock(self.adapter.telegram_config_path):
            self.settings = self._load_settings()
            profile = next((p for p in self._user_profiles(chat_id) if p.key == pending['profile']), None)
            if profile is None or self._input_expired(chat_id, pending):
                self._clear_pending(chat_id)
                raise PermissionError('Права доступа изменились. Откройте профиль заново.')
            message = self._save_profile_input(chat_id, profile, pending, text)
            self.pending_profile_inputs.pop(chat_id, None)
            updated = next((p for p in self.adapter.get_profiles() if p.key == profile.key), None)
        if updated is not None:
            self._send_profile_panel(chat_id, updated, notice='✅ ' + message)
        return True

    def _save_profile_input(self, chat_id: int, profile, pending: dict, text: str) -> str:
        if pending['action'] == 'messages':
            result = self.adapter.save_profile_messages(profile.key, text, expected_revision=pending['revision'])
            message = profile_edit_notice('Свой текст сохранён.', result)
        elif pending['action'] == 'streak':
            if not re.fullmatch(r'\d{1,7}', text) or int(text) > 1000000:
                raise ValueError('Пришлите целое число от 0 до 1000000 или /cancel.')
            targets = profile.raw.get('targets') or []
            index = pending['index']
            try:
                if index >= len(targets) or targets[index]['name'] != pending['name'] or targets[index].get('url') != pending['url']:
                    raise ValueError('Адресат уже изменён. Выберите его заново.')
                with self.adapter.displayed_target(profile.key, pending['name'], pending['url'] or ''):
                    if self.adapter.get_profile_worker_status(profile.key).running:
                        raise RuntimeError('Дождитесь окончания отправки и повторите ввод.')
                    self.adapter.set_target_streak(pending['name'], int(text), profile.key,
                                                   expected_count=pending['expected_streak'])
            except ValueError:
                self._clear_pending(chat_id)
                raise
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
        return message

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

    def _change_access(self, actor_id: int, user_id: int, role: str, *, expected_scope=None, issued_ns=None) -> None:
        TelegramSetup(self.adapter).change_access(actor_id, user_id, role, expected_scope=expected_scope, issued_ns=issued_ns)
        self.settings = self._load_settings()
        self._clear_pending(user_id)
        self._running_panels.pop(user_id, None)
        for admin, pending in list(self.access_confirmations.items()):
            if pending['user_id'] == user_id:
                self.access_confirmations.pop(admin, None)
        session = self.login.current(user_id)
        if session and (not self._authorized(user_id) or not self._can_access_profile(user_id, session.profile)):
            self.login.cancel(user_id)

    def _handle_access_callback(self, chat_id: int, message_id: int | None, data: str) -> None:
        if not self._is_admin(chat_id):
            self._clear_pending(chat_id)
            raise PermissionError('Права пользователей меняет только администратор.')
        parts = data.split(':')
        action = parts[1]
        if action == 'confirm':
            pending = self.access_confirmations.pop(chat_id, None)
            if (not pending or len(parts) != 3 or parts[2] != pending['nonce']
                    or time.time() - pending['created_at'] > ACCESS_CONFIRMATION_SECONDS):
                raise ValueError('Подтверждение устарело. Выберите пользователя заново.')
            self._change_access(chat_id, pending['user_id'], pending['role'], expected_scope=pending['scope'],
                                issued_ns=pending['issued_ns'])
            if self._is_admin(chat_id):
                self._send_access(chat_id, message_id)
            else:
                self.api.send_message(chat_id, 'Права сохранены. Вы больше не администратор.')
            return
        self._clear_pending(chat_id)
        if action == 'page' and len(parts) == 3 and parts[2].isdigit():
            self._send_access(chat_id, message_id, int(parts[2]))
        elif action == 'add':
            self.pending_access_inputs[chat_id] = _new_input()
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
        scope = access_scope(user_id, self.settings.allowed_chat_ids, self.settings.admin_chat_ids,
                             self.settings.profile_owners)
        self.access_confirmations[chat_id] = {'user_id': user_id, 'role': role, 'created_at': time.time(),
                                              'nonce': nonce, 'scope': scope, 'issued_ns': time.time_ns()}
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
        if self._input_expired(chat_id, pending):
            self._clear_pending(chat_id)
            raise ValueError('Запрос устарел. Нажмите «Добавить пользователя» ещё раз.')
        if not re.fullmatch(r'[1-9]\d{0,15}', text):
            raise ValueError('Нужен Telegram ID из цифр, например 123456789. Имя с @ сюда не подходит.')
        self.pending_access_inputs.pop(chat_id, None)
        if int(text) in self.settings.allowed_chat_ids:
            self._handle_access_callback(chat_id, None, f'access:user:{text}')
        else:
            self._confirm_access(chat_id, int(text), 'user')
        return True
