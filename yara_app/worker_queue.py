"""Persistent FIFO. A single dispatcher waits on process exit, never a timer."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import subprocess
import time
from contextlib import ExitStack, suppress

import psutil

from yara_app.fileio import atomic_write_text, file_lock, read_json
from yara_app.journal_writer import append_event
from yara_app.notifications import notify_worker_result
from yara_app.redaction import redact_secrets
from yara_app.run_activity import attempt_rows
from yara_app.run_history import append_run_event, run_file_stat
from yara_app.telegram_setup import ProfileAccess

logger = logging.getLogger(__name__)
LONG_RUN_SECONDS = 2 * 60 * 60


class UnresolvedQueueRun(ValueError):
    """The dispatcher owns the previous result. No new job was accepted."""

    def __init__(self, dispatcher_ready: bool):
        self.dispatcher_ready = dispatcher_ready
        detail = ('Проверьте его итог в журнале перед повтором.' if dispatcher_ready else
                  'Не удалось возобновить очередь. Проверьте раздел «Профили и очередь».')
        super().__init__('Предыдущий запуск ещё не подтверждён. ' + detail)


class QueueAccessChanged(PermissionError):
    """The original Telegram grant is no longer valid for this queued job."""

    def __init__(self, *, held: bool):
        self.held = held
        action = ('Отмените заявку в очереди и запустите заново.' if held
                  else 'Старая заявка недействительна. Запустите заново.')
        super().__init__('Права Telegram изменились. ' + action)


class LoginRequired(ValueError):
    """A queued job has not started and can safely wait for login."""


def targets_fingerprint(profile) -> str:
    return hashlib.sha256(json.dumps(profile.raw.get('targets') or [], ensure_ascii=False,
                                    sort_keys=True).encode()).hexdigest()


def launch_revision(profile, messages, dry_run):
    # Вместе с адресатами фиксируем текст и режим, видимые при создании кнопки.
    data = [profile.key, targets_fingerprint(profile), messages['revision'], bool(dry_run)]
    source = profile.raw.get('source')
    if isinstance(source, dict) and source.get('edit_id'):
        data.append(source['edit_id'])  # Не оживлять старые кнопки после восстановления из архива.
    return hashlib.sha256(json.dumps(data).encode()).hexdigest()[:24]


def cancellation_token(jobs):
    return hashlib.sha256(json.dumps(sorted(j['id'] for j in jobs)).encode()).hexdigest()[:20]


def valid_worker_identity(pid, started_at) -> bool:
    # Windows can reuse a PID. Both fields must identify the displayed launch.
    return type(pid) is int and pid > 0 and type(started_at) in (int, float) and 0 < started_at < float('inf')


def resume_token(waiting, state):
    jobs = cancellation_token(waiting) if waiting else ''
    recovered = state.get('settings_recovered_at')
    if not recovered:
        return jobs
    # A previous resume button must not acknowledge newly reconstructed settings.
    snapshot = [jobs, recovered, state.get('active_profile'), state.get('dry_run')]
    return hashlib.sha256(json.dumps(snapshot).encode()).hexdigest()[:20]


class WorkerQueue:
    def __init__(self, adapter):
        self.adapter = adapter
        self.path = adapter.control_dir / 'worker_queue.json'
        # launch_lock защищает выбор следующей заявки и запуск процесса.
        # dispatch_lock удерживает один диспетчер, в том числе пока он ждёт завершения процесса.
        self.launch_lock = adapter.control_dir / 'worker_launch'
        self.dispatch_lock = adapter.control_dir / 'worker_queue_dispatch'
        self.starting = adapter.control_dir / 'worker_queue_starting.json'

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
        job_profiles = {}
        for index, item in enumerate(pending + ([data['current']] if data['current'] is not None else [])):
            if (not isinstance(item, dict) or not isinstance(item.get('id'), str) or not item['id'].strip()
                    or not isinstance(item.get('profile'), str) or not item['profile'].strip()
                    or not isinstance(item.get('fingerprint'), str)
                    or type(item.get('ignore_cooldown')) is not bool or type(item.get('boot_force')) is not bool
                    or type(item.get('dry_run')) is not bool
                    or item.get('requester') is not None and (type(item['requester']) is not int or item['requester'] <= 0)
                    or item['id'] in job_profiles and job_profiles[item['id']] != item['profile'].casefold()
                    or index < len(pending) and item['profile'] in profiles):
                raise ValueError('Очередь повреждена. Автоматический запуск остановлен, данные сохранены.')
            job_profiles[item['id']] = item['profile'].casefold()
            if index < len(pending):
                profiles.add(item['profile'])
        return data

    def _read_for_dispatch(self):
        """Under worker_launch, reconcile older snapshots before admitting or dispatching a request."""
        data = self.read()
        current = data['current']

        def identity(job):
            return job['id'], job['profile'].casefold()

        closed = {identity(entry): entry['status'] for entry in data['history']
                  if isinstance(entry, dict) and isinstance(entry.get('id'), str)
                  and isinstance(entry.get('profile'), str)
                  and entry.get('status') in ('finished', 'failed', 'interrupted', 'cancelled')}
        previous = closed.get(identity(current)) if current else None
        changed = previous is not None
        if current:
            closed[identity(current)] = 'current'
        for key in ('waiting', 'awaiting_login'):
            pending = data[key]
            remaining = [job for job in pending if identity(job) not in closed]
            if len(remaining) != len(pending):
                data[key] = remaining
                changed = True
        if previous:
            if previous == 'interrupted':
                self._cancel_interrupted_duplicates(data, current['profile'], time.time())
            data['current'] = current = None
        # A claim is durable before process creation. If an old snapshot left
        # it in waiting, recover its receipt instead of issuing a new run ID.
        if not current:
            for job in data['waiting']:
                if job.get('run_id') or job.get('claimed_at') or job.get('pid') or job.get('started_at'):
                    data['waiting'].remove(job)
                    data['current'] = job
                    changed = True
                    break
        if changed:
            self.save(data)
        return data

    def _event(self, message, level='INFO'):
        # The GUI and Telegram process do not share the dispatcher's stderr.
        append_event(self.adapter.common_logs_dir / 'worker_queue.log', message, level)

    def save(self, data):
        data['history'] = data['history'][-50:]
        atomic_write_text(self.path, json.dumps(data, ensure_ascii=False, indent=2))

    def _read_for_display(self):
        try:
            return self.read()
        except (ValueError, OSError):
            return None

    def snapshot(self, **kwargs):
        return self._snapshot(self._read_for_display(), **kwargs)

    def desktop_snapshot(self, key, **kwargs):
        """One queue revision for the cards, current run and recent attempts."""
        data = self._read_for_display()
        return self._snapshot(data, **kwargs), self._interruptions(data, [key])[key]

    def _snapshot(self, data, *, profiles=None, state=None, worker=None, logins=None):
        if data is None:
            return {'waiting': [], 'awaiting_login': [], 'current': None, 'paused': True,
                    'error': 'Очередь не удалось прочитать. Данные сохранены; нужен администратор.'}
        pending = data['waiting'] + data['awaiting_login']
        payload = None
        if state is None:
            payload, state = self.adapter.ensure_runtime_files()
        if worker is None:
            worker = self.adapter.worker_status_from_state(state)
        labels = {}
        if pending or worker.running:
            if profiles is None:
                profiles = (self.adapter.profiles_from_data(payload, str(state['active_profile']))
                            if payload is not None else self.adapter.get_profiles())
            labels = {p.key: p.label for p in profiles}
        current = None
        if worker.running:
            profile = self.adapter._running_worker_profile(worker) or state.get('last_run_profile')
            if profile:
                current = {'profile': profile, 'label': labels.get(profile, profile),
                           'pid': worker.pid, 'started_at': worker.started_at}
        try:
            access = self._read_access() if any(job.get('requester') is not None for job in pending) else None
            waiting = [self._pending_row(job, labels, access, position=i)
                       for i, job in enumerate(data['waiting'], 1)]
            held = [self._pending_row(job, labels, access, logins=logins) for job in data['awaiting_login']]
        except (OSError, ValueError):
            return {'waiting': [], 'awaiting_login': [], 'current': current, 'paused': True,
                    'error': 'Не удалось проверить права заявок. Проверьте настройки Telegram и обновите очередь.'}
        return {'cancel_token': cancellation_token(pending),
                'resume_token': resume_token(data['waiting'], state),
                'waiting': waiting, 'awaiting_login': held,
                'current': current, 'paused': bool(state.get('paused') or state.get('stop_requested'))}

    def _pending_row(self, job, labels, access, *, position=None, logins=None):
        key = job['profile']
        row = {'cancel_token': cancellation_token([job]), 'profile': key, 'label': labels.get(key, key),
               'id': job['id'], 'created_at': job.get('created_at')}
        if position is not None:
            row['position'] = position
        try:
            self.check_grant(job, access=access)
        except QueueAccessChanged:
            row.update(access_changed=True, can_resume=False)
        else:
            if position is None:
                row['can_resume'] = self.adapter.profile_login_confirmed(key) if logins is None else bool(logins.get(key))
        return row

    def _read_access(self) -> ProfileAccess:
        return ProfileAccess(read_json(self.adapter.telegram_config_path, {}))

    def authorize(self, profile, actor) -> str | None:
        # Local requests and scheduled launches have no Telegram requester.
        return None if actor is None else self._read_access().queue_grant(profile, actor)

    def check_grant(self, job, *, access=None, held=False):
        grant = None
        if (actor := job.get('requester')) is not None:
            # Keep filesystem permission errors distinct from a revoked grant.
            access = access or self._read_access()
            try:
                grant = access.queue_grant(job['profile'], actor)
            except PermissionError as exc:
                raise QueueAccessChanged(held=held) from exc
        if grant != job.get('queue_grant'):
            raise QueueAccessChanged(held=held)

    def enqueue_locked(self, profile, *, ignore_cooldown=False, requester=None):
        data = self._read_for_dispatch()
        current = data.get('current')
        if current and current['profile'].casefold() == profile.key.casefold() and not self._terminal_status(current):
            # A startup trigger or a second click can arrive before recovery
            # settles the old claim. Never turn it into an automatic retry.
            try:
                ready = self.kick()
            except (OSError, ValueError):
                ready = False
            raise UnresolvedQueueRun(ready)
        held = next((item for item in data['awaiting_login'] if item['profile'] == profile.key), None)
        if held is not None:
            # Validate the original request, including its original owner. A new
            # click must not rescue a revoked request by replacing its requester.
            profiles, _, state = self.adapter._profile_snapshot()
            self._validate(held, profiles, state, held=True)
            data['awaiting_login'].remove(held)
            # The old boot exception is no longer current after waiting for login.
            held.update(boot_force=False, ignore_cooldown=ignore_cooldown, requires_confirmed_login=True)
            held.pop('run_id', None)
            held.pop('claimed_at', None)
            held.pop('boot_requested_at', None)
            held.pop('blocked_at', None)
            data['waiting'].append(held)
            self.save(data)
            self._event(f'Заявка профиля {profile.key} возвращена после входа. Место {len(data["waiting"])}.')
            return len(data['waiting'])
        boot_force = os.getenv('WORKER_FORCE_SEND_ON_BOOT', '').lower() in {'1', 'true', 'yes', 'on'}
        position = next((i + 1 for i, item in enumerate(data['waiting']) if item['profile'] == profile.key), None)
        if position is not None:
            previous = data['waiting'][position - 1]
            self.check_grant(previous)
            if previous.get('requester') != requester:
                return position
            changed = False
            if ignore_cooldown and not previous['ignore_cooldown']:
                previous['ignore_cooldown'] = True
                changed = True
            if boot_force and not self._same_boot(previous):
                previous['boot_force'] = True
                previous['boot_requested_at'] = time.time()
                changed = True
            if changed:
                self.save(data)
            return position
        if len(data['waiting']) + len(data['awaiting_login']) >= 100:
            raise ValueError('Очередь заполнена. Дождитесь завершения отправок.')
        grant = self.authorize(profile.key, requester)
        data['waiting'].append({'id': secrets.token_hex(12), 'profile': profile.key, 'requester': requester,
            **({'queue_grant': grant} if grant is not None else {}),
            'ignore_cooldown': ignore_cooldown,
            'dry_run': bool(self.adapter.get_control_state().get('dry_run')),
            'boot_force': boot_force,
            'message_revision': self.adapter.get_profile_messages(profile.key)['revision'],
            'created_at': time.time(), 'fingerprint': targets_fingerprint(profile)})
        self.save(data)
        self._event(f'Профиль {profile.key} добавлен в очередь. Место {len(data["waiting"])}.')
        return len(data['waiting'])

    def cancel(self, profile=None, *, expected_token=None):
        with file_lock(self.launch_lock):
            data = self.read()
            removed = [job for job in data['waiting'] + data['awaiting_login']
                       if profile is None or job['profile'] == profile]
            if expected_token is not None and (not removed or cancellation_token(removed) != expected_token):
                raise ValueError('Очередь уже изменилась. Откройте её заново.')
            for name in ('waiting', 'awaiting_login'):
                data[name] = [item for item in data[name] if profile is not None and item['profile'] != profile]
            for item in removed:
                data['history'].append({**item, 'status': 'cancelled', 'finished_at': time.time()})
            if removed:
                self.save(data)
                scope = f' для профиля {profile}' if profile else ''
                self._event(f'Отменено заявок{scope}: {len(removed)}.')
            return len(removed)

    def _starting_for(self, job):
        # The launcher can disappear while Python imports the dispatcher.
        # Never rely on a bare PID or an old marker after a restart.
        try:
            claim = read_json(self.starting)
            if not isinstance(claim, dict) or claim.get('job') != job['id']:
                return False
            pid = claim.get('pid')
            if type(pid) is not int or pid <= 0:
                return False
            process = psutil.Process(pid)
            return process.create_time() == claim.get('created') and process.is_running()
        except (OSError, ValueError, OverflowError, psutil.Error):
            return False

    def kick(self):
        # stop_all holds worker_launch while waiting for the worker to exit.
        # Its final kick must be independent of that lock.
        with file_lock(self.starting):
            return self._kick_locked()

    def _kick_locked(self):
        data = self.read()
        if not data['waiting'] and not data.get('current'):
            return True
        first = data.get('current') or data['waiting'][0]
        if self._starting_for(first):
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
        # A long-lived inherited file handle can overwrite later appends on
        # Windows. The dispatcher writes through the same locked journal as us.
        child = subprocess.Popen(
            [self.adapter._resolve_python_executable(prefer_windowless=True), '-u', str(script),
             '--base-dir', str(self.adapter.base_dir)], cwd=str(self.adapter.base_dir),
            env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            **self.adapter._windows_subprocess_kwargs(hide_window=True))
        # Bridge only the startup gap. The real dispatch lock remains the
        # authority, even when the optional marker cannot be written.
        with suppress(OSError, psutil.Error):
            claim = {'job': first['id'], 'pid': child.pid, 'created': psutil.Process(child.pid).create_time()}
            atomic_write_text(self.starting, json.dumps(claim))
        return True

    def _validate(self, job, profiles, state, *, held=False):
        profile = next((p for p in profiles if p.key == job['profile']), None)
        if profile is None or not profile.enabled:
            raise ValueError('Профиль удалён или отключён. Запуск из очереди отменён.')
        if not profile.raw.get('targets'):
            raise ValueError('В профиле нет получателя. Укажите его и запустите отправку ещё раз.')
        if bool(state.get('dry_run')) != job['dry_run']:
            raise ValueError('Режим проверки или отправки изменился. Нажмите запуск ещё раз для выбранного режима.')
        self.check_grant(job, held=held)
        if targets_fingerprint(profile) != job['fingerprint']:
            raise ValueError('Получатели изменились. Нажмите запуск ещё раз, чтобы подтвердить новый список.')
        if job.get('message_revision') != self.adapter.get_profile_messages(profile.key)['revision']:
            raise ValueError('Текст изменился или заявка создана в старой версии. Проверьте текст и запустите заново.')
        if held or job.get('requires_confirmed_login'):
            # The stronger check also covers login markers and session validation.
            if not self.adapter.profile_login_confirmed(profile.key):
                raise LoginRequired('Сначала войдите в TikTok для этого профиля, затем нажмите «Запустить».')
        elif self.needs_login(profile.key):
            raise LoginRequired('Нужно войти в TikTok. Заявка сохранена; после входа нажмите «Запустить».')

    @staticmethod
    def _same_boot(job):
        if not job['boot_force']:
            return False
        requested = job.get('boot_requested_at', job.get('created_at'))
        try:
            return type(requested) in (int, float) and psutil.boot_time() <= requested <= time.time()
        except (OSError, psutil.Error):
            return False  # Unknown boot time must never bypass the interval.

    def needs_login(self, profile):
        from yara_app.native_login import LOGIN_PENDING

        root = self.adapter._bot_profile_root(profile)
        return ((root / 'state' / 'session_import_required.json').exists()
                or (root / 'browser' / LOGIN_PENDING).exists()
                or self.adapter._session_validation_summary(root).get('valid') is False)

    def _report_failed(self, job, message):
        reason = 'queue_interrupted' if job.get('status') == 'interrupted' else 'queue_blocked'
        summary = {'profile_name': job['profile'], 'failed_count': 1,
                   'results': [{'target': '__run__', 'reason': reason, 'error': message}]}
        if marker := self._interruption_event(job, job['profile']):
            summary['completed_at'] = marker['completed_at']
            # Recover confirmed counts only. Never copy history payloads, names
            # or attachment paths into a dispatcher notification.
            with suppress(OSError, ValueError):
                events = self.adapter.get_run_history(job['profile'], limit=300)
                matching = [event for event in events if event.get('run_id') == marker['run_id']]
                row, = attempt_rows(matching, [marker])
                summary.update(confirmed_count=row['outcome']['confirmed_count'], total_targets=row['total'])
        notify_worker_result(self.adapter, summary, status='failed', reason=reason, dry_run=job['dry_run'])

    def interrupted_runs(self, profile):
        return self.interruptions_by_profile([profile])[profile]

    def interrupted_across_boot(self, profile, boot_time):
        """A claim from the previous boot was settled without a receipt on this boot."""
        def spans_boot(start, end):
            # The scheduler gets uptime truncated to whole seconds.
            return (type(start) in (int, float) and type(end) in (int, float)
                    and 0 < start <= end and start <= boot_time and end >= boot_time - 1)

        for job in reversed(self.read()['history']):
            if (isinstance(job, dict) and job.get('status') == 'interrupted'
                    and isinstance(job.get('profile'), str) and job['profile'].casefold() == profile.casefold()):
                # Older dispatchers persisted no run ID or claim timestamp.
                started = job.get('started_at') or job.get('claimed_at') or job.get('created_at')
                if spans_boot(started, job.get('finished_at')):
                    return True
        # A long queue can evict its oldest entry before a delayed sign-in task.
        return any(event.get('reason') == 'queue_interrupted'
                   and spans_boot(event.get('started_at'), event.get('completed_at'))
                   for event in self.adapter.get_run_history(profile, limit=1))

    def interruptions_by_profile(self, profiles):
        return self._interruptions(self._read_for_display(), profiles) if profiles else {}

    def _interruptions(self, data, profiles):
        rows = {key: [] for key in profiles}
        if not data:
            return rows
        for item in reversed(data['history']):
            key = item.get('profile') if isinstance(item, dict) else None
            if isinstance(key, str) and key in rows and (event := self._interruption_event(item, key)):
                rows[key].append(event)
        return rows

    @staticmethod
    def _interruption_event(item, profile):
        if (not isinstance(item, dict) or item.get('profile') != profile
                or item.get('status') != 'interrupted' or type(item.get('dry_run')) is not bool
                or not isinstance(item.get('run_id'), str) or not re.fullmatch('[a-f0-9]{32}', item['run_id'])):
            return None
        start = item.get('started_at') or item.get('claimed_at')
        end = item.get('finished_at')
        if type(start) not in (int, float) or type(end) not in (int, float) or not 0 < start <= end < 10**12:
            return None
        return {'event': 'run_failed', 'status': 'failed', 'reason': 'queue_interrupted',
                'profile_name': profile, 'run_id': item['run_id'], 'dry_run': item['dry_run'],
                'timestamp': end, 'started_at': start, 'completed_at': end}

    def _record_interruption(self, event):
        # The queue only keeps 50 jobs. Preserve the result with its own profile.
        try:
            root = self.adapter._bot_profile_root(event['profile_name']) / 'artifacts'
            append_run_event(root / 'run_history.jsonl', event)
        except (OSError, ValueError):
            logger.warning('Итог прерванного запуска доступен в очереди. История профиля недоступна.')
            return
        try:
            path = root / 'run_state.json'
            state = read_json(path)
            # Never replace another run or a result that became readable after recovery.
            if (isinstance(state, dict) and state.get('run_id') == event['run_id']
                    and state.get('profile_name') == event['profile_name']
                    and state.get('status') in ('running', 'starting') and not state.get('completed_at')):
                atomic_write_text(path, json.dumps(event, ensure_ascii=False))
        except (OSError, ValueError):
            logger.warning('Итог прерванного запуска сохранён в истории. Состояние профиля недоступно.')

    def _terminal_status(self, job):
        run_id = job.get('run_id')
        if not isinstance(run_id, str) or not run_id:
            return None
        profile = job['profile']

        def matches(record):
            return (isinstance(record, dict) and record.get('run_id') == run_id
                    and record.get('profile_name') == profile
                    and record.get('status') in ('success', 'partial', 'skipped', 'failed', 'stopped', 'paused', 'idle'))

        # The worker writes the final summary before the state and journal.
        # Either file can be the sole surviving record of the same attempt.
        for name in ('run_state.json', 'run_summary.json'):
            try:
                path = self.adapter._bot_profile_root(profile) / 'artifacts' / name
                run_file_stat(path)
                state = read_json(path)
                if matches(state):
                    completed = state.get('completed_at')
                    if type(completed) in (int, float) and 0 < completed < 10**12:
                        return state['status']
            except (OSError, ValueError):
                continue
        # The next attempt may already own run_state.json after a dispatcher restart.
        try:
            for event in self.adapter.get_run_history(profile, limit=300):
                if matches(event) and event.get('event') in ('run_finished', 'run_stopped'):
                    return event['status']
        except (OSError, ValueError, TypeError):
            pass
        return None

    @staticmethod
    def _cancel_interrupted_duplicates(data, profile, finished_at):
        # Older versions could queue a second request for the same Windows
        # profile while an unresolved claim was still on disk.
        removed = False
        for key in ('waiting', 'awaiting_login'):
            for pending in data[key][:]:
                if pending['profile'].casefold() == profile.casefold():
                    data[key].remove(pending)
                    data['history'].append({**pending, 'status': 'cancelled', 'finished_at': finished_at,
                                            'error': 'Неизвестен итог предыдущего запуска.'})
                    removed = True
        return removed

    def _settle_locked(self, data, job, *, failure=None, exit_code=None, access_changed=False):
        """Close the claimed job once. Only the worker can confirm an attempt's outcome."""
        if not data.get('current') or data['current'].get('id') != job['id']:
            return None
        entry = {**job, 'finished_at': time.time(), 'error': failure}
        profile = job['profile']
        if exit_code is not None:
            entry['exit_code'] = exit_code
        if result := self._terminal_status(job):
            entry.update(status='finished', run_status=result, error=None)
            message, level = f'Завершён запуск профиля {profile}. Итог сохранён.', 'INFO'
        elif failure:
            entry['status'] = 'failed'
            if access_changed:
                message, level = f'Запуск профиля {profile} отменён. Изменились права в Telegram.', 'WARNING'
            else:
                message, level = f'Не удалось запустить профиль {profile}. Проверьте настройки и вход.', 'ERROR'
        else:
            code = f' (код {exit_code})' if exit_code else ''
            advice = 'Отправка была отключена.' if job['dry_run'] else 'Проверьте чат перед повтором.'
            error = f'Процесс завершился без сохранённого итога{code}. {advice} Автоматического повтора нет.'
            if self._cancel_interrupted_duplicates(data, profile, entry['finished_at']):
                error += ' Повторная заявка отменена.'
            entry.update(status='interrupted', error=error)
            message, level = f'Профиль {profile}. {error}', 'WARNING'
        data['current'] = None
        data['history'].append(entry)
        self.save(data)
        if event := self._interruption_event(entry, profile):
            self._record_interruption(event)
        self._event(message, level)
        return entry if entry['error'] else None

    def _finish(self, job, **kwargs):
        with file_lock(self.launch_lock):
            report = self._settle_locked(self.read(), job, **kwargs)
        if report:
            self._report_failed(report, report['error'])

    @staticmethod
    def wait_for_process(pid):
        with suppress(psutil.NoSuchProcess):
            # On Windows this blocks on a process handle, without periodic
            # queue checks. PID reuse cannot redirect an already opened handle.
            return psutil.Process(pid).wait(timeout=LONG_RUN_SECONDS)

    def run(self):
        with ExitStack() as lease:
            try:
                lease.enter_context(file_lock(self.dispatch_lock, timeout=0))
            except TimeoutError:
                return
            # Wait for the launcher to finish writing the startup marker.
            # From here the dispatch lease alone prevents another launch.
            with file_lock(self.starting), suppress(OSError):
                self.starting.unlink(missing_ok=True)
            self._run_owned(lease)

    def _run_owned(self, lease):
        warned_pid = None
        while True:
            failure = None
            blocked = None
            interrupted = None
            job = None
            with file_lock(self.launch_lock):
                # The desktop may have crashed while this dispatcher was waiting.
                # Recover before claiming or removing any queued request.
                self.adapter.recover_interrupted_restore()
                data = self._read_for_dispatch()
                current = data.get('current')
                if not current and not data['waiting']:
                    # Hand off under worker_launch even when only login holds remain.
                    lease.close()
                    return
                status = self.adapter.get_worker_status()
                # Windows may hand off to a child with a different PID. Only a
                # known different profile proves a live worker is unrelated.
                active = self.adapter._running_worker_profile(status) if current and status.running else None
                settled = current is not None and (
                    not status.running or (active and active.casefold() != current['profile'].casefold()))
                if settled:
                    interrupted = self._settle_locked(data, current)
                elif status.running:
                    pid = status.pid
                else:
                    profiles, _, state = self.adapter._profile_snapshot()
                    if state.get('paused') or state.get('stop_requested'):
                        pid = None
                        # Release before the launch lock: an enqueue arriving at
                        # shutdown must see that it needs a new dispatcher.
                        lease.close()
                    else:
                        job = data['waiting'].pop(0)
                        try:
                            self._validate(job, profiles, state)
                        except LoginRequired as exc:
                            # Only pre-launch validation can put a job on hold.
                            # Once launch begins, an exception has an uncertain
                            # result and must never become a retryable login job.
                            blocked = str(exc) or 'Нужно войти в TikTok для этого профиля.'
                            data['awaiting_login'].append({**job, 'blocked_at': time.time()})
                            self.save(data)
                            self._event(f'Заявка сохранена. Нужен вход в профиль {job["profile"]}.', 'WARNING')
                            pid = None
                        except Exception as exc:
                            blocked = redact_secrets(str(exc) or 'Не удалось проверить заявку из очереди.')[:500]
                            data['current'] = job
                            self._settle_locked(data, job, failure=blocked,
                                                access_changed=isinstance(exc, QueueAccessChanged))
                            pid = None
                        else:
                            # The launch lock already protects validation. Persist
                            # one transition, without a false claim on login hold.
                            job.update(run_id=secrets.token_hex(16), claimed_at=time.time(),
                                       boot_force=self._same_boot(job))
                            data['current'] = job
                            self.save(data)  # Durable claim before a potentially ambiguous launch.
                            try:
                                started = self.adapter._start_worker_profile(job['profile'],
                                    ignore_cooldown=job['ignore_cooldown'], boot_force=job['boot_force'],
                                    queue_run_id=job['run_id'])
                                if not started.running or not started.pid:
                                    raise RuntimeError('Не удалось запустить отправку из очереди.')
                            except Exception as exc:
                                # Popen may have succeeded before writing control
                                # state failed. Let the actual worker finish and
                                # prefer its receipt to a second failure report.
                                status = self.adapter.get_worker_status()
                                pid = status.pid if status.running else None
                                if pid:
                                    self._event(f'Запуск профиля {job["profile"]} не подтверждён. '
                                                'Ожидаем завершения процесса.', 'WARNING')
                                else:
                                    failure = str(exc) or 'Не удалось запустить отправку из очереди.'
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
                self._report_failed(interrupted, interrupted['error'])
            if settled:
                continue
            if blocked is not None:
                self._report_failed(job, blocked)
                continue
            if failure is not None:
                self._finish(job, failure=redact_secrets(failure)[:500])
                continue
            if pid is None:
                return
            # Ждём вне launch_lock, чтобы кнопки остановки и добавления в очередь оставались доступны.
            try:
                exit_code = self.wait_for_process(pid)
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
                self._finish(job, exit_code=exit_code)
