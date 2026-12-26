"""Use the same severity in diagnostic counts, journal filters and row colours."""

import re

from yara_app.redaction import redact_secrets
from yara_app.run_results import SAVE_WARNINGS, outcome

LOG_PAGE_BYTES = 2 * 1024 * 1024

_ERROR = re.compile(
    r'\[(?:error|critical|fatal)\]|\b(?:error|fatal|critical)(?=:|\s|$)|traceback|exception\b|\bошибка\b|^\s*[\w.]+error:'
)
_SUCCESS = re.compile(r'✅|\bsuccess\b(?!\s*[:=]\s*(?:0|false))|\bуспех\b|\bуспешно\b')
_STAMP = r'\d{2}\.\d{2}\.\d{4} \d{2}:\d{2}:\d{2}'
# A valid profile key can itself be "error", "success", "login-409", etc.
# Ignore only that field in known records. Keep any actual failure after it.
_TASK_PROFILE = re.compile(
    _STAMP + r' \[\w+\] (?:'
    r'(?:при входе в windows|по расписанию) · |'
    r'(?:заявка сохранена\. нужен вход в |не удалось запустить )?профиль |'
    r'(?:(?:начат |завершён )?запуск|заявка|отменено заявок для) профиля |'
    r'(?:#[0-9a-f]{8} · )?старт процесса · pid \d+ · профиль |'
    r'\[lifecycle\] [a-z_]+ profile=)'
    r'([a-z0-9][a-z0-9_-]{0,47})(?=[ .:]|$)'
)
# Startup recovery writes INFO for both committing the new version and undoing
# an interrupted installation. Recognize only the fixed launcher records.
_UPDATE_RECOVERY = re.compile(
    _STAMP + r' \[INFO\] (?:(Прерванное обновление отменено|Обновление сохранилось не полностью)\. '
    r'Восстановлена|Откат завершён\. Восстановлена|Обновление завершено\. Установлена) версия '
    r'[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}\.'
)


def classify_log_line(line: str) -> str:
    return log_line_details(line)[0]


def log_line_details(line: str) -> tuple[str, str]:
    """Return severity and lowercase text for keyword filters, never for display or search."""
    low = line.lower()
    if match := _TASK_PROFILE.match(low):
        low = low[:match.start(1)] + low[match.end(1):]
    elif 'target=' in line and (match := _TECHNICAL.fullmatch(line)) and match[3].startswith('phase:'):
        low = _FIELD.sub(lambda field: '' if field[1] == 'target' else field[0], line).lower()
    elif ' · ' in line and (match := _STEP_TARGET.match(line)):
        low = (line[:match.start(1)] + line[match.end(1):]).lower()
    if ' версия ' in line and (recovery := _UPDATE_RECOVERY.fullmatch(line)):
        return ("warning" if recovery[1] else "success"), low
    return _severity(low), low


def _severity(low: str) -> str:
    if (("error" in low or "fatal" in low or "critical" in low or "traceback" in low
         or "exception" in low or "ошибка" in low) and _ERROR.search(low)):
        return "error"
    if "warning" in low or "[warn]" in low or "предупрежд" in low:
        return "warning"
    if ("✅" in low or "success" in low or "успех" in low or "успешно" in low) and _SUCCESS.search(low):
        return "success"
    if "[debug]" in low:
        return "debug"
    if "[info]" in low:
        return "info"
    return ""


_START = re.compile(_STAMP + r' \[INFO\] (?:\[lifecycle\] worker_start |(?:#[0-9a-f]{8} · )?Старт процесса · PID )')
_TECHNICAL = re.compile(rf'({_STAMP}) \[(INFO|WARNING)\] \[(lifecycle|phase:[a-z_]+)\] (.*)')
_FIELD = re.compile(r'(?:^| )([a-z_]+)=(.*?)(?= [a-z_]+=|$)')
_FINISH = re.compile(r'finish ([0-9]+(?:\.[0-9]+)?)ms ok=(True|False)(?: |$)')


def latest_worker_lines(lines: list[str]) -> list[str]:
    """Only status indicators are limited to the last attempt. The journal keeps every line."""
    for index in range(len(lines) - 1, -1, -1):
        if _START.match(lines[index]):
            return lines[index:]
    return lines


_RUN_ERROR = re.compile(_STAMP + r' \[ERROR\] #([0-9a-f]{8}) · (.+)')
_FAILED_TOTAL = re.compile(
    r' · \d+(?:\.\d+)? с · принято \d+(?: · проверено \d+)? · пропусков \d+ · ошибок ([1-9]\d{0,8})(?: · код [a-z_]+)?$'
)


def diagnostic_worker_lines(lines: list[str]) -> list[str]:
    """Omit a failed total only when its target errors are already in this diagnostic window."""
    failures: dict[str, int] = {}
    result = []
    for line in latest_worker_lines(lines):
        match = _RUN_ERROR.fullmatch(line)
        if match:
            run, body = match.groups()
            if re.search(r'(?:^| · )Ошибка · код [a-z_]+$', body):
                failures[run] = failures.get(run, 0) + 1
            elif (total := _FAILED_TOTAL.search(body)) and failures.get(run) == int(total[1]):
                continue
        result.append(line)
    return result


_PHASES = {
    'internet_check': 'Проверка соединения',
    'work_browser_launch': 'Запуск браузера',
    'work_browser_goto_messages': 'Открытие сообщений',
    'work_browser_captcha_check': 'Проверка ограничений TikTok',
    'target_cooldown_check': 'Проверка интервала',
    'target_open_messages': 'Открытие списка чатов',
    'target_open_chat': 'Переход в чат',
    'target_send_message': 'Запрос на отправку',
    'target_save_state': 'Сохранение результата',
}

# A recipient named "error" or "success" must remain searchable without
# overriding the severity of the phase, including in older converted logs.
_STEP_TARGET = re.compile(
    _STAMP + r' \[\w+\] (?:#[0-9a-f]{8} · )?(.{1,120}?) · (?:'
    + '|'.join(map(re.escape, _PHASES.values()))
    + r'|Подтверждение получено от сервера TikTok|Проверка чата завершена|Пропуск|Ошибка|Без ожидания интервала)(?= |$)'
)


def phase_label(data: dict) -> str:
    phase = str(data.get('phase') or '')
    title = _PHASES.get(phase.removesuffix('_reopen'), 'Этап')
    if phase.endswith('_reopen'):
        title += ' повторно'
    return title + {'list': ' из списка', 'profile': ' из профиля'}.get(str(data.get('method')), '')


# These lifecycle records predate the separate result rows for each run.
_LEGACY_STAGES = {
    'worker_skip_paused': ('INFO', 'Пропуск · общая пауза'),
    'worker_skip_stopped': ('INFO', 'Запуск остановлен до начала отправки'),
    'worker_skip_no_targets': ('INFO', 'Пропуск · нет адресатов'),
    'worker_skip_all_cooldown': ('INFO', 'Пропуск · у всех адресатов ещё действует интервал отправки'),
    'worker_skip_unconfirmed': ('WARNING', 'Пропуск · проверьте предыдущую отправку в чате TikTok'),
    'worker_failed_offline': ('ERROR', 'Нет соединения с интернетом'),
    'worker_failed_auth': ('ERROR', 'Не удалось подтвердить вход в TikTok'),
}
_STAGES = {'worker_start', 'worker_skip_lock_busy', 'dispatch_start', 'worker_finish', *_LEGACY_STAGES}


def _detail_name(value: str) -> str:
    # Keep names with spaces, but never let them introduce another log line or field.
    if '=' in value or '://' in value or redact_secrets(value) != value:
        return '<скрыто>'
    return ' '.join(value.split())[:120]


def _write_step(detail_logger, run_id: str, event: str, data: dict) -> None:
    """Keep the original file syntax without dumping arbitrary phase arguments."""
    fields = []
    if event == 'lifecycle':
        stage = data.get('stage')
        if stage not in _STAGES:
            return
        fields.append(f'[lifecycle] {stage}')
        if data.get('profile'):
            fields.append('profile=' + _detail_name(data['profile']))
        for key in ('pid', 'target_count', 'ready_targets', 'dry_run', 'status', 'reason',
                    'success', 'skipped', 'failed', 'duration_seconds'):
            value = data.get(key)
            if key in ('status', 'reason'):
                if not isinstance(value, str) or not re.fullmatch('[a-z_]{1,60}', value):
                    continue
            elif type(value) not in (int, float, bool):
                continue
            fields.append(f'{key}={value}')
    else:
        phase = data['phase']
        if phase.removesuffix('_reopen') not in _PHASES:
            return
        fields.append(f'[phase:{phase}]')
        if event == 'phase_start':
            fields.append('start')
        elif type(data.get('elapsed_ms')) in (int, float):
            fields.append(f"finish {data['elapsed_ms']}ms ok={bool(data.get('ok'))}")
        else:
            return
        if data.get('target'):
            fields.append('target=' + _detail_name(data['target']))
        if data.get('method') in ('list', 'profile'):
            fields.append('method=' + data['method'])
    # Finish records must be readable even if the matching start is on another page.
    detail_logger.info('%s run=%s', ' '.join(fields), run_id[:8])


def _number(fields: dict, key: str) -> str:
    value = fields.get(key, '')
    return value if re.fullmatch(r'[0-9]{1,14}(?:\.[0-9]{1,6})?', value) else '—'


def display_worker_line(line: str) -> str | None:
    """Project old and current process records onto one row per completed step."""
    match = _TECHNICAL.fullmatch(line)
    if not match:
        return line
    return _format_step(match, dict(_FIELD.findall(match[4])))


def _format_step(match: re.Match, fields: dict, *, fallback: bool = False) -> str | None:
    stamp, level, tag, body = match.groups()
    run = fields.get('run', '')
    prefix = f'#{run} · ' if re.fullmatch('[a-f0-9]{8}', run) else ''
    if tag == 'lifecycle':
        stage = body.partition(' ')[0]
        if stage == 'worker_start':
            text = f"Старт процесса · PID {_number(fields, 'pid')} · профиль {_detail_name(fields.get('profile', '—'))}"
        elif stage == 'worker_skip_lock_busy':
            text = 'Пропуск · профиль занят другим процессом'
        elif stage == 'dispatch_start':
            text = f"Готово адресатов · {_number(fields, 'ready_targets')}"
        elif prefix and stage in _STAGES and not fallback:
            return None
        elif stage == 'worker_finish':
            level = {'failed': 'ERROR', 'partial': 'WARNING'}.get(fields.get('status'), level)
            text = f"Запуск завершён · {_number(fields, 'duration_seconds')} с"
            # "успешно" is also a success marker in the journal filter.
            successes = 'успешных' if fields.get('success') == '0' else 'успешно'
            for key, label in (('success', successes), ('skipped', 'пропусков'), ('failed', 'ошибок')):
                if key in fields:
                    text += f' · {label} {_number(fields, key)}'
        else:
            level, text = _LEGACY_STAGES.get(stage, (level, 'Служебное событие процесса'))
    else:
        label = phase_label({'phase': tag[6:], 'method': fields.get('method')})
        target = _detail_name(fields.get('target', ''))
        text = (f'{target} · ' if target else '') + label
        if body.partition(' ')[0] == 'start':
            return f'{stamp} [{level}] {prefix}{text} · начало этапа' if fallback else None
        finish = _FINISH.match(body)
        if not finish:
            return f'{stamp} [{level}] {prefix}Служебное событие этапа'
        text += f' · {finish[1]} мс'
        if finish[2] == 'False':
            text += ' · этап прерван'
            level = 'WARNING'
    return f'{stamp} [{level}] {prefix}{text}'


_RUN_LINE = re.compile(_STAMP + r' \[\w+\] #([0-9a-f]{8}) · (.+)')
_RESULT = re.compile(r'(?:До начала работы · |.+ · [0-9.]+ с · принято \d+ · )')


def worker_page(lines: list[str], *, newest: bool, older: bool, show_starts: bool = True) -> list[str | None]:
    """Keep raw indices stable. Only join records inside the same attempt and step."""
    display = list(lines)
    starts = {}
    stages = {}
    completed = set()

    def reset(run):
        # A legacy phase without an ID cannot cross any process boundary.
        starts.pop('', None)
        starts.pop(run, None)
        stages.pop(run, None)
        completed.discard(run)

    for i, line in enumerate(lines):
        if record := _RUN_LINE.fullmatch(line):
            run, text = record.groups()
            if i and line in (lines[i - 1], display[i - 1]):
                display[i] = None
            elif _RESULT.match(text):
                starts.pop(run, None)
                completed.add(run)
                if run in stages:
                    display[stages.pop(run)] = None
            elif text.startswith('Старт процесса · PID '):
                reset(run)
            continue
        match = _TECHNICAL.fullmatch(line)
        if not match:
            if _START.match(line):
                reset('')
            continue
        tag, body = match[3], match[4]
        fields = dict(_FIELD.findall(body))
        run = fields.get('run', '')
        # A duplicated handler may write the same timestamped record twice.
        # Never combine retries separated by another step, or unscoped lines.
        if i and line == lines[i - 1] and re.fullmatch('[a-f0-9]{8}', run):
            display[i] = None
            continue
        stage = body.partition(' ')[0]
        fallback = False
        if tag == 'lifecycle':
            if stage == 'worker_start':
                reset(run)
            elif run and stage in _LEGACY_STAGES:
                stages[run] = i
                fallback = newest
            elif stage == 'worker_finish':
                # The detailed total immediately precedes worker_finish. It can
                # be on the previous page when this is the first record.
                fallback = run not in completed and (i > 0 or not older)
                starts.pop(run, None)
        elif stage == 'start':
            starts[run] = (i, tag, fields)
            fallback = newest and show_starts
        elif stage == 'finish' and (start := starts.pop(run, None)) and _FINISH.match(body):
            index, phase, previous = start
            # Older workers put the recipient and chat route on start only.
            if phase == tag and all(k not in previous or k not in fields or previous[k] == fields[k]
                                    for k in ('target', 'method')):
                fields = previous | fields
                display[index] = None
        display[i] = _format_step(match, fields, fallback=fallback)
        if i and run and display[i] == lines[i - 1] and _RUN_LINE.fullmatch(lines[i - 1]):
            display[i] = None
    return display


def visible_worker_lines(lines: list[str], limit: int) -> list[str]:
    """Count completed steps, not the extra start records in technical logs."""
    page = worker_page([raw.removeprefix('\ufeff') for raw in lines], newest=True, older=False, show_starts=False)
    return [line for line in page if line and line.strip()][-limit:]


def log_worker_detail(detail_logger, run_id: str, event: str, data: dict) -> None:
    # Select fields explicitly. Never dump a payload, message, receipt ID or exception.
    write = detail_logger.info
    if event in ('lifecycle', 'phase_start', 'phase_timing'):
        _write_step(detail_logger, run_id, event, data)
        return
    elif event == 'run_started':
        mode = 'Проверка без отправки' if data.get('dry_run') else 'Отправка'
        text = f"{mode} · адресатов {data['total_targets']}"
    elif event == 'target_cooldown_bypass' and data.get('preflight'):
        source = 'вход в Windows' if data.get('reason') == 'pc_startup' else 'ручной запуск'
        text = f"Без ожидания интервала · {source} · оставалось {data['seconds_left']} с"
    elif event == 'target_result':
        if data.get('confirmation') == 'server_ack':
            text = 'Подтверждение получено от сервера TikTok'
            transport = {'http': 'HTTP', 'websocket': 'WebSocket'}.get(data.get('transport'))
            if transport:
                text += ' · ' + transport
            if warning := SAVE_WARNINGS.get(data.get('reason')):
                text += ' · ' + warning
                write = detail_logger.warning
        elif data.get('reason') == 'dry_run':
            text = 'Проверка чата завершена · отправка отключена'
        elif data.get('reason') == 'cooldown':
            text = f"Пропуск · до конца интервала {data['seconds_left']} с"
        else:
            reason = data.get('reason') or 'unknown'
            code = reason if re.fullmatch('[a-z_]{1,60}', reason) else 'unknown'
            text = ('Пропуск' if data.get('skipped') else 'Ошибка') + f' · код {code}'
            write = detail_logger.warning if data.get('skipped') else detail_logger.error
    elif event == 'run_stopped' and data.get('completed_at'):
        text = 'До начала работы · ' + ('общая пауза' if data.get('status') == 'paused' else 'остановлено')
    elif event == 'run_finished':
        result = outcome({'event': event, **data})
        write = {'bad': detail_logger.error, 'warn': detail_logger.warning}.get(result['kind'], write)
        # A check deliberately skips sending but completes the chat check.
        checked = data.get('checked_count', 0)
        skipped = max(0, data['skipped_count'] - checked)
        text = f"{result['label']} · {data['duration_seconds']} с · принято {result['confirmed_count']}"
        if checked:
            text += f" · проверено {checked}"
        text += f" · пропусков {skipped} · ошибок {data['failed_count']}"
        reason = data.get('reason')
        if reason and re.fullmatch('[a-z_]{1,60}', reason):
            text += f' · код {reason}'
    elif event == 'notification_result':
        report = data['notification']
        if report.get('reason') in ('disabled', 'not_configured', 'no_recipients'):
            return
        text = ('Не удалось подготовить отчёт Telegram' if report.get('reason') == 'notification_error'
                else f"Отчёт Telegram · доставлено {report.get('sent_count', 0)} · ошибок {report.get('failed_count', 0)}")
        if not report.get('ok'):
            write = detail_logger.warning
    else:
        return
    target = f" · {_detail_name(data['target'])}" if data.get('target') else ''
    write('#%s%s · %s', run_id[:8], target, ' '.join(text.splitlines()))
