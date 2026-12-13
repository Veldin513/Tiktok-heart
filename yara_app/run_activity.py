"""Profile-local summaries for the desktop journal. Never return raw event payloads."""
from __future__ import annotations

import math
import re

from yara_app.redaction import redact_secrets
from yara_app.run_results import is_check_run, outcome, receipt_counts

_TERMINAL_STATUS = {'run_failed': 'failed', 'run_skipped': 'skipped', 'run_stopped': 'stopped'}
_END = ('run_finished', *_TERMINAL_STATUS)
_REASONS = {
    'cooldown': 'Ещё не закончилась пауза между отправками.',
    'recent_guard': 'Недавно уже отправляли сообщение.',
    'offline': 'Не было соединения с TikTok.',
    'no_targets': 'В профиле нет адресатов.',
    'dry_run': 'Проверка без отправки.',
    'chat_not_ready': 'Чат не открылся.',
    'chat_blocked': 'Чат недоступен.',
    'chat_not_confirmed': 'Не удалось проверить адресата.',
    'auth_failed': 'Не удалось подтвердить вход в TikTok.',
    'auth_check_inconclusive': 'Не удалось проверить вход в TikTok. Повторите проверку позже.',
    'session_import_required': 'Войдите в TikTok заново.',
    'delivery_unconfirmed': 'Перед повтором проверьте чат TikTok.',
    'send_failed': 'Перед повтором проверьте чат TikTok.',
    'send_rejected': 'TikTok отклонил сообщение.',
    'send_not_attempted': 'Чат недоступен. Отправка не начиналась.',
    'target_error': 'Не удалось обработать адресата. Подробности в событиях журнала.',
    'unhandled_exception': 'Во время запуска произошла ошибка. Подробности в событиях журнала.',
    'stop_requested': 'Остановлено пользователем.',
    'paused': 'Включена общая пауза.',
}


def _number(value):
    return value if type(value) in (float, int) and 0 <= value < 10**12 and math.isfinite(value) else None


def _target(item):
    name = item.get('target')
    reason = str(item.get('reason') or '')
    label = _REASONS.get(reason)
    if not label:
        view = outcome(item)
        label = 'Нет данных об отправке' if view['code'] == 'idle' else view['label']
        if view['code'] == 'accepted' and reason == 'local_state_write_failed':
            label += '. Не удалось сохранить время отправки.'
        elif view['code'] == 'accepted' and reason == 'streak_write_failed':
            label += '. Не удалось сохранить серию.'
    return {'name': redact_secrets(name)[:160] if isinstance(name, str) and name else 'Адресат',
            'label': label}


def _terminal_record(group):
    # The worker emits a marker before its final summary. A partial summary
    # can still supply the final timestamp and counts without losing the cause.
    marker = group.get('marker', {})
    record = group.get('finished', marker).copy()
    started = group.get('started', {})
    record.setdefault('dry_run', started.get('dry_run'))
    record.setdefault('total_targets', started.get('total_targets'))
    if marker:
        status = _TERMINAL_STATUS[marker['event']]
        if record.get('status') in (None, '', 'idle'):
            record['status'] = status
        if record['status'] == status and not record.get('reason'):
            record['reason'] = marker.get('reason')
        if _number(record.get('timestamp')) is None:
            record['timestamp'] = marker.get('timestamp')

    targets = group['targets']
    if targets:
        # A truncated tail cannot override aggregate receipt counts.
        for field, value in receipt_counts(targets).items():
            record.setdefault(field, value)
    if (record.get('status') in (None, '', 'idle') and _number(record.get('skipped_count'))
            and not any(record.get(k) for k in ('failed_count', 'success_count', 'confirmed_count'))):
        record['status'] = 'skipped'
    record['dry_run'] = is_check_run(record, targets)
    return record


def profile_activity(adapter, key):
    if not key or not any(p.key == key for p in adapter.get_profiles()):
        raise ValueError('Выберите существующий профиль.')
    history = adapter.get_run_history_snapshot(key, limit=300)
    groups = {}
    legacy = 0
    for event in history['items']:
        kind = event.get('event')
        identity = event.get('run_id')
        if not isinstance(identity, str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', identity):
            # Old records have no stable identity. Never associate their recipients
            # with a different run just because two timestamps are close.
            if kind not in _END:
                continue
            legacy += 1
            identity = legacy
        group = groups.setdefault(identity, {'targets': []})
        if kind == 'target_result':
            group['targets'].append(event)
        elif kind == 'run_started':
            group['started'] = event
        elif kind == 'run_finished':
            group['finished'] = event
        elif kind in _END:
            group['marker'] = event
        elif kind == 'notification_result' and isinstance(event.get('notification'), dict):
            group['notification'] = event['notification']

    rows = []
    for identity, group in groups.items():
        if 'marker' not in group and 'finished' not in group:
            continue
        record = _terminal_record(group)
        view = outcome(record)
        reason = _REASONS.get(str(record.get('reason') or ''), '')
        if view['code'] == 'unknown' and reason != _REASONS['delivery_unconfirmed']:
            reason = (reason + ' ' + _REASONS['delivery_unconfirmed']).strip()
        report = group.get('notification', {})
        rows.append({
            'run_id': identity if isinstance(identity, str) else '',
            'at': _number(record.get('timestamp')),
            'duration': _number(record.get('duration_seconds')),
            'total': _number(record.get('total_targets')),
            'check': record.get('dry_run') is True,
            'outcome': view, 'reason': reason,
            'reports': {field: _number(report.get(field)) for field in ('sent_count', 'failed_count')},
            'targets': [_target(item) for item in group['targets']],
        })
    rows.sort(key=lambda row: row['at'] or 0, reverse=True)
    limited = history.get('older_records_omitted') or len(history['items']) >= 300
    return {'profile_key': key, 'runs': rows, 'limited': bool(limited),
            'notice': history['message'] if history['status'] in ('partial', 'unavailable') else ''}
