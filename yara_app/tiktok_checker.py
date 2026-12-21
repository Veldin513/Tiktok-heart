
from __future__ import annotations

import atexit
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from playwright.sync_api import sync_playwright

from yara_app.auth_flow import (
    auth_backoff_seconds_left,
    clear_auth_backoff,
    explicitly_logged_out,
    init_work_browser,
    is_logged_in,
    record_session_validation,
    safe_close_context,
    wait_for_authenticated_page,
)
from yara_app.config import BASE_DIR, MessageSelector, get_cli_profile
from yara_app.delivery import (
    DeliveryRejected,
    DeliveryUnconfirmed,
    SendNotAttempted,
    SendReceipt,
    attach_delivery_tracker,
    guard_deadline,
    read_send_guard,
    send_guard_seconds,
)
from yara_app.fileio import atomic_write_text
from yara_app.log_events import log_worker_detail
from yara_app.notifications import notify_worker_result
from yara_app.profile_keys import ProtectionError
from yara_app.project_adapter import WORKER_STDOUT_NAME, ProjectAdapter
from yara_app.redaction import redact_secrets, redact_value
from yara_app.run_history import append_run_event
from yara_app.run_results import (
    SAVE_WARNINGS,
    TARGET_FAILURES,
    attempt_reason,
    checked_chats,
    is_check_run,
    receipt_counts,
)
from yara_app.runtime_paths import (
    RunLock,
    build_profile_paths,
    configure_logging,
    format_duration,
    worker_detail_logger,
)
from yara_app.tiktok_messenger import (
    InboxUnavailable,
    goto_inbox,
    open_chat_by_list,
    open_chat_by_profile,
    open_messages,
    require_inbox_available,
    send_message,
    watch_chat_updates,
)
from yara_app.ttbot.models import ControlStore, InvalidSendTime, RunSummary, StateStore, Target, safe_name_key

# Resolve interrupted restores before creating missing browser or state folders.
auth_coord_adapter = ProjectAdapter(BASE_DIR)
control_store = ControlStore()
state = control_store.load_state()
# Профиль выбирается при старте процесса. Его папки, тексты и история должны
# оставаться вместе, даже если в окне приложения уже переключили расписание.
ACTIVE_PROFILE = get_cli_profile() or state.active_profile
control_store.ensure_profile(ACTIVE_PROFILE)
PATHS = build_profile_paths(ACTIVE_PROFILE)
logger = configure_logging(PATHS)
detail_logger = worker_detail_logger(PATHS.logs_dir / WORKER_STDOUT_NAME)

store = StateStore(PATHS.state_dir, state.cooldown_hours)
run_lock = RunLock(PATHS.run_lock_file)
message_selector = MessageSelector(control_store.load_messages(ACTIVE_PROFILE))
RUN_STATE_FILE = PATHS.artifacts_dir / 'run_state.json'
RUN_HISTORY_FILE = PATHS.artifacts_dir / 'run_history.jsonl'
RUN_ID = uuid.uuid4().hex
AUTH_BACKOFF_FILE = PATHS.state_dir / 'auth_backoff.json'
TARGET_GUARD_DIR = PATHS.state_dir / 'target_send_guards'
TARGET_SEND_GUARD_SECONDS = send_guard_seconds()
CAPTCHA_SELECTORS = (
    '#captcha-verify-image',
    '.captcha-disable-scroll',
    'div[id^="secsdk-captcha"]',
    '#arkose-iframe',
    'iframe[src*="captcha"]',
)


def _write_run_state(**data) -> None:
    payload = {
        'profile_name': ACTIVE_PROFILE,
        'run_id': RUN_ID,
        'pid': os.getpid(),
        'timestamp': data.get('completed_at') or time.time(),
        **data,
    }
    atomic_write_text(RUN_STATE_FILE, json.dumps(redact_value(payload), ensure_ascii=False, indent=2))


def _append_run_history(event: str, **data: Any) -> None:
    stamp = data.get('timestamp') or data.get('completed_at') or time.time()
    payload = {
        'timestamp': stamp,
        'time': time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(stamp)),
        'profile_name': ACTIVE_PROFILE,
        'run_id': RUN_ID,
        'event': event,
        **data,
    }
    try:
        append_run_event(RUN_HISTORY_FILE, payload)
    except Exception as exc:
        logger.warning('Не удалось записать историю запуска: %s', exc)
    _write_technical_event(event, data)


def _write_technical_event(event: str, data: dict) -> None:
    try:
        log_worker_detail(detail_logger, RUN_ID, event, data)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        logger.warning('Не удалось записать технический этап запуска.')


def log_lifecycle(stage: str, **data: Any) -> None:
    _append_run_history('lifecycle', stage=stage, **data)


@contextmanager
def timed_phase(phase: str, **data: Any):
    _write_technical_event('phase_start', {'phase': phase, **data})
    started = time.perf_counter()
    ok = False
    error = ''
    try:
        yield
        ok = True
    except Exception as exc:
        error = str(exc)
        raise
    finally:
        elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
        payload = {**data, 'elapsed_ms': elapsed_ms, 'ok': ok}
        if error:
            payload['error'] = error[:300]
        _append_run_history('phase_timing', phase=phase, **payload)


def detect_captcha(page, *, timeout_ms: int = 700) -> dict[str, Any]:
    for selector in CAPTCHA_SELECTORS:
        try:
            if page.locator(selector).first.is_visible(timeout=timeout_ms):
                return {'found': True, 'selector': selector}
        except Exception:
            continue
    return {'found': False, 'selector': ''}


def wait_for_internet() -> bool:
    request = urllib.request.Request('https://www.tiktok.com/', method='HEAD')
    for attempt in range(5):
        try:
            urllib.request.urlopen(request, timeout=5).close()
            return True
        except urllib.error.HTTPError as response:
            # Ответ сервера даже при запрете HEAD означает, что связь есть.
            response.close()
            return True
        except OSError:
            if stop_or_pause_reason():
                return False
            if attempt < 4:
                for _ in range(6):
                    time.sleep(0.5)
                    if stop_or_pause_reason():
                        return False
    logger.error('Не удалось подключиться к TikTok. Проверьте сеть.')
    return False


def save_run_summary(summary: RunSummary) -> None:
    atomic_write_text(PATHS.artifacts_dir / 'run_summary.json', json.dumps(redact_value(summary.to_dict()), ensure_ascii=False, indent=2))


def force_send_on_boot() -> bool:
    return ('--startup-cooldown' in sys.argv[2:] or
            str(os.getenv('WORKER_FORCE_SEND_ON_BOOT') or '').strip().lower() in {'1', 'true', 'yes', 'on'})


def cooldown_bypass_reason() -> str | None:
    # A launch argument belongs only to this process. Do not reset timestamps
    # or persist an override that a later scheduled run could inherit.
    if '--telegram-manual' in sys.argv[2:]:
        return 'telegram_manual'
    return 'pc_startup' if force_send_on_boot() else None


def ready_targets_for_run(targets: list[Target], summary: RunSummary) -> list[Target]:
    ready: list[Target] = []
    bypass_reason = cooldown_bypass_reason()
    for target in targets:
        guard = read_send_guard(target_guard_path(target.name))
        if guard and guard['status'] == 'unconfirmed':
            summary.add_result(target=target.name, success=False, skipped=True, reason='previous_unconfirmed')
            _append_run_history('target_result', target=target.name, success=False, skipped=True, reason='previous_unconfirmed')
            continue
        try:
            cooldown = store.get_cooldown_status(target.name)
        except InvalidSendTime as exc:
            summary.add_result(target=target.name, success=False, skipped=True, reason='previous_unconfirmed', error=str(exc))
            _append_run_history('target_result', target=target.name, success=False, skipped=True,
                                reason='previous_unconfirmed', error=str(exc))
            continue
        if (cooldown.allowed or bypass_reason) and guard and time.time() < guard_deadline(guard, TARGET_SEND_GUARD_SECONDS):
            summary.add_result(target=target.name, success=False, skipped=True, reason='recent_guard')
            _append_run_history('target_result', target=target.name, success=False, skipped=True, reason='recent_guard')
            continue
        if cooldown.allowed:
            ready.append(target)
            continue
        if bypass_reason:
            _append_run_history(
                'target_cooldown_bypass',
                target=target.name,
                reason=bypass_reason,
                seconds_left=cooldown.seconds_left,
                preflight=True,
            )
            ready.append(target)
            continue
        passed_text = 'unknown' if cooldown.hours_passed is None else format_duration(int(cooldown.hours_passed * 3600))
        left_text = format_duration(cooldown.seconds_left)
        logger.info('[%s] Пауза между отправками. Прошло %s, осталось %s.', target.name, passed_text, left_text)
        summary.add_result(target=target.name, success=False, skipped=True, reason='cooldown')
        _append_run_history(
            'target_result',
            target=target.name,
            success=False,
            skipped=True,
            reason='cooldown',
            seconds_left=cooldown.seconds_left,
            preflight=True,
        )
    return ready


def target_guard_path(target_name: str) -> Path:
    return TARGET_GUARD_DIR / f'{safe_name_key(target_name)}.json'


def target_delivery_unconfirmed(target_name: str) -> bool:
    return (read_send_guard(target_guard_path(target_name)) or {}).get('status') == 'unconfirmed'


def acquire_target_send_guard(target_name: str) -> tuple[bool, dict[str, Any]]:
    TARGET_GUARD_DIR.mkdir(parents=True, exist_ok=True)
    path = target_guard_path(target_name)
    now = time.time()
    # Ставим unconfirmed до первой попытки отправить. Если процесс оборвётся после
    # нажатия Enter, истечение обычной паузы не должно разрешать повтор.
    payload = {
        'target': target_name,
        'profile_name': ACTIVE_PROFILE,
        'pid': os.getpid(),
        'started_at': now,
        'ttl_seconds': TARGET_SEND_GUARD_SECONDS,
        'status': 'unconfirmed',
    }
    for attempt in range(2):
        try:
            with path.open('x', encoding='utf-8') as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=2)
            return True, {'path': str(path), **payload}
        except FileExistsError:
            existing = read_send_guard(path)
            if existing is None:
                continue
            if existing.get('status') == 'unconfirmed':
                return False, {'path': str(path), 'reason': 'delivery_unconfirmed'}
            started_at = float(existing.get('started_at') or 0)
            age = now - started_at if started_at else TARGET_SEND_GUARD_SECONDS + 1
            deadline = guard_deadline(existing, TARGET_SEND_GUARD_SECONDS)
            if now >= deadline:
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
                except Exception:
                    if attempt == 1:
                        return False, {'path': str(path), 'reason': 'stale_guard_unlink_failed', 'age_seconds': round(age, 1)}
                continue
            return False, {
                'path': str(path),
                'reason': 'recent_guard',
                'age_seconds': round(age, 1),
                'left_seconds': max(0, int(deadline - now)),
                'pid': existing.get('pid'),
            }
    return False, {'path': str(path), 'reason': 'guard_create_failed'}


def _clear_unused_guard(target_name: str) -> None:
    try:
        target_guard_path(target_name).unlink(missing_ok=True)
    except OSError:
        # Keep the actual cancellation/rejection reason and fail closed on retry.
        logger.warning('[%s] Не удалось снять временную отметку. Повтор заблокирован до проверки чата.', target_name)


def mark_target_guard_sent(target_name: str) -> None:
    path = target_guard_path(target_name)
    try:
        payload = json.loads(path.read_text(encoding='utf-8-sig'))
    except FileNotFoundError:
        # Keep the short repeat block even when the initial file was removed.
        payload = {'status': 'unconfirmed', 'target': target_name, 'profile_name': ACTIVE_PROFILE}
    if not isinstance(payload, dict) or payload.get('status') != 'unconfirmed':
        raise ValueError('Изменилась отметка отправки.')
    payload.update({'sent_at': time.time(), 'status': 'sent'})
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2))


def stop_requested() -> bool:
    return control_store.load_state().stop_requested


def stop_or_pause_reason() -> str | None:
    state = control_store.load_state()
    if state.stop_requested:
        return 'stop_requested'
    if state.paused:
        return 'paused'
    return None


# В отчёт может попасть только известное системное уведомление. Снимок даже
# одного элемента на странице TikTok может захватить перекрывающий его чат.
_SAFE_NOTICES = {
    'Something went wrong', 'Something went wrong. Please try again later.',
    'Network error', 'Try again later', 'Что-то пошло не так',
    'Что-то пошло не так. Повторите попытку позже.', 'Ошибка сети', 'Попробуйте позже',
}


def capture_notice(page, reason: str) -> Path | None:
    if reason != 'chat_blocked' or page is None:
        return None
    try:
        dialog = page.locator('[role="dialog"]:visible, .TUXModal-content:visible')
        if dialog.count() != 1 or dialog.locator('input, iframe, canvas, img, video, svg, [contenteditable]').count():
            return None
        lines = [line.strip() for line in dialog.inner_text(timeout=800).splitlines() if line.strip()]
        if not lines or lines[0] not in _SAFE_NOTICES or any(
                line not in {'OK', 'ОК', 'Close', 'Закрыть', 'Retry', 'Повторить'} for line in lines[1:]):
            return None
        # Создаём карточку в чистом контексте без доступа к странице и данным профиля.
        browser = page.context.browser
        if browser is None:
            return None
        preview = browser.new_page(viewport={'width': 560, 'height': 180}, java_script_enabled=False)
        try:
            preview.set_content('<meta charset="utf-8"><body style="background:#182131;color:white;'
                                'font:22px sans-serif;padding:24px"><small>Уведомление TikTok</small>'
                                f'<p>{lines[0]}</p>', timeout=2000)
            image = preview.screenshot(type='png', timeout=3000)
        finally:
            preview.close()
        if not image.startswith(b'\x89PNG\r\n\x1a\n') or len(image) > 8 * 1024 * 1024:
            return None
        folder = PATHS.artifacts_dir
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f'error_notice_{uuid.uuid4().hex}.png'
        with path.open('xb') as handle:
            handle.write(image)
        return path
    except Exception:
        logger.info('Безопасная карточка недоступна. В отчёт войдёт только текст ошибки.')
        return None


def record_target_failure(summary: RunSummary, page, target: str, reason: str, error: str) -> None:
    message = TARGET_FAILURES.get(reason, TARGET_FAILURES['target_error'])
    log = logger.warning if reason in {'delivery_unconfirmed', 'send_failed'} else logger.error
    log('[%s] %s', target, message)
    detail = redact_secrets(str(error))[:1500]
    screenshot = capture_notice(page, reason)
    summary.add_result(target=target, success=False, reason=reason, error=detail, screenshot_path=screenshot)
    _append_run_history('target_result', target=target, success=False, reason=reason, error=detail,
                        screenshot_path=str(screenshot) if screenshot else None)


class _SubmissionCancelled(SendNotAttempted):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _check_submission() -> None:
    state = control_store.load_state()
    for flag in ('stop_requested', 'paused', 'dry_run'):
        if getattr(state, flag, False):
            raise _SubmissionCancelled(flag)


def _skip_before_send(summary: RunSummary, target: str, reason: str) -> None:
    if reason == 'dry_run':
        logger.info('[%s] Проверка без отправки завершена.', target)
    summary.add_result(target=target, success=False, skipped=True, reason=reason)
    _append_run_history('target_result', target=target, success=False, skipped=True, reason=reason)


def process_target(page, target: Target, summary: RunSummary) -> None:
    _write_run_state(status='running', current_target=target.name, total_targets=summary.total_targets,
                     dry_run=summary.dry_run)
    logger.info('Проверяем чат с %s.', target.name)
    with timed_phase('target_cooldown_check', target=target.name):
        cooldown = store.get_cooldown_status(target.name)
    if not cooldown.allowed:
        bypass_reason = cooldown_bypass_reason()
        if bypass_reason:
            logger.info('[%s] Запуск без ожидания конца паузы. Осталось %s.', target.name, format_duration(cooldown.seconds_left))
            _append_run_history('target_cooldown_bypass', target=target.name, reason=bypass_reason, seconds_left=cooldown.seconds_left)
        else:
            passed_text = 'неизвестно' if cooldown.hours_passed is None else format_duration(int(cooldown.hours_passed * 3600))
            left_text = format_duration(cooldown.seconds_left)
            logger.info('[%s] Рано. Прошло %s. Осталось %s.', target.name, passed_text, left_text)
            summary.add_result(target=target.name, success=False, skipped=True, reason='cooldown')
            _append_run_history('target_result', target=target.name, success=False, skipped=True, reason='cooldown', seconds_left=cooldown.seconds_left)
            return

    with watch_chat_updates(page) as check_updates:
        _process_ready_target(page, target, summary, check_updates)


def _process_ready_target(page, target: Target, summary: RunSummary, check_updates) -> None:
    with timed_phase('target_open_messages', target=target.name):
        open_messages(page)
    check_updates()
    require_work_session(page)
    # Prefer the DM list, but verify its unique account handle when configured.
    # A duplicate/unknown name falls back to the configured public profile.
    try:
        with timed_phase('target_open_chat', target=target.name, method='list'):
            chat_opened = (open_chat_by_list(page, target.name, target.profile_url) if target.profile_url
                           else open_chat_by_list(page, target.name))
        if not chat_opened and target.profile_url:
            check_updates()
            with timed_phase('target_open_chat', target=target.name, method='profile'):
                chat_opened = open_chat_by_profile(page, target.profile_url)
    except SendNotAttempted as exc:
        check_updates()
        record_target_failure(summary, page, target.name, getattr(exc, 'reason', 'chat_blocked'), str(exc))
        return
    except (AuthSessionUnavailable, AuthCheckInconclusive, InboxUnavailable):
        raise
    except Exception as exc:
        check_updates()
        record_target_failure(summary, page, target.name, 'chat_not_confirmed', str(exc))
        return
    check_updates()
    if not chat_opened:
        record_target_failure(summary, page, target.name, 'chat_not_confirmed', 'Не удалось подтвердить чат адресата. Отправка не начиналась.')
        return

    require_work_session(page)
    check_updates(wait=True)
    runtime_state = control_store.load_state()
    # Открытие чата занимает время. За это время пользователь мог нажать «Стоп».
    for flag in ('stop_requested', 'paused'):
        if getattr(runtime_state, flag, False):
            _skip_before_send(summary, target.name, flag)
            return
    message = message_selector.next()
    if summary.dry_run or runtime_state.dry_run:
        logger.info('[%s] Проверка без отправки завершена.', target.name)
        summary.add_result(target=target.name, success=False, skipped=True, reason='dry_run', message=message, streak_count=store.get_streak_count(target.name))
        _append_run_history('target_result', target=target.name, success=False, skipped=True, dry_run=True, reason='dry_run')
        return

    guard_ok, guard = acquire_target_send_guard(target.name)
    if not guard_ok:
        reason = 'previous_unconfirmed' if guard.get('reason') == 'delivery_unconfirmed' else 'recent_guard'
        logger.warning('[%s] Повтор заблокирован. Проверьте предыдущую отправку.', target.name)
        summary.add_result(target=target.name, success=False, skipped=True, reason=reason)
        _append_run_history('target_result', target=target.name, success=False, skipped=True, reason=reason, guard=guard)
        return

    def before_submit():
        require_inbox_available(page)
        check_updates(wait=True)
        _check_submission()

    try:
        with timed_phase('target_send_message', target=target.name):
            receipt = send_message(page, message, before_submit)
            if not isinstance(receipt, SendReceipt):
                raise DeliveryUnconfirmed('Нет подтверждения сервера TikTok.')
    except InboxUnavailable:
        _clear_unused_guard(target.name)
        raise
    except _SubmissionCancelled as exc:
        _clear_unused_guard(target.name)
        _skip_before_send(summary, target.name, exc.reason)
        return
    except (DeliveryUnconfirmed, DeliveryRejected, SendNotAttempted) as exc:
        reason = 'send_not_attempted' if isinstance(exc, SendNotAttempted) else ('send_rejected' if isinstance(exc, DeliveryRejected) else 'delivery_unconfirmed')
        if reason == 'delivery_unconfirmed':
            path = target_guard_path(target.name)
            # The initial guard is already durable. A failed refresh must not hide an uncertain send.
            try:
                payload = json.loads(path.read_text(encoding='utf-8'))
                if isinstance(payload, dict):
                    payload.update({'status': 'unconfirmed', 'updated_at': time.time()})
                    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2))
            except (OSError, ValueError):
                logger.warning('Не удалось обновить отметку отправки. Проверьте чат перед повтором.')
        else:
            _clear_unused_guard(target.name)
        record_target_failure(summary, page, target.name, reason, str(exc))
        if explicitly_logged_out(page):
            mark_session_import_required('session_lost_during_send')
            raise AuthSessionUnavailable('Вход потерян во время отправки.') from None
        return
    except (AuthSessionUnavailable, AuthCheckInconclusive):
        raise
    except Exception as exc:
        record_target_failure(summary, page, target.name, 'send_failed', str(exc))
        return

    # A local write failure cannot undo the server's receipt. Keep the
    # initial block until the timestamp is durable, then report once.
    reason = None
    streak = None
    with timed_phase('target_save_state', target=target.name):
        try:
            store.mark_sent_now(target.name)
        except OSError:
            reason = 'local_state_write_failed'
        else:
            try:
                mark_target_guard_sent(target.name)
            except (OSError, ValueError, RecursionError):
                reason = 'guard_write_failed'
            try:
                streak = store.update_streak_stats(target.name)
            except Exception:
                reason = 'guard_and_streak_write_failed' if reason else 'streak_write_failed'

    result = {'target': target.name, 'success': True, 'confirmation': 'server_ack'}
    if streak:
        result['streak_count'] = streak.current_count
    if reason:
        result['reason'] = reason
        logger.warning('[%s] TikTok принял сообщение. %s', target.name, SAVE_WARNINGS[reason])
    else:
        logger.info('[%s] ✅ TikTok принял сообщение. Дней в серии: %s.', target.name, streak.current_count)
    summary.add_result(**result, message=message)
    _append_run_history('target_result', **result, is_new_day=streak.is_new_day if streak else None,
                        server_message_id=receipt.server_message_id, transport=receipt.transport)
    time.sleep(1.5)


class AuthSessionUnavailable(RuntimeError):
    pass


class AuthCheckInconclusive(RuntimeError):
    pass


def mark_session_import_required(reason: str) -> None:
    marker = PATHS.state_dir / 'session_import_required.json'
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({'reason': reason, 'at': time.time()}), encoding='utf-8')
    record_session_validation(PATHS.state_dir, valid=False, source='worker', reason=reason)
    logger.warning('Работа остановлена: нужен ручной вход через раздел «Браузер». Причина: %s', reason)


def require_work_session(page) -> None:
    require_inbox_available(page)
    if explicitly_logged_out(page) or detect_captcha(page, timeout_ms=700).get('found'):
        mark_session_import_required('session_lost_during_run')
        raise AuthSessionUnavailable('Сессия потеряна. Выполните ручной вход через раздел «Браузер».')
    if not is_logged_in(page):
        record_session_validation(PATHS.state_dir, valid=None, source='worker', reason='page_not_ready')
        raise AuthCheckInconclusive('Страница не готова; потеря входа не подтверждена.')


def open_logged_in_work_browser(playwright):
    # Unattended runs never reset profiles or open a password/QR login flow.
    if (PATHS.state_dir / 'session_import_required.json').exists():
        logger.warning('Нужен ручной вход; повторная проверка браузером пропущена.')
        return False, None, None
    if auth_backoff_seconds_left(AUTH_BACKOFF_FILE) > 0:
        logger.warning('Пауза авторизации активна; браузер не открывается.')
        return False, None, None
    context = None
    page = None
    keep = False
    try:
        with timed_phase('work_browser_launch'):
            context = init_work_browser(playwright, PATHS.user_data_dir)
        page = context.pages[0] if context.pages else context.new_page()
        attach_delivery_tracker(page)
        with timed_phase('work_browser_goto_messages'):
            goto_inbox(page, timeout=60000)
        if detect_captcha(page, timeout_ms=700).get('found'):
            mark_session_import_required('verification_required')
            return False, None, None
        if not wait_for_authenticated_page(page):
            if explicitly_logged_out(page):
                mark_session_import_required('session_not_confirmed')
                return False, None, None
            record_session_validation(PATHS.state_dir, valid=None, source='worker', reason='auth_check_timeout')
            raise AuthCheckInconclusive('Страница TikTok не загрузилась или изменилась. Требование нового входа не установлено.')
        clear_auth_backoff(AUTH_BACKOFF_FILE)
        record_session_validation(PATHS.state_dir, valid=True, source='worker')
        keep = True
        return True, context, page
    finally:
        if context is not None and not keep:
            safe_close_context(context, page)


def run_browser_self_test() -> dict[str, Any]:
    result: dict[str, Any] = {
        'ok': False,
        'mode': 'self_test_no_send',
        'profile_name': ACTIVE_PROFILE,
        'user_data_dir': str(PATHS.user_data_dir),
        'opened_browser': False,
        'logged_in': False,
        'captcha': {'found': False, 'selector': ''},
        'url': '',
        'phases': [],
    }
    context = None
    page = None

    if (PATHS.state_dir / 'session_import_required.json').exists():
        result['error'] = 'Нужен свежий перенос входа из Chrome. Повторные обращения к TikTok остановлены.'
        return result

    @contextmanager
    def local_phase(name: str):
        started = time.perf_counter()
        item: dict[str, Any] = {'phase': name, 'ok': False}
        try:
            yield
            item['ok'] = True
        except Exception as exc:
            item['error'] = str(exc)[:300]
            raise
        finally:
            item['elapsed_ms'] = round((time.perf_counter() - started) * 1000, 1)
            result['phases'].append(item)

    try:
        with sync_playwright() as playwright:
            try:
                with local_phase('launch_work_browser'):
                    context = init_work_browser(playwright, PATHS.user_data_dir)
                    result['opened_browser'] = True
                page = context.pages[0] if context.pages else context.new_page()
                with local_phase('goto_messages'):
                    goto_inbox(page, timeout=60000)
                    result['url'] = getattr(page, 'url', '') or ''
                with local_phase('captcha_probe'):
                    result['captcha'] = detect_captcha(page, timeout_ms=700)
                with local_phase('auth_probe'):
                    result['logged_in'] = wait_for_authenticated_page(page)
                    result['url'] = getattr(page, 'url', '') or result.get('url', '')
                    result['explicit_logout'] = explicitly_logged_out(page)
            finally:
                safe_close_context(context, page)
        result['ok'] = bool(result['opened_browser']) and bool(result['logged_in']) and not bool(result['captcha'].get('found'))
        invalid = bool(result['captcha'].get('found')) or bool(result.get('explicit_logout'))
        record_session_validation(PATHS.state_dir, valid=True if result['ok'] else (False if invalid else None), source='self_test', reason='' if result['ok'] else 'session_not_confirmed')
        if not result['ok'] and invalid:
            mark_session_import_required('self_test_not_confirmed')
    except Exception as exc:  # noqa: BLE001
        result['ok'] = False
        result['error'] = str(exc)
    return result


def final_run_status(summary: RunSummary, preferred: str = 'idle') -> str:
    """Return a stable terminal status without losing an explicit failure or stop."""
    if preferred not in {'idle', 'starting', 'running'}:
        return preferred
    if any(item.reason in {'stop_requested', 'paused'} for item in summary.results):
        return 'stopped'
    if summary.failed_count or (summary.success_count and summary.skipped_count):
        return 'partial' if summary.success_count else 'failed'
    if summary.success_count:
        return 'success'
    if summary.skipped_count:
        return 'skipped'
    return 'idle'


def release_worker_run() -> None:
    try:
        if control_store.load_state().last_run_pid == os.getpid():
            control_store.update_state(last_run_pid=None, stop_requested=False)
    finally:
        run_lock.release()


def check_tiktok_streak() -> None:
    global RUN_ID
    # The dispatcher persists this ID before spawning, even if it can't save the PID later.
    queued = next((arg.split('=', 1)[1] for arg in sys.argv[2:]
                   if re.fullmatch(r'--queue-run-id=[0-9a-f]{32}', arg)), None)
    RUN_ID = queued or uuid.uuid4().hex
    logger.info('Запуск для профиля %s.', ACTIVE_PROFILE)
    log_lifecycle('worker_start', profile=ACTIVE_PROFILE, pid=os.getpid())
    if not run_lock.acquire():
        logger.warning('Профиль %s уже запущен. Пропускаю этот старт.', ACTIVE_PROFILE)
        log_lifecycle('worker_skip_lock_busy', profile=ACTIVE_PROFILE)
        return
    atexit.register(release_worker_run)

    runtime_state = control_store.load_state()
    # The launcher clears the previous stop before spawning. A stop received
    # while Python imports the worker belongs to this run and must survive.
    if runtime_state.paused:
        early_reason = 'paused'
    else:
        control_store.update_state(last_run_pid=os.getpid(), last_run_started_at=time.time())
        early_reason = stop_or_pause_reason()
    if early_reason:
        try:
            status = 'paused' if early_reason == 'paused' else 'stopped'
            if status == 'paused':
                logger.info('Отправка на паузе. Запуск для %s пропущен.', ACTIVE_PROFILE)
            else:
                logger.info('Запуск остановлен до начала отправки.')
            log_lifecycle('worker_skip_' + status, profile=ACTIVE_PROFILE)
            end = dict(status=status, reason=early_reason, dry_run=runtime_state.dry_run, completed_at=time.time())
            _append_run_history('run_stopped', **end)
            _write_run_state(**end)
        finally:
            release_worker_run()
        return
    run_start = time.time()
    profiles = control_store.load_profiles()
    targets = [Target(name=item['name'], profile_url=item.get('url')) for item in profiles.get(ACTIVE_PROFILE, [])]
    summary = RunSummary(profile_name=ACTIVE_PROFILE, total_targets=len(targets), run_id=RUN_ID, dry_run=runtime_state.dry_run)
    notify_run_finished = True
    terminal_status = 'idle'
    terminal_reason = ''
    _write_run_state(status='starting', total_targets=len(targets), current_target=None, dry_run=summary.dry_run)
    _append_run_history('run_started', total_targets=len(targets), dry_run=runtime_state.dry_run)
    try:
        if not targets:
            terminal_status = 'skipped'
            terminal_reason = 'no_targets'
            logger.warning('В активном профиле %s нет адресатов. Запуск пропущен.', ACTIVE_PROFILE)
            log_lifecycle('worker_skip_no_targets', profile=ACTIVE_PROFILE)
            summary.add_result(target='__run__', success=False, skipped=True, reason='no_targets')
            _append_run_history('run_skipped', reason='no_targets')
            return
        ready_targets = ready_targets_for_run(targets, summary)
        if not ready_targets:
            terminal_status = 'skipped'
            skipped_reasons = {item.reason for item in summary.results}
            terminal_reason = next((reason for reason in ('previous_unconfirmed', 'delivery_unconfirmed', 'recent_guard')
                                    if reason in skipped_reasons), 'cooldown')
            notify_run_finished = terminal_reason != 'cooldown'
            if terminal_reason in {'previous_unconfirmed', 'delivery_unconfirmed'}:
                logger.warning('Запуск пропущен. Проверьте предыдущую отправку в чате TikTok.')
                log_lifecycle('worker_skip_unconfirmed', profile=ACTIVE_PROFILE, target_count=len(targets))
            else:
                if len(targets) > 1 or terminal_reason == 'recent_guard':
                    logger.info('Все адресаты на паузе. Браузер не открывался.')
                log_lifecycle('worker_skip_all_cooldown', profile=ACTIVE_PROFILE, target_count=len(targets))
            _append_run_history('run_skipped', reason=terminal_reason,
                                cooldown_count=sum(item.reason == 'cooldown' for item in summary.results))
            return
        with timed_phase('internet_check'):
            online = wait_for_internet()
        stop_reason = stop_or_pause_reason()
        if stop_reason:
            terminal_status = 'stopped'
            terminal_reason = stop_reason
            logger.info('Запуск остановлен во время проверки связи.')
            _append_run_history('run_stopped', reason=stop_reason)
            return
        if not online:
            terminal_status = 'failed'
            terminal_reason = 'offline'
            log_lifecycle('worker_failed_offline', profile=ACTIVE_PROFILE)
            _append_run_history('run_failed', reason='offline')
            return
        with sync_playwright() as playwright:
            logged_in, work_context, work_page = open_logged_in_work_browser(playwright)
            if not logged_in:
                terminal_status = 'failed'
                terminal_reason = 'auth_failed'
                log_lifecycle('worker_failed_auth', profile=ACTIVE_PROFILE)
                summary.add_result(target='__run__', success=False, reason='auth_failed')
                _append_run_history('run_failed', reason='auth_failed')
                return
            try:
                if work_context is None or work_page is None:
                    with timed_phase('work_browser_launch_reopen'):
                        work_context = init_work_browser(playwright, PATHS.user_data_dir)
                    work_page = work_context.pages[0] if work_context.pages else work_context.new_page()
                    with timed_phase('work_browser_goto_messages_reopen'):
                        goto_inbox(work_page, timeout=60000)
                    with timed_phase('work_browser_captcha_check_reopen'):
                        require_work_session(work_page)
                stop_reason = stop_or_pause_reason()
                if stop_reason:
                    terminal_status = 'stopped'
                    terminal_reason = stop_reason
                    logger.info('Запуск остановлен до начала отправки.')
                    summary.add_result(target='__run__', success=False, skipped=True, reason=stop_reason)
                    _append_run_history('run_stopped', reason=stop_reason)
                    return
                logger.info('Адресатов для проверки: %s.', len(ready_targets))
                log_lifecycle('dispatch_start', profile=ACTIVE_PROFILE, ready_targets=len(ready_targets), dry_run=runtime_state.dry_run)
                _write_run_state(status='running', current_target=None, total_targets=summary.total_targets,
                                 dry_run=summary.dry_run)
                for target in ready_targets:
                    stop_reason = stop_or_pause_reason()
                    if stop_reason:
                        terminal_status = 'stopped'
                        terminal_reason = stop_reason
                        logger.info('Запуск остановлен перед следующим адресатом.')
                        summary.add_result(target='__run__', success=False, skipped=True, reason=stop_reason)
                        _append_run_history('run_stopped', reason=stop_reason)
                        break
                    try:
                        process_target(work_page, target, summary)
                        if summary.results and summary.results[-1].reason in {'stop_requested', 'paused'}:
                            terminal_status = 'stopped'
                            terminal_reason = summary.results[-1].reason
                            logger.info('Запуск остановлен до отправки сообщения.')
                            _append_run_history('run_stopped', reason=terminal_reason)
                            break
                    except (AuthSessionUnavailable, AuthCheckInconclusive, InboxUnavailable):
                        raise
                    except Exception as exc:
                        record_target_failure(summary, work_page, target.name, 'target_error', str(exc))
            finally:
                safe_close_context(work_context, work_page)
    except ProtectionError:
        terminal_status = 'failed'
        terminal_reason = 'session_unavailable'
        logger.error('Windows не открыла сохранённый сеанс. Файлы оставлены на месте. Проверьте доступ в диагностике.')
        summary.add_result(target='__run__', success=False, reason=terminal_reason)
        _append_run_history('run_failed', reason=terminal_reason)
    except InboxUnavailable as exc:
        terminal_status = 'failed'
        terminal_reason = 'inbox_unavailable'
        summary.add_result(target='__run__', success=False, reason=terminal_reason, error=str(exc))
        _append_run_history('run_failed', reason=terminal_reason)
        logger.error('%s', exc)
    except AuthCheckInconclusive as exc:
        terminal_status = 'failed'
        terminal_reason = 'auth_check_inconclusive'
        summary.add_result(target='__run__', success=False, reason=terminal_reason,
                           error=redact_secrets(str(exc))[:1500])
        _append_run_history('run_failed', reason=terminal_reason)
        logger.warning('Не удалось проверить страницу TikTok. Вход не признан потерянным; отправка не выполняется.')
    except AuthSessionUnavailable as exc:
        terminal_status = 'failed'
        terminal_reason = 'session_import_required'
        summary.add_result(target='__run__', success=False, reason=terminal_reason,
                           error=redact_secrets(str(exc))[:1500])
        _append_run_history('run_failed', reason=terminal_reason)
    except Exception as exc:
        terminal_status = 'failed'
        terminal_reason = 'unhandled_exception'
        summary.add_result(target='__run__', success=False, reason=terminal_reason,
                           error=redact_secrets(str(exc))[:1500])
        _append_run_history('run_failed', reason=terminal_reason, error=str(exc)[:300])
        raise
    finally:
        summary.duration_seconds = time.time() - run_start
        terminal_status = final_run_status(summary, terminal_status)
        # Freeze the same time, reason and effective mode for all consumers.
        summary.status = terminal_status
        summary.completed_at = time.time()
        summary_data = summary.to_dict()
        terminal_reason = terminal_reason or attempt_reason(summary_data, summary_data['results'])
        summary.reason = summary_data['reason'] = terminal_reason
        summary.dry_run = summary_data['dry_run'] = is_check_run(summary_data, summary_data['results'])
        try:
            try:
                save_run_summary(summary)
            except OSError:
                logger.warning('Не удалось сохранить отдельный файл итога запуска.')
            try:
                _write_run_state(
                    status=terminal_status,
                    reason=terminal_reason or None,
                    dry_run=summary.dry_run,
                    completed_at=summary.completed_at,
                    current_target=None,
                    total_targets=summary.total_targets,
                    summary=summary_data,
                )
            except OSError:
                logger.warning('Не удалось обновить состояние запуска. Проверьте итог в истории.')
            _append_run_history(
                'run_finished',
                status=terminal_status,
                dry_run=summary.dry_run,
                reason=terminal_reason or None,
                timestamp=summary.completed_at,
                success_count=summary.success_count,
                skipped_count=summary.skipped_count,
                failed_count=summary.failed_count,
                total_targets=summary.total_targets,
                checked_count=checked_chats(summary_data['results']),
                **receipt_counts(summary_data['results']),
                duration_seconds=round(summary.duration_seconds, 2),
            )
            if summary.total_targets > 1 and (summary.success_count or summary.failed_count):
                logger.info('Итог запуска. Принято: %s, пропущено: %s, ошибок: %s.',
                            summary.success_count, summary.skipped_count, summary.failed_count)
            log_lifecycle(
                'worker_finish',
                profile=ACTIVE_PROFILE,
                status=terminal_status,
                reason=terminal_reason or None,
                success=summary.success_count,
                skipped=summary.skipped_count,
                failed=summary.failed_count,
                duration_seconds=round(summary.duration_seconds, 2),
            )
        finally:
            from yara_app.profile_vault import seal_idle_profiles
            seal_idle_profiles(auth_coord_adapter, ACTIVE_PROFILE)
            try:
                release_worker_run()
            finally:
                try:
                    if notify_run_finished:
                        notification = notify_worker_result(auth_coord_adapter, summary_data, status=terminal_status,
                                                            reason=terminal_reason, dry_run=summary.dry_run)
                        # A next worker may already own run_state.json after lock
                        # release. Keep the report in a per-attempt file instead.
                        try:
                            atomic_write_text(PATHS.artifacts_dir / f'notification_{summary.run_id}.json',
                                              json.dumps({'run_id': summary.run_id, 'notification': notification,
                                                          'completed_at': time.time()}, ensure_ascii=False))
                            _append_run_history('notification_result', notification=notification)
                        except OSError:
                            logger.warning('Не удалось сохранить результат уведомления Telegram.')
                finally:
                    try:
                        auth_coord_adapter.resume_worker_queue()
                    except Exception:
                        logger.warning('Не удалось продолжить очередь. Она сохранена; повторите запуск очереди в приложении.')
        # Anchor to completed sends, including manual launches. No resident
        # timer or extra queue checks are created by this adjustment.
        try:
            adjustment = auth_coord_adapter.scheduler.reanchor_from_queue()
            if adjustment.get('updated'):
                logger.info('Следующий запуск по паузе адресата: %s', adjustment.get('first_run_at'))
        except Exception:
            logger.warning('Не удалось обновить время расписания. Пересохраните задачи Windows с правами администратора.')


if __name__ == '__main__':
    check_tiktok_streak()
