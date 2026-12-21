"""User-visible outcomes. Process completion alone never proves a message was sent."""
from __future__ import annotations

from typing import Any

RUN_UNREADABLE = 'Не удалось прочитать последний итог. Перед повтором сверьте журнал и чат TikTok.'
PREVIOUS_UNCONFIRMED = 'Предыдущая отправка требует проверки. Перед повтором проверьте чат TikTok.'

_CHECK_CHAT = ' Повтор заблокирован. Сверьте чат TikTok и отметьте результат в разделе «Профили и очередь».'
SAVE_WARNINGS = {
    'local_state_write_failed': 'Время отправки не сохранилось.' + _CHECK_CHAT,
    'guard_write_failed': 'Не удалось сохранить отметку о приёме.' + _CHECK_CHAT,
    'guard_and_streak_write_failed': 'Не удалось сохранить отметку о приёме и счётчик серии.' + _CHECK_CHAT,
    'streak_write_failed': 'Не удалось сохранить счётчик серии. Пауза между отправками действует.',
}

TARGET_FAILURES = {
    'delivery_unconfirmed': 'TikTok не подтвердил доставку. Проверьте чат, повтор заблокирован.',
    'chat_not_confirmed': 'Не удалось подтвердить чат адресата.',
    'chat_blocked': 'Открытию чата мешает окно или ограничение TikTok.',
    'chat_not_ready': 'Чат TikTok не открылся. Отправка не начиналась.',
    'send_failed': 'Во время отправки произошла ошибка. Проверьте чат перед повтором.',
    'send_rejected': 'TikTok отклонил отправку.',
    'send_not_attempted': 'Чат недоступен. Отправка не начиналась.',
    'target_error': 'Не удалось обработать адресата. Проверьте чат TikTok.',
}

_VIEWS = {
    'accepted': ('TikTok принял сообщение', 'ok'),
    'partial': ('Отправлено не всё', 'warn'),
    'unknown': ('Не удалось подтвердить отправку', 'warn'),
    'rejected': ('TikTok отклонил отправку', 'bad'),
    'failed': ('Отправка не выполнена', 'bad'),
    'skipped': ('Отправка не начиналась', 'info'),
    'stopped': ('Отправка остановлена', 'info'),
    'running': ('Выполняется отправка', 'info'),
    'idle': ('Отправок пока нет', 'info'),
    'finished': ('Запуск завершён', 'info'),
}

_CHECK_LABELS = {
    'running': 'Выполняется проверка',
    'skipped': 'Проверка без отправки',
    'stopped': 'Проверка остановлена',
    'failed': 'Проверка не выполнена',
}


def _count(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (ValueError, TypeError, OverflowError):
        return 0


def checked_chats(results: list[dict[str, Any]]) -> int:
    """Only reaching the verified chat in check mode counts as a completed check."""
    return sum(bool(item.get('target')) and item['target'] != '__run__' and item.get('reason') == 'dry_run'
               and not item.get('success') for item in results)


def receipt_counts(results: list[dict[str, Any]]) -> dict[str, int]:
    confirmed = sum(r.get('success') is True and r.get('confirmation') == 'server_ack' for r in results)
    unconfirmed = sum(r.get('reason') in ('delivery_unconfirmed', 'send_failed')
                      or r.get('success') is True and r.get('confirmation') != 'server_ack' for r in results)
    return {'confirmed_count': confirmed, 'unconfirmed_count': unconfirmed}


def is_check_run(record: dict[str, Any], targets: list[dict[str, Any]]) -> bool:
    """Keep the saved mode unless an actual delivery or a late check is recorded."""
    if (_count(record.get('success_count')) or _count(record.get('confirmed_count'))
            or any(t.get('success') is True for t in targets)):
        return False
    if record.get('dry_run') is True:
        return True
    return (record.get('status') == 'skipped' and not _count(record.get('unconfirmed_count'))
            and (record.get('reason') == 'dry_run' or any(t.get('reason') == 'dry_run' for t in targets)))


def attempt_reason(record: dict[str, Any], targets: list[dict[str, Any]]) -> str:
    """Keep process failures, then explain the outcome using the recorded targets."""
    if record.get('reason'):
        return str(record['reason'])
    reasons = {str(item.get('reason') or '') for item in targets}
    for reason in ('stop_requested', 'paused', 'delivery_unconfirmed', 'send_failed'):
        if reason in reasons:
            return reason
    failures = {str(item.get('reason') or 'target_error') for item in targets
                if item.get('success') is False and not item.get('skipped')}
    if failures:
        return next(iter(failures)) if len(failures) == 1 else 'target_error'
    for reason in (*SAVE_WARNINGS, 'previous_unconfirmed',
                   'dry_run', 'recent_guard', 'cooldown'):
        if reason in reasons:
            return reason
    return ''


def outcome(record: dict[str, Any]) -> dict[str, Any]:
    raw = record.get('results')
    results = [r for r in raw if isinstance(r, dict)] if isinstance(raw, list) else []
    counts = receipt_counts(results)
    confirmed = counts['confirmed_count']
    unconfirmed = counts['unconfirmed_count']
    if record.get('confirmation') == 'server_ack' and record.get('success') is True:
        confirmed = max(confirmed, 1)
    # New aggregate history records explicitly carry the count of receipts.
    if not results:
        confirmed = max(confirmed, _count(record.get('confirmed_count')))
        unconfirmed = _count(record.get('unconfirmed_count'))
    reason = attempt_reason(record, results)
    status = str(record.get('status') or '')
    event = str(record.get('event') or '')
    claimed = max(_count(record.get('success_count')), int(record.get('success') is True))
    unknown = (reason in {'delivery_unconfirmed', 'send_failed', 'run_unreadable'} or claimed > confirmed or unconfirmed > 0
               or reason in {'queue_interrupted', 'run_incomplete'} and not is_check_run(record, results)
               or status in {'success', 'partial'} and not confirmed)
    if status in {'starting', 'running'} or event == 'run_started':
        code = 'running'
    elif unknown:
        code = 'unknown'
    elif confirmed:
        incomplete = (status in {'partial', 'failed', 'stopped', 'paused'} or event == 'run_failed'
                      or _count(record.get('failed_count')) or _count(record.get('skipped_count'))
                      or _count(record.get('total_targets')) > confirmed
                      or any(r.get('success') is False for r in results))
        code = 'partial' if incomplete else 'accepted'
    elif reason == 'send_rejected':
        code = 'rejected'
    elif status in {'stopped', 'paused'} or event == 'run_stopped' or reason in {'stop_requested', 'paused'}:
        code = 'stopped'
    elif record.get('skipped') or status == 'skipped' or event == 'run_skipped':
        code = 'skipped'
    elif record.get('success') is False or record.get('failed_count') or status == 'failed' or event == 'run_failed':
        code = 'failed'
    elif event == 'run_finished':
        code = 'finished'
    else:
        code = 'idle'
    label, kind = _VIEWS[code]
    if code == 'unknown' and confirmed and unconfirmed:
        label = 'Не все отправки подтверждены'
    if is_check_run(record, results) or reason == 'dry_run':
        label = _CHECK_LABELS.get(code, label)
    view = {'code': code, 'label': label, 'kind': kind, 'confirmed_count': confirmed}
    if code in ('accepted', 'partial') and reason in SAVE_WARNINGS:
        view.update(kind='warn', warning=SAVE_WARNINGS[reason])
    return view
