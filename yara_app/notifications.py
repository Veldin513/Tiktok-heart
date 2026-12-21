"""One-shot worker reports; never starts/stops the manual Telegram controller."""
from __future__ import annotations

import logging
import os
import re
import time
from pathlib import Path

from yara_app.redaction import redact_secrets
from yara_app.run_results import (
    PREVIOUS_UNCONFIRMED,
    SAVE_WARNINGS,
    TARGET_FAILURES,
    attempt_reason,
    checked_chats,
    is_check_run,
    outcome,
)
from yara_app.telegram_setup import TelegramSetup, profile_chat_ids

logger = logging.getLogger(__name__)

REASONS = {
    **TARGET_FAILURES,
    **SAVE_WARNINGS,
    'queue_interrupted': 'Результат запуска из очереди не сохранён.',
    'queue_access_changed': 'Права Telegram изменились. Отмените старую заявку в разделе «Профили и очередь» и запустите заново.',
    'queue_blocked': 'Запуск из очереди отменён. Причина указана ниже.',
    'session_import_required': 'Нужно снова войти в TikTok в разделе «Браузер».',
    'auth_failed': 'Не удалось подтвердить вход в TikTok.',
    'auth_check_inconclusive': 'Не удалось проверить страницу TikTok. Повторите проверку позже.',
    'inbox_unavailable': 'Раздел сообщений TikTok недоступен. Проверьте соединение и повторите позже.',
    'session_unavailable': 'На этом ПК не удалось открыть сеанс. Данные входа сохранены. Проверьте диагностику.',
    'offline': 'Нет соединения с TikTok. Проверьте сеть.',
    'previous_unconfirmed': PREVIOUS_UNCONFIRMED,
    'recent_guard': 'Сообщение недавно отправлено. Повтор пропущен.',
    'paused': 'В приложении включена пауза.',
    'stop_requested': 'Запуск остановлен пользователем.',
    'manual_login_pending': 'Не завершён ручной вход. Закройте Chrome и проверьте вход в приложении.',
    'session_import_running': 'Профиль занят переносом входа.',
    'auth_backoff': 'Проверка входа отложена после предыдущей ошибки.',
    'no_targets': 'В профиле нет адресатов.',
    'duplicate_targets': 'В профиле повторяется имя или ссылка адресата. Проверьте список перед запуском.',
    'unhandled_exception': 'Произошла ошибка запуска. Подробности в журнале приложения.',
    'worker_start_failed': 'Не удалось запустить рабочий процесс. Подробности в журнале.',
    'dry_run': 'Проверочный запуск: отправка отключена.',
    'cooldown': 'Ещё не прошла пауза до следующей отправки.',
}


def telegram_text(text: str, limit: int) -> str:
    # Telegram counts UTF-16 units; emoji can occupy two units.
    return redact_secrets(text).encode('utf-16-le')[:limit * 2].decode('utf-16-le', errors='ignore')


def report_priority(item: dict) -> int:
    # Protect the retry warning and the affected recipient from Telegram's length limit.
    if item.get('reason') in {'delivery_unconfirmed', 'send_failed'}:
        return 0
    if item.get('success') is True and item.get('confirmation') != 'server_ack':
        return 0
    if item.get('reason') in SAVE_WARNINGS:
        return 1
    if item.get('reason') == 'previous_unconfirmed' or not item.get('success') and not item.get('skipped'):
        return 1
    return 2


def report_text(summary: dict, *, status: str, reason: str = '', dry_run: bool = False) -> str:
    results = summary.get('results') or []
    reason = reason or attempt_reason(summary, results)
    record = {**summary, 'status': status, 'reason': reason, 'dry_run': dry_run or summary.get('dry_run') is True}
    dry_run = is_check_run(record, results)
    # A queue interruption has a process error and aggregate receipts, but no
    # recipient data. The error itself must not mask those receipts.
    if reason == 'queue_interrupted' and all(item.get('target') == '__run__' for item in results):
        record['results'] = []
    result = outcome(record)
    # Общие ошибки запуска входят в failed_count, но не относятся к адресатам.
    run_errors = sum(item.get('target') == '__run__' and not item.get('success') and not item.get('skipped')
                     for item in results)
    failed = max(0, int(summary.get('failed_count') or 0) - run_errors)
    if dry_run and result['code'] in {'failed', 'stopped', 'unknown'}:
        title = '🧪 ' + result['label'] + ' — отправка отключена'
    elif dry_run:
        title = '🧪 Проверочный запуск — отправка отключена'
    elif result['code'] == 'unknown':
        title = ('⚠️ ' + result['label'] if result['confirmed_count']
                 else '⚠️ Результат отправки требует проверки')
    elif result['code'] == 'partial':
        title = '⚠️ Отправлено не всё'
    elif result['code'] in {'failed', 'rejected'}:
        title = '❌ ' + result['label']
    elif result['code'] == 'stopped':
        title = '⏹ Отправка остановлена'
    elif result['code'] == 'accepted':
        title = ('⚠️' if result.get('warning') else '✅') + ' TikTok подтвердил отправку'
    else:
        title = '⏸ Отправка пропущена'
    lines = [title, f"Профиль: {summary.get('profile_name') or 'default'}"]
    completed = summary.get('completed_at')
    if type(completed) in (float, int) and 0 < completed < 32503680000:
        lines.append(time.strftime('%d.%m.%Y %H:%M:%S', time.localtime(completed)))
    targets = sorted((item for item in results if item.get('target') != '__run__'), key=report_priority)
    if not dry_run or any(item.get('target') for item in targets):
        count = checked_chats(results) if dry_run else result['confirmed_count']
        label = 'Проверено чатов' if dry_run else 'Подтверждено TikTok'
        total = summary.get('total_targets')
        progress = f'{count} из {total}' if type(total) is int and total >= max(1, count) else str(count)
        lines.append(f'{label}: {progress}')
    lines.append(f'Ошибок адресатов: {failed}')
    shown = targets[:12]
    errors = [redact_secrets(str(item['error']))[:1500] for item in results
              if item.get('target') == '__run__' and item.get('error')]
    # The worker already describes the inbox outage, including the HTTP status.
    if reason == 'inbox_unavailable' and errors:
        lines.append(errors.pop(0))
    elif reason and not any(item.get('reason') == reason for item in shown):
        lines.append(REASONS.get(reason, 'Подробности в журнале приложения.'))
    if (result['code'] == 'unknown' and not dry_run
            and reason not in {'queue_interrupted', 'delivery_unconfirmed', 'send_failed'}
            and not any(item.get('reason') in {'delivery_unconfirmed', 'send_failed'} for item in shown)):
        lines.append('Перед повтором проверьте чат TikTok.')
    for item in shown:
        name = str(item.get('target') or '')
        if item.get('success') is True and item.get('confirmation') == 'server_ack':
            detail = 'отправлено; TikTok подтвердил'
            if item.get('reason'):
                detail += '. ' + REASONS.get(item['reason'], 'Ошибка записи состояния.')
        else:
            detail = REASONS.get(item.get('reason'), 'Отправка не подтверждена.')
        lines.append(f'• {name[:100]}: {detail}')
    if len(targets) > len(shown):
        lines.append('Остальные адресаты — в журнале приложения.')
    lines.extend('Причина: ' + error for error in errors)
    for item in shown:
        if item.get('error'):
            name = str(item.get('target') or '')[:100]
            lines.append(f'Причина ({name}): ' + redact_secrets(str(item['error']))[:1500])
    return telegram_text('\n'.join(lines), 4000)


def error_photos(adapter, summary: dict) -> list[tuple[Path, str]]:
    """Only this run's referenced screenshots inside this profile's artifacts."""
    photos = []
    seen = set()
    for item in summary.get('results') or []:
        raw = item.get('screenshot_path')
        if (not raw or item.get('success') or item.get('reason') != 'chat_blocked'
                or item.get('target') in (None, '', '__run__')):
            continue
        try:
            folder = adapter._bot_profile_root(summary.get('profile_name')).resolve() / 'artifacts'
            path = Path(raw).resolve(strict=True)
            if (not path.is_relative_to(folder) or path.suffix.lower() != '.png' or not re.fullmatch(r'error_notice_[a-f0-9]{32}\.png', path.name)
                    or not path.is_file() or path.stat().st_size > 8 * 1024 * 1024 or path in seen):
                continue
            caption = f'Уведомление TikTok · {summary.get("profile_name") or "default"}'
            if item.get('target') != '__run__':
                caption += f'\nАдресат: {item.get("target") or "—"}'
            caption += '\n' + str(item.get('error') or REASONS.get(item.get('reason'), 'Ошибка обработки страницы.'))
            photos.append((path, telegram_text(caption, 900)))
            seen.add(path)
            if len(photos) == 3:
                break
        except (AttributeError, OSError, ValueError):
            logger.warning('Скриншот ошибки недоступен; текстовый отчёт сохранён.')
    return photos


def notify_worker_result(adapter, summary: dict, *, status: str, reason: str = '', dry_run: bool = False) -> dict:
    if os.getenv('TG_DISABLE_NOTIFICATIONS', '0') == '1':
        return {'ok': False, 'reason': 'disabled'}
    try:
        setup = TelegramSetup(adapter)
        config = setup._read()
        if not config.get('token') or not config.get('notify_worker_results', True):
            return {'ok': False, 'reason': 'not_configured'}
        profile = summary.get('profile_name')
        ids = sorted(profile_chat_ids(config, profile))
        token = config['token']

        def still_allowed(chat_id):
            # A request may take seconds. Never switch bots or add new
            # recipients partway through a report.
            current = setup._read()
            return (current.get('token') == token and current.get('notify_worker_results', True)
                    and chat_id in profile_chat_ids(current, profile))

        if not ids:
            return {'ok': False, 'reason': 'no_recipients', 'sent_count': 0, 'failed_count': 0}
        text = report_text(summary, status=status, reason=reason, dry_run=dry_run)
        photos = error_photos(adapter, summary)
        sent = photos_sent = 0
        recipients = len(ids)
        attachments = recipients * len(photos)
        for chat_id in ids:
            try:
                if not still_allowed(chat_id):
                    recipients -= 1
                    attachments -= len(photos)
                    continue
                result = setup._call('sendMessage', {'chat_id': chat_id, 'text': text}, token=token)
                if isinstance(result, dict) and result.get('message_id'):
                    sent += 1
                    for index, (path, caption) in enumerate(photos):
                        try:
                            if not still_allowed(chat_id):
                                attachments -= len(photos) - index
                                break
                            attachment = setup._call('sendPhoto', {'chat_id': chat_id, 'caption': caption},
                                                     token=token, photo_path=path)
                            if not isinstance(attachment, dict) or not attachment.get('message_id'):
                                raise ValueError('Telegram не подтвердил получение фото.')
                            photos_sent += 1
                        except Exception as exc:
                            logger.warning('Фото ошибки не доставлено; текст отправлен: %s', redact_secrets(str(exc)))
                else:
                    logger.warning('Telegram не подтвердил получение итогового уведомления')
            except Exception as exc:
                logger.warning('Итог Telegram не доставлен: %s', redact_secrets(str(exc)))
        if not recipients:
            return {'ok': False, 'reason': 'no_recipients', 'sent_count': 0, 'failed_count': 0}
        if sent:
            logger.info('Telegram получил отчёт для %s из %s чатов.', sent, recipients)
        result = {'ok': sent == recipients, 'sent_count': sent, 'failed_count': recipients - sent}
        if photos:
            result['photos'] = {'sent_count': photos_sent, 'failed_count': attachments - photos_sent}
        return result
    except Exception as exc:
        logger.warning('Не удалось подготовить итог Telegram: %s', redact_secrets(str(exc)))
        return {'ok': False, 'reason': 'notification_error'}
