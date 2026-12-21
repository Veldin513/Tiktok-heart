"""Profile-local summaries for the desktop journal and Telegram. Never return raw event payloads."""
from __future__ import annotations

import math
import re
from pathlib import Path

from yara_app.log_events import phase_label
from yara_app.redaction import redact_secrets
from yara_app.run_history import history_revision
from yara_app.run_results import (
    PREVIOUS_UNCONFIRMED,
    RUN_UNREADABLE,
    SAVE_WARNINGS,
    attempt_reason,
    is_check_run,
    outcome,
    receipt_counts,
)

_TERMINAL_STATUS = {'run_failed': 'failed', 'run_skipped': 'skipped', 'run_stopped': 'stopped'}
_END = ('run_finished', *_TERMINAL_STATUS)
_REASONS = {
    'cooldown': 'Ещё не закончилась пауза между отправками.',
    'recent_guard': 'Недавно уже отправляли сообщение.',
    'session_unavailable': 'Windows не открыла сеанс. Данные сохранены. Проверьте доступ в диагностике.',
    'inbox_unavailable': 'Раздел сообщений TikTok недоступен. Повторите позже.',
    'offline': 'Не было соединения с TikTok.',
    'run_incomplete': 'Процесс не найден, итог запуска не записан.',
    'queue_interrupted': 'Процесс завершился без сохранённого итога.',
    'no_targets': 'В профиле нет адресатов.',
    'dry_run': 'Проверка без отправки.',
    'chat_not_ready': 'Чат не открылся.',
    'chat_blocked': 'Чат недоступен.',
    'chat_not_confirmed': 'Не удалось проверить адресата.',
    'auth_failed': 'Не удалось подтвердить вход в TikTok.',
    'auth_check_inconclusive': 'Не удалось проверить вход в TikTok. Повторите проверку позже.',
    'session_import_required': 'Войдите в TikTok заново.',
    'previous_unconfirmed': PREVIOUS_UNCONFIRMED,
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
        if view.get('warning'):
            label += '. ' + view['warning']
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
    record['reason'] = attempt_reason(record, targets)
    record['dry_run'] = is_check_run(record, targets)
    return record


def profile_activity(adapter, key, *, known_profiles=None, interruptions=None):
    if known_profiles is None:
        known_profiles = {p.key for p in adapter.get_profiles()}
    if not key or key not in known_profiles:
        raise ValueError('Выберите существующий профиль.')
    return activity_from_history(adapter, key, adapter.get_run_history_snapshot(key, limit=300), interruptions=interruptions)


def activity_from_history(adapter, key, history, *, target_priority=None, interruptions=None):
    if interruptions is None:
        interruptions = adapter.worker_queue().interrupted_runs(key)
    groups = _groups(history['items'], interruptions)
    # A busy JSONL file can lose every event, including run_started. The
    # per-profile state and summary are written independently of the journal.
    notice = history['message'] if history['status'] in ('partial', 'unavailable') else ''
    run = adapter.get_current_run_snapshot(key, interruptions=interruptions)
    if run['reason'] == 'run_unreadable':
        notice = notice or RUN_UNREADABLE
    pending = run['is_active'] and run.get('run_id') in groups
    _include_snapshot(groups, run, running=pending and adapter.get_profile_worker_status(key).running)
    if target_priority:
        for group in groups.values():
            group['targets'].sort(key=target_priority)
    rows = _rows(groups)
    limited = history.get('older_records_omitted') or len(history['items']) >= 300
    return {'profile_key': key, 'runs': rows, 'limited': bool(limited),
            'notice': notice}


def _ended(group):
    return 'marker' in group or 'finished' in group


def _incomplete(run):
    return {'event': 'run_failed', 'status': 'failed', 'reason': 'run_incomplete',
            'timestamp': run.get('updated_at'), 'dry_run': run['dry_run'],
            'total_targets': run['total_targets']}


def _interrupted(run):
    marker = {'event': 'run_failed', 'status': 'failed', 'reason': 'queue_interrupted',
              'timestamp': run['completed_at'], 'dry_run': run['dry_run']}
    if run.get('total_targets'):
        marker['total_targets'] = run['total_targets']
    return marker


def _include_snapshot(groups, run, *, running):
    identity = run.get('run_id')
    if not identity or running:
        return
    group = groups.get(identity)
    if run['is_active'] or run.get('reason') == 'run_incomplete':
        if group and 'started' in group and not _ended(group):
            group['marker'] = _incomplete(run)
        return
    if not _number(run.get('completed_at')) or run.get('status') not in {
        'skipped', 'failed', 'stopped', 'success', 'partial', 'paused',
    }:
        return
    if group is None:
        group = groups[identity] = {'targets': []}
    # The final journal entry wins. Fill missing details only for this exact
    # attempt. Never expose the raw summary, request, message or error.
    summary = run.get('summary') or {}
    if not summary and run.get('reason') == 'queue_interrupted' and not _ended(group):
        group['marker'] = _interrupted(run)
    if 'finished' not in group and (summary or 'marker' not in group):
        fields = ('status', 'dry_run', 'reason', 'total_targets', 'success_count', 'skipped_count',
                  'failed_count', 'completed_at')
        group['finished'] = {**{field: run.get(field) for field in fields}, 'event': 'run_finished',
                             'duration_seconds': summary.get('duration_seconds')}
        group['saved_outcome'] = run['outcome']
    if isinstance(run.get('notification'), dict):
        group.setdefault('notification', run['notification'])
    saved = [item for item in summary.get('results', []) if item.get('target') != '__run__']
    if len(saved) > len(group['targets']):
        group['targets'] = saved


def _history_key(run, revision):
    revision = revision or history_revision(Path(run['artifacts_dir']) / 'run_history.jsonl')
    if revision in ('empty', 'unavailable'):
        return None
    return (run['profile_name'], run['run_id'], run['updated_at'], run['dry_run'], run['total_targets'],
            run['status'], run['reason'], revision)


def _last_history_id(history):
    # A missing state file is different from a damaged or newer state. Never
    # skip a more recent, unfinished attempt to show an older success.
    if history.get('status') != 'ok':
        return None
    for event in reversed(history['items']):
        if event.get('event') in ('run_started', 'target_result', 'phase_timing', *_END):
            identity = event.get('run_id')
            if (event['event'] in _END and isinstance(identity, str) and re.fullmatch('[a-f0-9]{32}', identity)
                    and (_number(event.get('timestamp')) or _number(event.get('completed_at')))):
                return identity
            break
    return None


def display_run(adapter, run, running, *, revision=None):
    """Resolve stale worker state for display only. Never change launch or retry state."""
    interrupted = run.get('reason') == 'queue_interrupted' and not run.get('summary')
    identity = run.get('run_id')
    missing = not (identity or run.get('state_exists') or run.get('summary_exists') or run.get('reason'))
    if not interrupted and (running or not (run['is_active'] or missing)):
        return run
    # A missing worker can leave the same stale file for days. Keep only the
    # last display fields, not messages, recipient names or the history itself.
    key = _history_key(run, revision) if identity or missing else None
    if missing and not key:
        return run
    cached = adapter._last_run_display
    if key and cached and cached[0] == key:
        return {**run, **cached[1], 'outcome': dict(cached[1]['outcome'])}
    history = adapter.get_run_history_snapshot(run['profile_name'], limit=300) if identity or missing else {}
    if missing:
        identity = _last_history_id(history)
        if not identity:
            return run
    matching = [event for event in history.get('items', ()) if event.get('run_id') == identity]
    group = _groups(matching).get(identity, {'targets': []})
    if not _ended(group):
        group['marker'] = _interrupted(run) if interrupted else _incomplete(run)
    record = _terminal_record(group)
    incomplete = record['reason'] == 'run_incomplete'
    stamp = _number(record.get('completed_at')) or _number(record.get('timestamp'))
    fields = {
        'status': record.get('status') or 'unknown', 'is_active': False, 'reason': record['reason'],
        'dry_run': record['dry_run'], 'outcome': outcome(record), 'updated_at': stamp or run['updated_at'],
        'completed_at': None if incomplete else stamp,
        'total_targets': _number(record.get('total_targets')) or run['total_targets'],
        'current_target': None, 'summary': {}, 'delivery_verified': False, 'results_count': 0,
        **{name: _number(record.get(name)) or 0 for name in ('success_count', 'failed_count', 'skipped_count')},
    }
    if missing:
        fields.update(run_id=identity, duration_seconds=_number(record.get('duration_seconds')) or 0)
    if not run.get('notification') and group.get('notification'):
        fields['notification'] = {name: _number(group['notification'].get(name))
                                  for name in ('sent_count', 'failed_count')}
    if key and history.get('status') == 'ok':
        adapter._last_run_display = key, fields
    return {**run, **fields, 'outcome': dict(fields['outcome'])}


def _groups(items, interruptions=()):
    groups = {}
    legacy = 0
    for event in items:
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
        elif kind == 'phase_timing':
            target = event.get('target')
            group.setdefault('steps', []).append({
                'at': _number(event.get('timestamp')),
                'label': phase_label(event),
                'target': redact_secrets(target)[:160] if isinstance(target, str) else '',
                'elapsed_ms': _number(event.get('elapsed_ms')),
                'interrupted': event.get('ok') is False,
            })
        elif kind == 'run_started':
            group['started'] = event
        elif kind == 'run_finished':
            group['finished'] = event
        elif kind in _END:
            group['marker'] = event
        elif kind == 'notification_result' and isinstance(event.get('notification'), dict):
            group['notification'] = event['notification']

    for interrupted in interruptions:
        group = groups.setdefault(interrupted['run_id'], {'targets': []})
        if 'finished' not in group:
            group.setdefault('marker', interrupted)

    # One worker at a time per profile. A later start means a prior
    # unfinished attempt is no longer live, even when its state was replaced.
    starts = [group for identity, group in groups.items()
              if 'started' in group and isinstance(identity, str) and re.fullmatch('[a-f0-9]{32}', identity)]
    for group in starts[:-1]:
        if not _ended(group):
            group['marker'] = {'event': 'run_failed', 'status': 'failed', 'reason': 'run_incomplete',
                               'timestamp': group['started'].get('timestamp')}
    return groups


def attempt_rows(items, interruptions=(), *, current=None):
    groups = _groups(items, interruptions)
    if current:
        _include_snapshot(groups, current, running=current['is_active'])
    return _rows(groups)


def _rows(groups):
    rows = []
    for identity, group in groups.items():
        if not _ended(group):
            continue
        record = _terminal_record(group)
        view = group.get('saved_outcome') or outcome(record)
        reason = _REASONS.get(str(record.get('reason') or ''), '')
        if not group['targets'] and record.get('reason') in SAVE_WARNINGS:
            reason = SAVE_WARNINGS[record['reason']]
        if view['code'] == 'unknown' and reason != _REASONS['delivery_unconfirmed']:
            reason = (reason + ' ' + _REASONS['delivery_unconfirmed']).strip()
        report = group.get('notification', {})
        rows.append({
            'run_id': identity if isinstance(identity, str) else '',
            'at': _number(record.get('completed_at')) or _number(record.get('timestamp')),
            'duration': _number(record.get('duration_seconds')),
            'total': _number(record.get('total_targets')),
            'check': record.get('dry_run') is True,
            'outcome': view, 'reason': reason,
            'reports': {field: _number(report.get(field)) for field in ('sent_count', 'failed_count')},
            'steps': group.get('steps', []),
            'targets': [_target(item) for item in group['targets']],
        })
    rows.sort(key=lambda row: row['at'] or 0, reverse=True)
    return rows
