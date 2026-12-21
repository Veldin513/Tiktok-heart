from __future__ import annotations

import argparse
import json
import os
import sys
import time
from contextlib import redirect_stdout
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

if __name__ == "__main__" and any(
    (PROJECT_ROOT / "release" / "source_updates" / name).exists() for name in ("installing.json", "rolling_back.json")
):
    from yara_app.source_updates import recover_entrypoint
    recover_entrypoint(PROJECT_ROOT, __file__)

from yara_app.fileio import atomic_write_text, file_lock, read_json  # noqa: E402
from yara_app.journal_writer import append_event  # noqa: E402
from yara_app.notifications import notify_worker_result  # noqa: E402
from yara_app.profile_keys import ProfileProtection, ProtectionError  # noqa: E402
from yara_app.profile_settings import RECOVERY_NOTICE  # noqa: E402
from yara_app.project_adapter import COMMON_LOGS_DIR_NAME, ProjectAdapter  # noqa: E402
from yara_app.restore_transaction import RestorePending  # noqa: E402
from yara_app.worker_queue import QueueAccessChanged, UnresolvedQueueRun  # noqa: E402

DEFAULT_COOLDOWN_GRACE_SECONDS = 180
DEFAULT_BOOT_FORCE_WINDOW_SECONDS = 900
SESSION_STARTUP_DELAYS = (4, 12, 30)
BOOT_FORCE_MARKER_NAME = "boot_force_startup.json"


def configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors="replace")


def print_lifecycle(event: str, **data) -> None:
    payload = " ".join(f"{key}={value}" for key, value in data.items() if value is not None)
    print(f"[starter] {event} {payload}".rstrip(), file=sys.stderr)


# Only these descriptions belong in the user journal. CLI details may
# include file paths, target names and internal process identifiers.
SCHEDULE_EVENTS = {
    'skip_schedule_changed': ('INFO', 'Пропуск. Настройки запуска изменились.'),
    'skip_control_flag': ('INFO', 'Пропуск. {reason}'),
    'wait_session_key': ('INFO', 'Windows ещё не открыла сеанс. Повторим проверку через {delay_s} с.'),
    'skip_session_key': ('ERROR', 'Сеанс на этом ПК недоступен. Данные сохранены. Проверьте доступ в «Диагностике».'),
    'skip_profile_disabled': ('WARNING', 'Пропуск. Проверьте, что профиль существует и включён.'),
    'skip_queue_access_changed': ('WARNING', 'Пропуск. Права Telegram изменились. Старая заявка недействительна.'),
    'skip_held_access_changed': ('WARNING', 'Пропуск. Права Telegram изменились. '
                                  'Отмените старую заявку в разделе «Профили и очередь» и запустите заново.'),
    'skip_unresolved_queue_run': ('WARNING', 'Пропуск до проверки предыдущего запуска. Итог появится в журнале очереди.'),
    'skip_recovered_queue_run': ('WARNING', 'Пропуск. Предыдущий запуск из очереди прерван. Проверьте его итог перед повтором.'),
    'skip_worker_running': ('INFO', 'Пропуск. Задание уже выполняется.'),
    'skip_newer_run': ('INFO', 'Пропуск. За время ожидания этот профиль уже запускался.'),
    'skip_session_import_required': ('WARNING', 'Пропуск. Войдите в TikTok в разделе «Браузер».'),
    'skip_session_import_running': ('INFO', 'Пропуск. Идёт перенос сеанса TikTok.'),
    'skip_manual_login_pending': ('WARNING', 'Пропуск. Завершите ручной вход в TikTok.'),
    'skip_duplicate_targets': ('WARNING', 'Пропуск. Удалите повторяющихся адресатов.'),
    'skip_no_targets': ('WARNING', 'Пропуск. Добавьте адресатов.'),
    'skip_delivery_unconfirmed': ('WARNING', 'Пропуск. Проверьте предыдущую отправку в чате TikTok.'),
    'skip_auth_backoff': ('WARNING', 'Пропуск после ошибки входа. До новой попытки входа ещё {seconds_left} с.'),
    'skip_all_cooldown': ('INFO', 'Пропуск. До конца паузы между отправками ещё {remaining}.'),
    'wait_near_cooldown': ('INFO', 'До повторной проверки готовности ещё {delay_s} с.'),
    'schedule_update_failed': ('ERROR', 'Не удалось изменить время запуска. Сохраните расписание заново.'),
    'queue_resume_failed': ('ERROR', 'Не удалось возобновить очередь. Проверьте раздел «Профили и очередь».'),
    'worker_queued': ('INFO', 'Заявка в очереди на месте {position}.'),
    'worker_started': ('INFO', 'Задание запущено. Итог появится в журнале профиля.'),
    'startup_failed': ('ERROR', 'Не удалось запустить задание. Проверьте профиль в разделе «Диагностика».'),
}


def schedule_recorder(adapter, state, boot_request):
    path = adapter.common_logs_dir / 'worker_scheduler.log'
    source = 'При входе в Windows' if boot_request else 'По расписанию'
    mode = 'Проверка без отправки' if state.get('dry_run') else 'Отправка'
    prefix = f"{source} · {state.get('active_profile') or 'Без профиля'} · {mode}"

    def record(event, **data):
        print_lifecycle(event, **data)
        if event not in SCHEDULE_EVENTS:
            return
        level, template = SCHEDULE_EVENTS[event]
        if event == 'skip_control_flag':
            data['reason'] = 'Включена общая пауза.' if data['paused'] else 'Запрошена остановка.'
            if data['paused'] and data.get('recovered'):
                data['reason'] = 'Включена пауза. ' + RECOVERY_NOTICE
        if event == 'skip_all_cooldown':
            minutes, seconds = divmod(data['next_ready_in_s'], 60)
            hours, minutes = divmod(minutes, 60)
            data['remaining'] = f'{hours} ч {minutes} мин {seconds} с' if hours else f'{minutes} мин {seconds} с'
        append_event(path, f'{prefix} · {template.format(**data)}', level)

    return record


def cooldown_grace_seconds() -> int:
    raw = os.getenv("WORKER_COOLDOWN_GRACE_SECONDS", str(DEFAULT_COOLDOWN_GRACE_SECONDS))
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_COOLDOWN_GRACE_SECONDS


def boot_force_window_seconds() -> int:
    raw = os.getenv("WORKER_BOOT_FORCE_WINDOW_SECONDS", str(DEFAULT_BOOT_FORCE_WINDOW_SECONDS))
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_BOOT_FORCE_WINDOW_SECONDS


def system_uptime_seconds() -> int | None:
    if os.name == "nt":
        try:
            import ctypes

            ticks = ctypes.windll.kernel32.GetTickCount64
            ticks.restype = ctypes.c_uint64
            return ticks() // 1000
        except Exception:
            return None
    try:
        import psutil  # type: ignore

        return int(time.time() - float(psutil.boot_time()))
    except Exception:
        return None


def boot_session_id(uptime_seconds: int) -> str:
    boot_started_at = max(0, int(time.time() - max(0, uptime_seconds)))
    return str(boot_started_at // 60)


def boot_force_marker_path(adapter: ProjectAdapter, profile_key: str | None = None) -> Path:
    return adapter._get_profile_state_dir(profile_key) / BOOT_FORCE_MARKER_NAME


def claim_boot_force(path: Path, session_id: str, uptime_seconds: int) -> bool:
    payload = {
        "boot_session_id": session_id,
        "used_at": time.time(),
        "uptime_s": uptime_seconds,
        "pid": os.getpid(),
    }
    with file_lock(path):
        missing = object()
        marker = read_json(path, missing)
        if marker is not missing:
            if not isinstance(marker, dict) or not str(marker.get('boot_session_id', '')).isdecimal():
                raise ValueError('Некорректная отметка запуска Windows')
            if str(marker['boot_session_id']) == session_id:
                return False
            # Округление времени работы до секунд иногда сдвигает минуту загрузки.
            if 'used_at' in marker and 'uptime_s' in marker:
                previous_boot = float(marker['used_at']) - int(marker['uptime_s'])
                if abs(previous_boot - (payload['used_at'] - uptime_seconds)) < 2:
                    return False
        atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2))
        return True


def configure_boot_force_environment(adapter: ProjectAdapter | None = None, *, force: bool = False,
                                     profile_key: str | None = None, latest_send: float | None = None) -> bool:
    os.environ.pop('WORKER_FORCE_SEND_ON_BOOT', None)
    window = boot_force_window_seconds()
    if window <= 0 and not force:
        return False
    uptime = system_uptime_seconds()
    if uptime is None:
        print_lifecycle("boot_force_skipped", reason="unknown_uptime")
        return False
    if not force and uptime > window:
        return False
    boot_lower_bound = time.time() - uptime - 1
    session_id = boot_session_id(uptime)
    if adapter is not None:
        try:
            claimed = claim_boot_force(boot_force_marker_path(adapter, profile_key), session_id, uptime)
        except (OSError, ValueError, TypeError, OverflowError) as exc:
            print_lifecycle("boot_force_skipped", reason="marker_unavailable", error=type(exc).__name__)
            return False
        if not claimed:
            print_lifecycle("boot_force_skipped", reason="already_used", uptime_s=uptime, window_s=window)
            return False
    # A missed repeat can finish before the delayed sign-in trigger. The
    # override is profile-wide, so use normal per-recipient cooldowns if any
    # delivery happened this boot. Uptime is truncated to whole seconds.
    if latest_send is not None and latest_send >= boot_lower_bound:
        print_lifecycle("boot_force_skipped", reason="sent_since_boot", uptime_s=uptime)
        return False
    os.environ["WORKER_FORCE_SEND_ON_BOOT"] = "1"
    print_lifecycle(
        "boot_force_enabled",
        uptime_s=uptime,
        window_s=window,
        session=session_id,
        reason="explicit_startup_task" if force else "recent_boot",
    )
    return True


def claim_profile_boot_force(adapter, key, state) -> bool:
    profile = next((p for p in adapter.get_profiles() if p.key == key and p.enabled), None)
    if not profile or profile.raw.get('duplicate_targets'):
        return False
    eligible = False
    latest_send = None
    for target in profile.raw.get('targets') or []:
        name = target.get('name') or target.get('url') or ''
        recipient = adapter.get_target_state(name, key, cooldown_hours=state.get('cooldown_hours'))
        if not recipient.get('delivery_unconfirmed'):
            eligible = True
        stamp = recipient.get('last_send_at')
        if stamp is not None and recipient.get('cooldown_left_s'):
            latest_send = max(latest_send or 0, stamp)
    return eligible and configure_boot_force_environment(adapter, force=True, profile_key=key, latest_send=latest_send)


def wait_for_near_cooldown(adapter: ProjectAdapter, queue: dict, *, sleep=time.sleep, record=print_lifecycle) -> tuple[dict, bool]:
    if int(queue.get("target_count") or 0) <= 0 or int(queue.get("ready_count") or 0) > 0:
        return queue, False
    wait_seconds = int(queue.get("next_send_in_s") or 0)
    grace_seconds = cooldown_grace_seconds()
    if wait_seconds > grace_seconds:
        return queue, False
    delay = max(2, wait_seconds + 2)
    record(
        "wait_near_cooldown",
        target_count=queue.get("target_count"),
        next_target=queue.get("next_target"),
        next_ready_in_s=wait_seconds,
        delay_s=delay,
        grace_s=grace_seconds,
    )
    # Ждём один раз и проверяем тот же профиль, даже если изменился выбор в окне.
    sleep(delay)
    key = queue.get('profile_key')
    refreshed = adapter.queue_snapshot(key) if key else adapter.queue_snapshot()
    print_lifecycle(
        "cooldown_recheck",
        ready_count=refreshed.get("ready_count"),
        cooldown_count=refreshed.get("cooldown_count"),
        next_ready_in_s=refreshed.get("next_send_in_s"),
    )
    return refreshed, True


def run_self_test(adapter: ProjectAdapter, *, browser: bool = True) -> dict:
    adapter.ensure_runtime_files()
    validation = adapter.validate_project()
    dependencies = adapter.dependency_report()
    preflight = adapter.runtime_preflight(dependencies)
    status = adapter.get_worker_status()
    queue = adapter.queue_snapshot()
    messages = adapter.get_message_pool_stats()
    browser_probe = {"enabled": False, "ok": True}
    if browser:
        os.environ["TG_DISABLE_NOTIFICATIONS"] = "1"
        os.environ.setdefault("WORK_BROWSER_HEADLESS", "1")
        with redirect_stdout(sys.stderr):
            from yara_app import tiktok_checker

            browser_probe = {"enabled": True, **tiktok_checker.run_browser_self_test()}
    return {
        "ok": bool(validation.get("ok")) and bool(preflight.get("ok")) and adapter.main_script_path.exists(),
        "safe_mode": "no_send",
        "project_root": str(adapter.base_dir),
        "main_script": str(adapter.main_script_path),
        "main_script_exists": adapter.main_script_path.exists(),
        "control_state": str(adapter.control_state_path),
        "profiles": str(adapter.profiles_path),
        "message_pool": str(adapter.message_pool_path),
        "message_count": messages.get("count") or messages.get("unique_count") or 0,
        "queue": queue,
        "browser_probe": browser_probe,
        "python": dependencies.get("python", {}),
        "validation": validation,
        "preflight": preflight,
        "worker_running": status.running,
        "worker_pid": status.pid,
    }


def main() -> int:
    configure_stdio()
    parser = argparse.ArgumentParser(description="Start the Yara worker once.")
    parser.add_argument("--self-test", action="store_true", help="validate runtime without starting worker")
    parser.add_argument("--no-browser", action="store_true", help="skip Chromium auth probe during self-test")
    parser.add_argument('--diagnostic-only', action='store_true', help='read-only diagnostic self-test')
    parser.add_argument('--profile', help='profile to check during diagnostic self-test')
    parser.add_argument("--boot-force", action="store_true", help="force one cooldown bypass for a Windows startup task")
    args = parser.parse_args()

    # Самотест из окна диагностики должен завершиться до ensure_runtime_files(),
    # чтобы показать отсутствие настроек без создания новых файлов.
    if args.diagnostic_only:
        if not args.self_test or not args.no_browser:
            parser.error('--diagnostic-only requires --self-test --no-browser')
        from yara_app.diagnostic_service import DiagnosticService
        # stdout is the JSON channel for the parent window. A dependency's
        # incidental console message must not corrupt a successful check.
        with redirect_stdout(sys.stderr):
            report = DiagnosticService(ProjectAdapter(PROJECT_ROOT)).collect(args.profile, include_schedule=False)
        ok = not any(c.get('blocking') or c['status'] == 'unknown' for c in report['checks'] if c['essential'])
        print(json.dumps({'ok': ok, 'safe_mode': 'no_send', 'report': report}, ensure_ascii=False))
        return 0 if ok else 2

    try:
        adapter = ProjectAdapter(PROJECT_ROOT)
        adapter.ensure_runtime_files()
        state = adapter.get_control_state() if not args.self_test else {}
    except RestorePending as exc:
        # The active profile may not yet be restored. Do not infer it from
        # partially replaced settings, or let PowerShell report a setup error.
        reason = str(exc)
        if 'восстановлен' not in reason.lower():
            reason = f'Восстановление профиля не завершено. {reason}'
        append_event(PROJECT_ROOT / COMMON_LOGS_DIR_NAME / 'worker_scheduler.log',
                     f'Запуск остановлен. {reason}', 'ERROR')
        return 3
    except (ValueError, OSError) as exc:
        source = 'Самотест' if args.self_test else 'При входе в Windows' if args.boot_force else 'По расписанию'
        advice = ('Проверьте доступ к папке приложения и повторите попытку.' if isinstance(exc, OSError)
                  else 'Откройте диагностику и проверьте резервную копию.')
        append_event(PROJECT_ROOT / COMMON_LOGS_DIR_NAME / 'worker_scheduler.log',
                     f'{source} · Запуск отменён. Не удалось прочитать настройки. {advice}', 'ERROR')
        return 3
    print_lifecycle("start", self_test=args.self_test, no_browser=args.no_browser)

    if args.self_test:
        result = run_self_test(adapter, browser=not args.no_browser)
        if result.get("browser_probe", {}).get("enabled"):
            result["ok"] = bool(result.get("ok")) and bool(result["browser_probe"].get("ok"))
        print(json.dumps(result, ensure_ascii=False, indent=2))
        print_lifecycle("self_test_finished", ok=result.get("ok"))
        return 0 if result.get("ok") else 2

    record = schedule_recorder(adapter, state, args.boot_force)
    try:
        return start_scheduled(adapter, state, boot_request=args.boot_force, record=record)
    except Exception as exc:
        record('startup_failed', reason=type(exc).__name__)
        return 3


def newer_profile_run(adapter, original, latest, tick_started_at) -> bool:
    profile = latest.get('last_run_profile')
    started = latest.get('last_run_started_at')
    key = original.get('active_profile')
    now = time.time()

    def began_during_tick(stamp):
        return type(stamp) in (int, float) and tick_started_at <= stamp <= now

    # A restored settings file can contain a different, but historical, timestamp.
    if not began_during_tick(started) or started == original.get('last_run_started_at'):
        return False
    if isinstance(profile, str) and profile.casefold() == key.casefold():
        return True
    # Another profile overwrote the shared timestamp. Only on that race read
    # recent jobs and the profile receipt (a long queue can evict older jobs).
    for job in reversed(adapter.worker_queue().read()['history']):
        if (isinstance(job, dict) and job.get('status') in ('finished', 'interrupted')
                and isinstance(job.get('profile'), str) and job['profile'].casefold() == key.casefold()
                and began_during_tick(job.get('started_at') or job.get('claimed_at'))):
            return True
    # A finish or a Telegram report may belong to a much older process.
    return any((event.get('event') == 'run_started' and began_during_tick(event.get('timestamp')))
               or (event.get('reason') == 'queue_interrupted' and began_during_tick(event.get('started_at')))
               for event in adapter.get_run_history(key, limit=300))


def start_scheduled(adapter, original, *, boot_request=False, can_wait=True, record=print_lifecycle, key_retry=0,
                    tick_started_at=None):
    if tick_started_at is None:
        tick_started_at = time.time()
    os.environ.pop('WORKER_FORCE_SEND_ON_BOOT', None)
    key = original.get('active_profile')

    def cancelled(state):
        if state.get('paused') or state.get('stop_requested'):
            record('skip_control_flag', paused=bool(state.get('paused')), stop_requested=bool(state.get('stop_requested')),
                   recovered=bool(state.get('settings_recovered_at')))
            return True
        if any(state.get(field) != original.get(field)
               for field in ('active_profile', 'schedule_cancelled_at', 'dry_run')):
            record('skip_schedule_changed')
            return True
        return False

    status = adapter.get_worker_status()
    state = adapter.get_control_state()
    if cancelled(state):
        return 0

    def resume_queue() -> int:
        resume = getattr(adapter, 'resume_worker_queue', None)
        try:
            if not resume or resume() is not False:
                return 0
        except (OSError, ValueError) as exc:
            record('queue_resume_failed', reason=type(exc).__name__)
            return 3
        record('queue_resume_failed', reason='runner_unavailable')
        return 3

    running_profile = adapter._running_worker_profile(status) if status.running else None
    if status.running and running_profile in (None, state.get('active_profile')):
        record("skip_worker_running", pid=status.pid)
        return resume_queue()

    def report_blocked(reason: str) -> int:
        status = 'skipped' if reason == 'previous_unconfirmed' else 'failed'
        notify_worker_result(adapter, {'profile_name': state.get('active_profile'), 'results': [],
                                       'dry_run': bool(state.get('dry_run'))}, status=status, reason=reason)
        return resume_queue()

    active = next((profile for profile in adapter.get_profiles() if profile.key == state.get('active_profile')), None)
    if active is None or not active.enabled:
        record('skip_profile_disabled')
        return resume_queue()
    profile_root = adapter._bot_profile_root(key)
    if (profile_root / 'state' / 'session_import_required.json').exists():
        record('skip_session_import_required')
        return report_blocked('session_import_required')
    if (profile_root / 'browser' / '.session_import.lock').exists():
        record('skip_session_import_running')
        return report_blocked('session_import_running')
    if (profile_root / 'browser' / '.manual_login.json').exists():
        record('skip_manual_login_pending')
        return report_blocked('manual_login_pending')
    backoff_left = adapter._auth_backoff_seconds_left(profile_root / 'state' / 'auth_backoff.json')
    if backoff_left > 0:
        record('skip_auth_backoff', seconds_left=backoff_left)
        return report_blocked('auth_backoff')
    queue = adapter.queue_snapshot(key)
    if queue.get('duplicate_targets'):
        record('skip_duplicate_targets')
        return report_blocked('duplicate_targets')
    if int(queue.get('target_count') or 0) == 0:
        record('skip_no_targets')
        return report_blocked('no_targets')
    if queue.get('unconfirmed_count') == queue['target_count']:
        record('skip_delivery_unconfirmed')
        return report_blocked('previous_unconfirmed')
    # A sign-in task may start before Windows can open the TPM-bound key.
    # Do not consume the one-time boot exception, open Chrome, or mark the
    # login expired. On each bounded retry validate the whole request again.
    if (profile_root / 'browser.heart-vault').is_file():
        manager = ProfileProtection(adapter.base_dir)
        try:
            manager.key()
        except (OSError, ProtectionError):
            if boot_request and manager.path.exists() and key_retry < len(SESSION_STARTUP_DELAYS):
                delay = SESSION_STARTUP_DELAYS[key_retry]
                record('wait_session_key', delay_s=delay)
                time.sleep(delay)
                return start_scheduled(adapter, original, boot_request=True, can_wait=can_wait,
                                       record=record, key_retry=key_retry + 1, tick_started_at=tick_started_at)
            record('skip_session_key')
            report_blocked('session_unavailable')
            return 3
    if not boot_request and can_wait:
        queue, waited = wait_for_near_cooldown(adapter, queue, record=record)
        if waited:
            # Пока таймер ждал, могли остановить всё, выйти из TikTok или сменить профиль.
            return start_scheduled(adapter, original, can_wait=False, record=record, tick_started_at=tick_started_at)
    if not boot_request and int(queue.get("target_count") or 0) > 0 and int(queue.get("ready_count") or 0) == 0:
        wait_seconds = int(queue.get("next_send_in_s") or 0)
        if int(queue.get('cooldown_count') or 0) < int(queue.get('target_count') or 0):
            record('skip_delivery_unconfirmed', unconfirmed_count=queue.get('unconfirmed_count'),
                            cooldown_count=queue.get('cooldown_count'), next_ready_in_s=wait_seconds)
            queue_result = report_blocked('previous_unconfirmed')
        else:
            record("skip_all_cooldown", target_count=queue.get("target_count"), next_ready_in_s=wait_seconds)
            queue_result = resume_queue()
        try:
            adjustment = adapter.scheduler.reanchor_from_queue()
            record('schedule_aligned', **adjustment)
        except Exception:
            record('schedule_update_failed', reason='check_task_permissions_and_save_schedule')
            return 3
        return queue_result

    try:
        # Успех здесь означает запуск процесса или приём заявки в очередь.
        # Подтверждение TikTok появится позже в отчёте конкретного профиля.
        with file_lock(adapter.control_dir / 'worker_launch'):
            latest = adapter.get_control_state()
            if cancelled(latest):
                return 0
            # A recovered queue or catch-up task may have started or even
            # finished this profile since the first snapshot. Check again
            # under the launch lock for both ordinary and sign-in tasks.
            status = adapter.get_worker_status()
            if status.running and adapter._running_worker_profile(status) in (None, key):
                record("skip_worker_running", pid=status.pid)
                return resume_queue()
            if boot_request:
                # Recovery can win the launch lock and clear the old claim
                # before enqueue_locked has a chance to see it.
                uptime = system_uptime_seconds()
                if uptime is not None and adapter.worker_queue().interrupted_across_boot(key, time.time() - uptime):
                    record('skip_recovered_queue_run')
                    return resume_queue()
            # A recovered job may have finished without recording a delivery.
            # Its PID is already gone, but the worker leaves its start time.
            if newer_profile_run(adapter, original, latest, tick_started_at):
                record('skip_newer_run')
                return resume_queue()
            eligible = (claim_profile_boot_force(adapter, key, latest) if boot_request
                        else adapter.queue_snapshot(key).get('ready_count'))
            started = adapter.start_profile_worker(key) if eligible else None
    except QueueAccessChanged as exc:
        # A waiting job will be removed and reported by the dispatcher. It
        # never picks up held jobs, so only those need a scheduler report.
        if exc.held:
            record('skip_held_access_changed')
            report_blocked('queue_access_changed')
        else:
            record('skip_queue_access_changed')
            resume_queue()
        return 3
    except UnresolvedQueueRun as exc:
        # The dispatcher records the interrupted run and sends its only report.
        record('skip_unresolved_queue_run' if exc.dispatcher_ready else 'queue_resume_failed')
        return 0 if exc.dispatcher_ready else 3
    except Exception:
        report_blocked('worker_start_failed')
        raise
    if started is None:
        # Re-evaluate the recipients outside the lock before waiting,
        # notifying or realigning the schedule.
        return start_scheduled(adapter, original, can_wait=can_wait, record=record, tick_started_at=tick_started_at)
    if started.queued:
        record('worker_queued', position=started.queue_position)
    else:
        record("worker_started", pid=started.pid)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
