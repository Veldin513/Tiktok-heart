"""Persistent FIFO. A single dispatcher waits on process exit, never a timer."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import subprocess
import time
from contextlib import ExitStack, suppress

import psutil

from yara_app.fileio import atomic_write_text, file_lock, read_json
from yara_app.journal_writer import append_event
from yara_app.notifications import notify_worker_result
from yara_app.telegram_setup import parse_chat_ids

logger = logging.getLogger(__name__)
LONG_RUN_SECONDS = 2 * 60 * 60


class LoginRequired(ValueError):
    """A queued job has not started and can safely wait for login."""


def targets_fingerprint(profile) -> str:
    return hashlib.sha256(json.dumps(profile.raw.get('targets') or [], ensure_ascii=False,
                                    sort_keys=True).encode()).hexdigest()


def launch_revision(profile, messages, dry_run):
    # Вместе с адресатами фиксируем текст и режим, видимые при создании кнопки.
    data = [profile.key, targets_fingerprint(profile), messages['revision'], bool(dry_run)]
    return hashlib.sha256(json.dumps(data).encode()).hexdigest()[:24]


def cancellation_token(jobs):
    return hashlib.sha256(json.dumps(sorted(j['id'] for j in jobs)).encode()).hexdigest()[:20]


class WorkerQueue:
    def __init__(self, adapter):
        self.adapter = adapter
        self.path = adapter.control_dir / 'worker_queue.json'
        # launch_lock защищает выбор следующей заявки и запуск процесса.
        # dispatch_lock удерживает один диспетчер, в том числе пока он ждёт завершения процесса.
        self.launch_lock = adapter.control_dir / 'worker_launch'
        self.dispatch_lock = adapter.control_dir / 'worker_queue_dispatch'

    def read(self):
        data = read_json(self.path, {'waiting': [], 'current': None, 'history': []})
        if (not isinstance(data, dict) or not isinstance(data.get('waiting'), list)
                or not isinstance(data.get('history'), list)
                or not isinstance(data.get('awaiting_login', []), list)
                or len(data['waiting']) + len(data.get('awaiting_login', [])) > 100
                or data.get('current') is not None and not isinstance(data['current'], dict)):
            raise ValueError('Не удалось прочитать очередь. Данные сохранены; обратитесь к администратору.')
        data.setdefault('awaiting_login', [])  # Existing queues need no separate migration.
        data.setdefault('current', None)
        pending = data['waiting'] + data['awaiting_login']
        profiles = set()
        for index, item in enumerate(pending + ([data['current']] if data['current'] is not None else [])):
            if (not isinstance(item, dict) or not isinstance(item.get('id'), str)
                    or not isinstance(item.get('profile'), str) or not isinstance(item.get('fingerprint'), str)
                    or type(item.get('ignore_cooldown')) is not bool or type(item.get('boot_force')) is not bool
                    or type(item.get('dry_run')) is not bool
                    or item.get('requester') is not None and (type(item['requester']) is not int or item['requester'] <= 0)
                    or index < len(pending) and item['profile'] in profiles):
                raise ValueError('Очередь повреждена. Автоматический запуск остановлен, данные сохранены.')
            if index < len(pending):
                profiles.add(item['profile'])
        return data

    def _event(self, message, level='INFO'):
        # The GUI and Telegram process do not share the dispatcher's stderr.
        append_event(self.adapter.common_logs_dir / 'worker_queue.log', message, level)

    def save(self, data):
        data['history'] = data['history'][-50:]
        atomic_write_text(self.path, json.dumps(data, ensure_ascii=False, indent=2))

    def snapshot(self):
        try:
            data = self.read()
        except (ValueError, OSError):
            return {'waiting': [], 'awaiting_login': [], 'current': None, 'paused': True,
                    'error': 'Очередь не удалось прочитать. Данные сохранены; нужен администратор.'}
        labels = {p.key: p.label for p in self.adapter.get_profiles()}
        state = self.adapter.get_control_state()
        worker = self.adapter.get_worker_status()
        current = None
        if worker.running:
            profile = self.adapter._running_worker_profile(worker) or state.get('last_run_profile')
            if profile:
                current = {'profile': profile, 'label': labels.get(profile, profile),
                           'pid': worker.pid, 'started_at': worker.started_at}
        return {'cancel_token': cancellation_token(data['waiting'] + data['awaiting_login']),
                'resume_token': cancellation_token(data['waiting']) if data['waiting'] else '',
                'waiting': [{'cancel_token': cancellation_token([item]), 'profile': item['profile'], 'label': labels.get(item['profile'], item['profile']),
                             'id': item['id'], 'position': index + 1, 'created_at': item.get('created_at')}
                            for index, item in enumerate(data['waiting'])],
                'awaiting_login': [{'cancel_token': cancellation_token([item]), 'profile': item['profile'], 'label': labels.get(item['profile'], item['profile']),
                                    'id': item['id'], 'created_at': item.get('created_at'),
                                    'can_resume': self.adapter.profile_login_confirmed(item['profile'])}
                                   for item in data['awaiting_login']],
                'current': current, 'paused': bool(state.get('paused') or state.get('stop_requested'))}

    def position(self, profile):
        return next((item['position'] for item in self.snapshot()['waiting'] if item['profile'] == profile), None)

    def authorize(self, profile, actor):
        # actor хранит ID инициатора из Telegram. Для локального запуска и расписания он равен None.
        # К моменту выхода из очереди администратор мог отозвать доступ.
        if actor is not None:
            config = read_json(self.adapter.telegram_config_path, {})
            allowed = parse_chat_ids(config.get('allowed_chat_ids', []))
            admins = parse_chat_ids(config.get('admin_chat_ids', allowed))
            owners = parse_chat_ids((config.get('profile_owners') or {}).get(profile, []))
            if actor not in set(allowed) | set(admins) or actor not in admins and actor not in owners:
                raise PermissionError('Доступ к профилю изменился. Запуск из очереди отменён.')

    def enqueue_locked(self, profile, *, ignore_cooldown=False, requester=None):
        data = self.read()
        held = next((item for item in data['awaiting_login'] if item['profile'] == profile.key), None)
        if held is not None:
            # Validate the original request, including its original owner. A new
            # click must not rescue a revoked request by replacing its requester.
            self._validate(held)
            if not self.adapter.profile_login_confirmed(profile.key):
                raise LoginRequired('Сначала войдите в TikTok для этого профиля, затем нажмите «Запустить».')
            data['awaiting_login'].remove(held)
            # The old boot exception is no longer current after waiting for login.
            held.update(boot_force=False, ignore_cooldown=ignore_cooldown)
            held.pop('blocked_at', None)
            data['waiting'].append(held)
            self.save(data)
            self._event(f'Заявка профиля {profile.key} возвращена после входа. Место {len(data["waiting"])}.')
            return len(data['waiting'])
        position = next((i + 1 for i, item in enumerate(data['waiting']) if item['profile'] == profile.key), None)
        if position is not None:
            changed = False
            if ignore_cooldown and data['waiting'][position - 1].get('requester') == requester:
                data['waiting'][position - 1]['ignore_cooldown'] = True
                changed = True
            if (data['waiting'][position - 1].get('requester') == requester
                    and str(os.getenv('WORKER_FORCE_SEND_ON_BOOT', '')).lower() in {'1', 'true', 'yes', 'on'}):
                data['waiting'][position - 1]['boot_force'] = True
                changed = True
            if changed:
                self.save(data)
            return position
        if len(data['waiting']) + len(data['awaiting_login']) >= 100:
            raise ValueError('Очередь заполнена. Дождитесь завершения отправок.')
        data['waiting'].append({'id': secrets.token_hex(12), 'profile': profile.key, 'requester': requester,
            'ignore_cooldown': ignore_cooldown,
            'dry_run': bool(self.adapter.get_control_state().get('dry_run')),
            'boot_force': str(os.getenv('WORKER_FORCE_SEND_ON_BOOT', '')).lower() in {'1', 'true', 'yes', 'on'},
            'message_revision': self.adapter.get_profile_messages(profile.key)['revision'],
            'created_at': time.time(), 'fingerprint': targets_fingerprint(profile)})
        self.save(data)
        self._event(f'Профиль {profile.key} добавлен в очередь. Место {len(data["waiting"])}.')
        return len(data['waiting'])

    def cancel(self, profile=None, *, expected_token=None):
        with file_lock(self.launch_lock):
            data = self.read()
            if expected_token is not None:
                jobs = [job for job in data['waiting'] + data['awaiting_login']
                        if profile is None or job['profile'] == profile]
                if not jobs or cancellation_token(jobs) != expected_token:
                    raise ValueError('Очередь уже изменилась. Откройте её заново.')
            removed = []
            for name in ('waiting', 'awaiting_login'):
                removed.extend(item for item in data[name] if profile is None or item['profile'] == profile)
                data[name] = [item for item in data[name] if profile is not None and item['profile'] != profile]
            for item in removed:
                data['history'].append({**item, 'status': 'cancelled', 'finished_at': time.time()})
            self.save(data)
            if removed:
                scope = f' для профиля {profile}' if profile else ''
                self._event(f'Отменено заявок{scope}: {len(removed)}.')
            return len(removed)

    def kick(self):
        data = self.read()
        if not data['waiting'] and not data.get('current'):
            return True
        try:
            with file_lock(self.dispatch_lock, timeout=0):
                pass
        except TimeoutError:
            return True
        script = self.adapter.base_dir / 'scripts' / 'worker_queue_runner.py'
        if not script.is_file():
            self._event('Не найден файл запуска очереди. Проверьте установку приложения.', 'ERROR')
            return False
        env = os.environ.copy()
        env.pop('WORKER_FORCE_SEND_ON_BOOT', None)
        env.update(YARA_BASE_DIR=str(self.adapter.base_dir), PYTHONIOENCODING='utf-8', PYTHONUTF8='1')
        env['PYTHONPATH'] = str(self.adapter.base_dir) + os.pathsep + env.get('PYTHONPATH', '')
        output = self.adapter.common_logs_dir / 'worker_queue.log'
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open('a', encoding='utf-8') as log:
            subprocess.Popen([self.adapter._resolve_python_executable(prefer_windowless=True), '-u', str(script),
                              '--base-dir', str(self.adapter.base_dir)], cwd=str(self.adapter.base_dir),
                             env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                             **self.adapter._windows_subprocess_kwargs(hide_window=True))
        return True

    def _validate(self, job):
        profile = next((p for p in self.adapter.get_profiles() if p.key == job['profile']), None)
        if profile is None or not profile.enabled:
            raise ValueError('Профиль удалён или отключён. Запуск из очереди отменён.')
        if not profile.raw.get('targets'):
            raise ValueError('В профиле нет получателя. Укажите его и запустите отправку ещё раз.')
        if bool(self.adapter.get_control_state().get('dry_run')) != job['dry_run']:
            raise ValueError('Режим проверки или отправки изменился. Нажмите запуск ещё раз для выбранного режима.')
        self.authorize(profile.key, job.get('requester'))
        if targets_fingerprint(profile) != job['fingerprint']:
            raise ValueError('Получатели изменились. Нажмите запуск ещё раз, чтобы подтвердить новый список.')
        if job.get('message_revision') != self.adapter.get_profile_messages(profile.key)['revision']:
            raise ValueError('Текст изменился или заявка создана в старой версии. Проверьте текст и запустите заново.')
        if self.needs_login(profile.key):
            raise LoginRequired('Нужно войти в TikTok. Заявка сохранена; после входа нажмите «Запустить».')
        return profile

    def needs_login(self, profile):
        from yara_app.native_login import LOGIN_PENDING

        root = self.adapter._bot_profile_root(profile)
        return ((root / 'state' / 'session_import_required.json').exists()
                or (root / 'browser' / LOGIN_PENDING).exists()
                or self.adapter._session_validation_summary(root).get('valid') is False)

    def _report_failed(self, job, message):
        notify_worker_result(self.adapter, {'profile_name': job['profile'], 'failed_count': 1,
            'results': [{'target': '__run__', 'reason': 'queue_blocked', 'error': message}]},
            status='failed', reason='queue_blocked')

    def _finish(self, job, status, error=None):
        with file_lock(self.launch_lock):
            data = self.read()
            if data.get('current') and data['current'].get('id') == job['id']:
                data['current'] = None
                data['history'].append({**job, 'status': status, 'finished_at': time.time(), 'error': error})
                self.save(data)
                if status == 'finished':
                    self._event(f'Завершён процесс профиля {job["profile"]}. Результат указан в истории запусков.')
                else:
                    self._event(f'Не удалось выполнить заявку профиля {job["profile"]}. Проверьте настройки и вход.', 'ERROR')

    @staticmethod
    def wait_for_process(pid):
        with suppress(psutil.NoSuchProcess):
            # On Windows this blocks on a process handle, without periodic
            # queue checks. PID reuse cannot redirect an already opened handle.
            psutil.Process(pid).wait(timeout=LONG_RUN_SECONDS)

    def run(self):
        with ExitStack() as lease:
            try:
                lease.enter_context(file_lock(self.dispatch_lock, timeout=0))
            except TimeoutError:
                return
            self._run_owned(lease)

    def _run_owned(self, lease):
        warned_pid = None
        while True:
            failure = None
            awaiting_login = None
            interrupted = None
            job = None
            with file_lock(self.launch_lock):
                data = self.read()
                status = self.adapter.get_worker_status()
                current = data.get('current')
                # Windows may hand off to a child with a different PID. Only a
                # known different profile proves a live worker is unrelated.
                active = self.adapter._running_worker_profile(status) if current and status.running else None
                if current and (not status.running or (active and active != current['profile'])):
                    interrupted = current
                    data['current'] = None
                    data['history'].append({**current, 'status': 'interrupted', 'finished_at': time.time()})
                    self.save(data)
                    self._event(f'Запуск профиля {current["profile"]} прерван. Проверьте чат перед повтором.', 'WARNING')
                    current = None
                if status.running:
                    pid = status.pid
                else:
                    state = self.adapter.get_control_state()
                    if state.get('paused') or state.get('stop_requested') or not data['waiting']:
                        pid = None
                        # Release before the launch lock: an enqueue arriving at
                        # shutdown must see that it needs a new dispatcher.
                        lease.close()
                    else:
                        job = data['waiting'].pop(0)
                        data['current'] = job
                        self.save(data)  # Claim before starting; never replay an uncertain launch.
                        try:
                            self._validate(job)
                        except LoginRequired as exc:
                            # Only pre-launch validation can put a job on hold.
                            # Once launch begins, an exception has an uncertain
                            # result and must never become a retryable login job.
                            awaiting_login = str(exc) or 'Нужно войти в TikTok для этого профиля.'
                            data['current'] = None
                            data['awaiting_login'].append({**job, 'blocked_at': time.time()})
                            self.save(data)
                            self._event(f'Заявка сохранена. Нужен вход в профиль {job["profile"]}.', 'WARNING')
                            pid = None
                        except Exception as exc:
                            failure = str(exc) or 'Не удалось проверить заявку из очереди.'
                            pid = None
                        else:
                            try:
                                started = self.adapter._start_worker_profile(job['profile'],
                                    ignore_cooldown=job['ignore_cooldown'], boot_force=job['boot_force'])
                                if not started.running or not started.pid:
                                    raise RuntimeError('Не удалось запустить отправку из очереди.')
                            except Exception as exc:
                                failure = str(exc) or 'Не удалось запустить отправку из очереди.'
                                pid = None
                            else:
                                pid = started.pid
                                job = {**job, 'pid': pid, 'started_at': time.time()}
                                data['current'] = job
                                try:
                                    self.save(data)
                                except OSError:
                                    # The claim is already durable. Losing metadata
                                    # must not turn a live worker into a failed run.
                                    logger.warning('Не удалось записать PID %s в очередь. Ожидаю завершения процесса.', pid)
                                self._event(f'Начат запуск профиля {job["profile"]} из очереди.')
            if interrupted:
                self._report_failed(interrupted, 'Результат прерванного запуска нужно проверить. Автоматического повтора нет.')
            if awaiting_login is not None:
                self._report_failed(job, awaiting_login)
                continue
            if failure is not None:
                self._finish(job, 'failed', failure)
                self._report_failed(job, failure)
                continue
            if pid is None:
                return
            # Ждём вне launch_lock, чтобы кнопки остановки и добавления в очередь оставались доступны.
            try:
                self.wait_for_process(pid)
            except psutil.TimeoutExpired:
                # Не завершаем процесс по одному PID и не повторяем неподтверждённую отправку.
                if warned_pid != pid and self.adapter.get_worker_status().pid == pid:
                    logger.warning('Отправка длится более двух часов. Проверьте процесс %s и очередь.', pid)
                    warned_pid = pid
                continue
            warned_pid = None
            # A Windows Python launcher may have a runtime child with another
            # PID. Continue waiting until that worker, too, has really exited.
            if self.adapter.get_worker_status().running:
                continue
            if job is None:
                job = current
            if job:
                self._finish(job, 'finished')
