"""Local, independent checks. Reading a report never starts or repairs anything."""
from __future__ import annotations

import json
import secrets
import sys
import time

from yara_app.desktop_diagnostics import read_log_tail, summarize_log
from yara_app.fileio import atomic_write_text, file_lock, read_json, read_text
from yara_app.journal_writer import LOG_NAME, WORKER_STDOUT_NAME
from yara_app.log_events import diagnostic_worker_lines, visible_worker_lines
from yara_app.profile_settings import RECOVERY_NOTICE, effective_messages, messages_revision, profile_record
from yara_app.redaction import redact_value
from yara_app.run_activity import display_run
from yara_app.run_results import PREVIOUS_UNCONFIRMED, RUN_UNREADABLE, SAVE_WARNINGS
from yara_app.scheduler import schedule_enabled
from yara_app.telegram_errors import polling_issue
from yara_app.worker_queue import LONG_RUN_SECONDS, QueueAccessChanged, targets_fingerprint


def _attempt_details(run, view):
    """Keep only fixed descriptions and counts. Never export recipient names or text."""
    if run.get('reason') == 'run_unreadable':
        return RUN_UNREADABLE
    code = view.get('code')
    confirmed = view.get('confirmed_count', 0)
    total = run.get('total_targets', 0)
    summary = run.get('summary') or {}
    reasons = {str(item.get('reason') or '') for item in summary.get('results', [])}
    reasons.add(str(run.get('reason') or ''))
    parts = []
    if confirmed:
        parts.append(f'TikTok принял: {confirmed} из {total}.' if total >= confirmed else f'TikTok принял: {confirmed}.')
    if 'stop_requested' in reasons:
        parts.append('Запуск остановлен пользователем.')
    elif 'paused' in reasons:
        parts.append('Во время запуска была включена общая пауза.')
    if 'send_rejected' in reasons:
        parts.append('TikTok отклонил сообщение.')
    parts.extend(text for reason, text in SAVE_WARNINGS.items() if reason in reasons)
    if 'inbox_unavailable' in reasons:
        parts.append('Раздел сообщений TikTok был недоступен. Проверьте соединение и повторите позже.')
    if 'auth_check_inconclusive' in reasons:
        parts.append('Не удалось проверить страницу TikTok. Потеря входа не подтверждена.')
    if 'session_unavailable' in reasons:
        parts.append('Windows не открыла сеанс. Данные входа сохранены. Проверьте доступ на этом ПК.')
    if 'offline' in reasons:
        parts.append('Во время запуска не было связи с TikTok.')
    if 'previous_unconfirmed' in reasons:
        parts.append(PREVIOUS_UNCONFIRMED)
    if 'send_not_attempted' in reasons:
        parts.append('Не удалось подготовить сообщение. Проверьте доступность чата.')
    if 'run_incomplete' in reasons:
        parts.append('Процесс не найден, итог запуска не записан.')
    if 'queue_interrupted' in reasons:
        parts.append('Процесс завершился без сохранённого итога.')
    if code == 'unknown' or (code == 'partial' and reasons.intersection({'delivery_unconfirmed', 'send_failed'})):
        parts.append('Перед повтором проверьте чат в TikTok. Завершение процесса не подтверждает доставку.')
    elif code == 'partial':
        if run.get('skipped_count'):
            parts.append(f"Пропусков: {run['skipped_count']}.")
        if run.get('failed_count'):
            parts.append(f"Ошибок: {run['failed_count']}.")
    elif code == 'skipped' and ('dry_run' in reasons or summary.get('dry_run')):
        parts.append('Это была проверка без отправки.')
    if 'no_targets' in reasons:
        parts.append('В профиле не было адресатов. Добавьте адресата в разделе «Профили и очередь».')
    if reasons.intersection({'cooldown', 'recent_guard'}):
        parts.append('На момент запуска ещё не прошла пауза между отправками.')
    if reasons.intersection({'chat_not_ready', 'chat_blocked', 'chat_not_confirmed'}):
        parts.append('Не удалось открыть или подтвердить чат. Проверьте адресата.')
    if reasons.intersection({'auth_failed', 'session_import_required'}):
        parts.append('Во время запуска требовался вход в TikTok. Текущее состояние входа показано отдельно.')
    if 'unhandled_exception' in reasons:
        parts.append('Запуск прервался из-за ошибки. Проверьте технические подробности в журнале.')
    elif 'target_error' in reasons:
        parts.append('Не удалось обработать адресата. Проверьте подробности в журнале.')
    if not parts:
        parts.append('Итог прошлой попытки не определяет готовность к следующей. Подробности есть в журнале.')
    return ' '.join(parts)


def _notification_details(report):
    if not isinstance(report, dict):
        return ''
    if report.get('reason') == 'no_recipients':
        return 'Для отчёта Telegram не было доступных получателей.'
    if report.get('reason') in {'disabled', 'not_configured'}:
        return 'На момент запуска уведомления Telegram были выключены или не настроены.'
    parts = []
    for data, caption in ((report, 'Отчёты Telegram'), (report.get('photos'), 'Фото')):
        if not isinstance(data, dict):
            continue
        sent, failed = data.get('sent_count'), data.get('failed_count')
        if type(sent) is int and type(failed) is int and min(sent, failed) >= 0 and sent + failed:
            parts.append(f'{caption} · доставлено {sent} из {sent + failed}.')
        elif data is report and report.get('ok') is False:
            parts.append('Не удалось доставить отчёт в Telegram.')
    return ' '.join(parts)


def _valid_checks(items):
    return isinstance(items, list) and all(isinstance(item, dict) for item in items)


def _self_test_result(probe, profile_key):
    """Keep process failures separate from incidental warnings in the window."""
    code = probe.get('exit_code')
    child = probe.get('report') or {}
    checks = child.get('checks') or []
    if not _valid_checks(checks):
        raise ValueError('Некорректный отчёт самотеста.')
    result = {'ok': False, 'exit_code': code, 'checks': checks}
    if child.get('profile_key') and child['profile_key'] != profile_key:
        return {**result, 'checks': [], 'reason': 'profile_mismatch',
                'details': 'Проверен другой профиль. Обновите список и повторите самотест.'}
    failures = [item for item in checks if item.get('essential') and
                (item.get('blocking') or item.get('status') == 'unknown')]
    if failures:
        # The child can see different data or dependencies. Label its own failed
        # checks instead of attaching unrelated warnings from the parent report.
        names = ', '.join(str(item.get('title') or 'Компонент') for item in failures)
        return {**result, 'reason': 'required_checks', 'details': f'Проверьте обязательные пункты: {names}.'}
    if probe.get('ok') is True and code in (None, 0):
        return {**result, 'ok': True, 'reason': 'passed', 'details': 'Отдельный процесс завершил безопасную проверку.'}
    error = str(probe.get('error') or '')
    if error.startswith('Starter not found:'):
        reason, details = 'missing_starter', 'Не найден файл scripts/start_worker_once.py. Проверьте комплектность установки.'
    elif error.startswith('Self-test timed out'):
        reason, details = 'timeout', 'Время ожидания отдельного процесса истекло. Повторите самотест.'
    elif code == 0:
        reason, details = 'invalid_output', 'Процесс завершился без читаемого отчёта. Проверьте версию файлов приложения.'
    elif type(code) is int:
        reason, details = 'process_exit', f'Отдельный процесс завершился с кодом {code}. Проверьте установку Python и компонентов.'
    else:
        reason, details = 'launch_error', 'Не удалось запустить отдельный процесс. Проверьте установку Python и права доступа.'
    return {**result, 'reason': reason, 'details': details}


class DiagnosticService:
    def __init__(self, adapter):
        self.adapter = adapter

    def collect(self, profile_key=None, *, include_schedule=True, fresh_schedule=False):
        started = time.perf_counter()
        adapter = self.adapter
        checks = []

        # blocking показывает препятствие для выбранного профиля. essential определяет,
        # какие проверки влияют на код завершения отдельного самотеста запуска.
        def check(key, title, action, function, *, essential=False):
            tick = time.perf_counter()
            try:
                result = function()
            except Exception as exc:
                # Raw exceptions can contain credentials or file contents.
                result = {'status': 'unknown', 'state': 'Не удалось проверить',
                          'details': 'Данные не изменены. Откройте журнал проверки или повторите её.',
                          'error_type': type(exc).__name__}
            checks.append({'key': key, 'title': title, 'action': action, 'essential': essential,
                           'duration_ms': round((time.perf_counter() - tick) * 1000), **result})

        def result(status, state, details, blocking=False):
            return {'status': status, 'state': state, 'details': details, 'blocking': blocking}

        context = {'state': {}, 'profiles': [], 'profile': None}

        def configuration():
            state = read_json(adapter.control_state_path)
            if not isinstance(state, dict):
                return result('error', 'Не читаются настройки', 'Откройте управление. Не удаляйте файлы профилей и ключ.', True)
            context['state'] = state
            raw = read_json(adapter.profiles_path)
            active = str(state.get('active_profile') or '')
            if not isinstance(raw, (dict, list)):
                return result('error', 'Не читается список профилей', 'Восстановите настройки из своей резервной копии.', True)
            profiles = adapter.profiles_from_data(raw, active)
            context['profiles'] = profiles
            context['raw_profiles'] = raw
            selected = str(profile_key or active)
            context['profile'] = next((p for p in profiles if p.key == selected), None)
            if context['profile'] is None:
                return result('error', 'Выберите профиль', 'Добавьте профиль или выберите существующий в списке.', True)
            return result('ok', 'Настройки прочитаны', 'Проверяется выбранный профиль. Профиль расписания не меняется.')

        check('configuration', 'Настройки', 'profiles', configuration, essential=True)
        profile = context['profile']

        def runtime():
            if sys.version_info < (3, 12):  # noqa: UP036 - diagnose unsupported launch environments
                return result('error', 'Старая версия Python', 'Для приложения нужен Python 3.12 или новее. Проверьте инструкцию установки.', True)
            missing = [m['module'] for m in adapter.dependency_report()['modules'] if m['required'] and not m['installed']]
            if missing or not adapter.main_script_path.is_file():
                return result('error', 'Не хватает компонентов',
                              'Не найдены: ' + ', '.join(missing + ([] if adapter.main_script_path.is_file() else ['файл отправки']))
                              + '. Проверьте установку по инструкции. Ничего автоматически не устанавливается.', True)
            return result('ok', 'Компоненты найдены', 'Для проверки запуска отдельного процесса нажмите «Самотест запуска».')

        check('runtime', 'Компоненты приложения', 'services', runtime, essential=True)

        def process():
            state = context['state']
            pid = state.get('last_run_pid')
            running = type(pid) is int and adapter._pid_matches_script(pid, adapter.main_script_path,
                                                                       started_at=state.get('last_run_started_at'))
            if running:
                key = str(state.get('last_run_profile') or state.get('active_profile') or '')
                context['worker_profile'] = key
                label = next((p.label for p in context['profiles'] if p.key == key), key)
                since = state.get('last_run_started_at')
                if isinstance(since, (float, int)) and since > 0 and time.time() - since >= LONG_RUN_SECONDS:
                    return result('warning', 'Отправка длится больше двух часов',
                                  f'Профиль {label} задерживает очередь. Проверьте чат и журнал перед остановкой.')
                return result('ok', 'Отправка выполняется', f'Сейчас работает профиль: {label}. Проверка не останавливает его.')
            return result('info', 'Отправка сейчас не выполняется', 'Ожидание расписания или ручного запуска — обычное состояние.')

        check('process', 'Рабочий процесс', 'services', process)

        from yara_app.profile_keys import ProfileProtection
        legacy = ProfileProtection(adapter.base_dir)
        if legacy.path.exists():
            def legacy_access():
                status = legacy.status()
                if status.get('automatic'):
                    if not status.get('key_available'):
                        return result('error', 'Нет доступа к сеансу на этом ПК',
                                      'Проверьте доступность исходного компьютера и TPM. Сохраните папку приложения.', True)
                    return result('ok', 'Сеансы доступны на этом ПК', 'Привязка сеансов проверена.')
                if not status.get('key_available'):
                    return result('error', 'Нет доступа к прежним профилям',
                                  'Сохраните файл восстановления и откройте раздел «Браузер».', True)
                if status.get('problem_profiles'):
                    return result('warning', 'Не все прежние профили доступны',
                                  'Проверьте нужный профиль в разделе «Браузер».')
                return result('ok', 'Прежние профили доступны', 'Ключ найден.')

            check('legacy_access', 'Доступ к сеансам', 'browser', legacy_access, essential=True)
        if profile is not None:
            key = profile.key

            def recipients():
                if not profile.enabled:
                    return {**result('warning', 'Профиль выключен', 'Включите профиль в его карточке.', True),
                            'reason': 'profile_disabled'}
                if profile.raw.get('duplicate_targets'):
                    return result('error', 'Адресаты повторяются',
                                  'Проверьте имена и ссылки. Уберите повтор перед запуском.', True)
                count = len(profile.raw.get('targets') or [])
                return result('ok', f'Адресатов: {count}', 'Будут использованы адресаты этого профиля.') if count else result(
                    'error', 'Нет адресата', 'Добавьте адресата в разделе «Профили и очередь».', True)

            check('recipients', 'Профиль и адресаты', 'profiles', recipients, essential=True)

            def messages():
                source, values = effective_messages(profile_record(context['raw_profiles'], key),
                                                     lambda: read_text(adapter.message_pool_path))
                context['message_revision'] = messages_revision(source, values)
                if not values:
                    return result('error', 'Нет текста', 'Добавьте хотя бы одно сообщение для этого профиля.', True)
                return result('ok', f'Сообщений: {len(values)}',
                              'Используется личный набор.' if source == 'personal' else 'Используется общий набор. Одного сообщения достаточно.')

            check('messages', 'Текст сообщения', 'messages', messages, essential=True)

            def login():
                browser = adapter.browser_profile_live_status(key)
                if browser.get('protection_error'):
                    return {**result('error', 'Не читается защита профиля',
                                     'Сохраните прежний ключ и файлы восстановления. Проверьте раздел «Браузер».', True),
                            'action': 'browser'}
                if browser.get('manual_login_pending'):
                    return result('warning', 'Вход ещё не завершён', 'Завершите вход в разделе «Браузер». Другие профили могут работать.', True)
                if browser.get('needs_recovery'):
                    return result('error', 'Профиль браузера не читается', 'Откройте «Браузер» и выполните вход заново для этого профиля.', True)
                validation = browser.get('session_validation') or {}
                if browser.get('session_import_required') or validation.get('valid') is False:
                    return result('warning', 'Нужен вход в TikTok', 'Войдите для этого профиля в разделе «Браузер».', True)
                if not browser.get('cookies_exists'):
                    return result('warning', 'Вход не сохранён', 'Войдите в TikTok для этого профиля.', True)
                if int(browser.get('auth_backoff_left') or 0) > 0:
                    return result('warning', 'Пауза после ошибки входа', 'Проверьте вход в разделе «Браузер». Не повторяйте запуск много раз.', True)
                if validation.get('valid') is not True:
                    return result('unknown', 'Вход ещё не проверен', 'Данные браузера есть, но они не доказывают действующий вход. Откройте «Браузер».')
                return {**result('ok', 'Вход проверен ранее',
                                 'Это последняя сохранённая проверка. TikTok сейчас не открывался; действующую сессию она не гарантирует.'),
                        'verified_at': validation.get('checked_at')}

            check('login', 'Вход в TikTok', 'browser', login, essential=True)

            def timing():
                targets = [row['state'] for row in adapter._target_rows(profile, context['state'])]
                if any(t.get('delivery_unconfirmed') for t in targets):
                    return result('warning', 'Предыдущая отправка требует проверки',
                                  'Проверьте чат TikTok и данные адресата перед повторным запуском.', True)
                ready = sum(bool(t.get('ready')) for t in targets)
                if not ready:
                    first = min(targets, key=lambda t: t.get('cooldown_left_s', 0))
                    when = first.get('next_send_at_text') or ''
                    detail = f'Ближайшее время отправки: {when}.' if when else 'Дождитесь окончания паузы.'
                    return {**result('info', 'Действует пауза между отправками',
                                     f'{detail} При обычном запуске раньше этого времени адресаты будут пропущены.'),
                            'reason': 'cooldown', 'next_send_at': first.get('next_send_at'),
                            'next_send_at_text': when}
                return result('ok', f'Готовы по времени: {ready} из {len(targets)}',
                              'Для остальных адресатов действует пауза между отправками.' if ready < len(targets)
                              else 'Ограничений по времени у адресатов нет.')

            if profile.raw.get('targets') and not profile.raw.get('duplicate_targets'):
                check('timing', 'Интервал отправки', 'profiles', timing, essential=True)

            def delivery():
                run = display_run(adapter, adapter.get_current_run_snapshot(key), context.get('worker_profile') == key)
                view = run.get('outcome') or {}
                if not run.get('state_exists') and not run.get('summary_exists') and not run.get('run_id'):
                    return result('info', 'Отправок пока нет', 'Это не ошибка. Диагностика не отправляет тестовое сообщение.')
                if run.get('is_active'):
                    return result('info', 'Итог попытки ещё не записан',
                                  'Состояние настоящего процесса указано в карточке «Рабочий процесс». Незавершённая запись не подтверждает отправку.')
                if view.get('code') in {None, 'idle'}:
                    return {**result('info', 'Итог не удалось прочитать',
                                     'Файл попытки есть, но в нём нет распознаваемого итога. Сверьте журнал и чат перед повтором.'),
                            'outcome': 'unknown'}
                title = view.get('label') or 'Результат не записан'
                if run.get('reason') == 'run_incomplete' and not run.get('run_id'):
                    title = 'Осталась незавершённая запись'
                return {**result('ok' if view.get('kind') == 'ok' else 'info',
                                 title, _attempt_details(run, view)),
                        'outcome': view.get('code'), 'notification': _notification_details(run.get('notification')),
                        'attempt_at': run.get('completed_at') or run.get('updated_at')}

            check('delivery', 'Последняя попытка', 'logs', delivery, essential=True)

        def controls():
            state = context['state']
            if state.get('stop_requested'):
                return {**result('warning', 'Остановка не завершена',
                                 'Пока остановка не завершена, запуск по расписанию будет пропущен. Если это сообщение остаётся, повторите «Остановить всё» на главной.', True),
                        'action': 'overview'}
            if state.get('paused') and state.get('settings_recovered_at'):
                return {**result('warning', 'Настройки запуска сброшены', RECOVERY_NOTICE, True),
                        'action': 'profiles'}
            if state.get('paused'):
                return {**result('warning', 'Включена общая пауза', 'Снимите паузу в разделе «Профили и очередь», когда будете готовы.', True),
                        'action': 'profiles'}
            if state.get('dry_run'):
                return {**result('info', 'Режим проверки', 'Сообщения не отправляются. Режим можно изменить на верхней панели между запусками.', True),
                        'action': 'mode'}
            return result('ok', 'Обычный режим', 'Общая пауза выключена.')

        check('controls', 'Режим работы', 'services', controls, essential=True)

        def queue():
            worker_queue = adapter.worker_queue()
            data = worker_queue.read()
            waiting = len(data['waiting'])
            held = len(data['awaiting_login'])
            if profile:
                # WorkerQueue._validate reads through get_control_state, which creates
                # defaults. Inspect the same prerequisites on our read-only snapshot.
                pending = next((item for item in data['waiting'] + data['awaiting_login']
                                if item['profile'] == profile.key), None)
                if pending:
                    changes = []
                    if pending['dry_run'] != bool(context['state'].get('dry_run')):
                        changes.append('режим запуска')
                    if pending['fingerprint'] != targets_fingerprint(profile):
                        changes.append('адресаты')
                    if context.get('message_revision') and pending.get('message_revision') != context['message_revision']:
                        changes.append('набор сообщений')
                    try:
                        worker_queue.check_grant(pending)
                    except QueueAccessChanged:
                        changes.append('права доступа')
                    if changes:
                        return result('warning', 'Заявка устарела',
                                      'Проверьте изменения: ' + ', '.join(changes)
                                      + '. Отмените старую заявку в очереди и при необходимости создайте новую.', True)
                if any(item['profile'] == profile.key for item in data['awaiting_login']):
                    if adapter.profile_login_confirmed(profile.key):
                        # В режиме проверки можно продолжить проверку. Общая пауза
                        # и проблемы самого профиля запрещают оба типа запуска.
                        state = context['state']
                        blocked = any(c['key'] in {'recipients', 'messages', 'timing', 'login'}
                                      and (c.get('blocking') or c['status'] == 'unknown') for c in checks)
                        if state.get('paused') or state.get('stop_requested') or blocked:
                            return result('info', 'Заявка приостановлена',
                                          'Заявка сохранена. Перед продолжением проверьте замечания выше.')
                        return result('warning', 'Заявку можно продолжить',
                                      'После входа заявка осталась в очереди. Нажмите «Продолжить» у выбранного профиля.')
                    return {**result('warning', 'Заявка ждёт входа',
                                     'Завершите вход для этого профиля, затем продолжите его заявку в очереди.'),
                            'action': 'browser'}
                for position, item in enumerate(data['waiting'], 1):
                    if item['profile'] == profile.key:
                        return result('info', f'Очередь · место {position}',
                                      'Заявка этого профиля уже в очереди. Повторный запуск не требуется.')
            return result('ok', 'Нет ожидающих заявок' if not waiting and not held else f'Ожидают запуска: {waiting} · ждут входа: {held}',
                          'Ожидание входа одного профиля не мешает остальным. Диагностика не запускает очередь.')

        check('queue', 'Очередь', 'profiles', queue, essential=True)

        def schedule():
            data = adapter.get_worker_schedule_status_cached(max_age_seconds=0) if fresh_schedule else adapter.get_worker_schedule_status_cached()
            automatic = schedule_enabled(data)
            if data.get('other_installation'):
                return result('info', 'Расписание другой копии',
                              'Эта папка запускается вручную. Расписание другой установки не изменено.')
            if automatic is None:
                return result('unknown', 'Не удалось проверить', 'Windows не подтвердил состояние задач. Откройте управление расписанием.')
            if not data.get('installed'):
                return result('info', 'Автоматика не включена', 'Можно запускать вручную или включить расписание в управлении.')
            if not automatic:
                return result('warning', 'Задачи выключены', 'Windows не запустит отправку автоматически. Проверьте управление расписанием.')
            if data.get('next_run_stale'):
                return result('warning', 'Время запуска уже прошло', 'Проверьте расписание в управлении. Автоматическое исправление не выполняется.')
            startup_label = 'При входе в Windows' if data.get('at_logon') or not data.get('at_startup') else 'При запуске Windows'
            parts = [startup_label + ': ' + ('включено' if data.get('at_logon') or data.get('at_startup') else 'не включено'),
                     'Повтор по времени: ' + ('включён' if data.get('every_12_hours') else 'не включён')]
            if data.get('next_run_time'):
                parts.append('Следующий запуск: ' + str(data['next_run_time']))
            scheduled = next((p for p in context['profiles'] if p.active), None)
            details = '. '.join(parts) + f'. Профиль расписания: {scheduled.label if scheduled else "не выбран"}.'
            tasks = data.get('tasks') or {}
            disabled = [label for key, label in (('startup', 'Запуск при входе или старте Windows'),
                                                  ('repeat', 'Повтор по времени'))
                        if tasks.get(key, {}).get('installed') and tasks[key].get('enabled') is False]
            if disabled:
                details += ' Отключены в планировщике: ' + ', '.join(disabled) + '.'
            if not scheduled or not scheduled.enabled or disabled:
                if not scheduled or not scheduled.enabled:
                    details += ' Выберите включённый профиль для расписания.'
                return result('warning', 'Проверьте автоматику', details)
            return result('ok', 'Задачи Windows найдены', details + ' Успешный запуск этим ещё не доказан.')

        if include_schedule:
            check('schedule', 'Автозапуск и расписание', 'services', schedule)

        def telegram():
            config = read_json(adapter.telegram_config_path, {})
            if not isinstance(config, dict):
                return result('warning', 'Настройки не читаются', 'Откройте настройки Telegram. Отправка TikTok от этого не зависит.')
            from yara_app.telegram_setup import parse_chat_ids
            token = str(config.get('token') or '').strip()
            configured = bool(token and token != 'PUT_YOUR_TELEGRAM_BOT_TOKEN_HERE'
                              and parse_chat_ids(config.get('allowed_chat_ids', [])))
            if not configured:
                return result('info', 'Не настроен', 'Telegram необязателен. Настроить его можно в управлении.')
            state = context['state']
            pid = state.get('telegram_bot_pid') or adapter._read_pid_file(adapter.telegram_lock_path)
            running = type(pid) is int and adapter._pid_matches_script(pid, adapter.telegram_script_path,
                                                                       started_at=state.get('telegram_bot_started_at'))
            issue = polling_issue(adapter, pid if running else None)
            if issue:
                return result('warning', issue['title'], issue['detail'])
            return result('ok' if running else 'info', 'Управление включено' if running else 'Управление выключено',
                          'Настройки сохранены. Соединение с Telegram не проверялось. Отчёты об отправке могут работать и при выключенном управлении.')

        check('telegram', 'Telegram', 'services', telegram)

        def logs():
            if profile is None:
                return result('info', 'Профиль не выбран', 'Выберите профиль для проверки его журнала.')
            directory = adapter._bot_profile_root(profile.key) / 'logs'
            # Start-up errors can be older than the most recent normal run.
            sources = [(directory / LOG_NAME, 'log'), (directory / WORKER_STDOUT_NAME, 'worker_stdout')]
            existing = [(path, source) for path, source in sources if path.is_file()]
            for path, source in sorted(existing, key=lambda pair: pair[0].stat().st_mtime_ns, reverse=True):
                # Ограничиваем байты до фильтрации, чтобы скрытые строки не вытеснили события.
                limit = 64 * 1024
                lines = read_log_tail(path, lines=limit, byte_limit=limit, strict=True)
                # Legacy workers also wrote technical steps to the summary.
                lines = diagnostic_worker_lines(visible_worker_lines(lines, 100))
                if not lines:
                    continue
                summary = summarize_log(lines)
                errors, warnings = summary['errors'], summary['warnings']
                return {**result('info', f'Ошибок: {errors} · предупреждений: {warnings}',
                                 f'Последних строк в журнале профиля: {len(lines)}. Прошлые ошибки не означают текущий сбой.'),
                        'source': source, 'errors': errors, 'warnings': warnings}
            return result('info', 'Записей пока нет', 'В журналах отправки этого профиля пока нет данных.')

        check('logs', 'Записи о сбоях', 'logs', logs)
        blockers = sum(bool(c.get('blocking')) for c in checks)
        unknown = sum(c['status'] == 'unknown' for c in checks)
        attention = sum(c['status'] in {'error', 'warning'} and not c.get('blocking') for c in checks)
        return redact_value({'kind': 'preview', 'checked_at': time.time(), 'duration_ms': round((time.perf_counter() - started) * 1000),
            'profile_key': profile.key if profile else str(profile_key or ''), 'profile_label': profile.label if profile else '',
            'profiles': [{'key': p.key, 'label': p.label, 'active': p.active} for p in context['profiles']],
            'checks': checks, 'blockers': blockers, 'unknown': unknown, 'warnings': attention,
            'status': 'warning' if blockers or unknown or attention else 'ok',
            'summary': ' '.join(text for text in (
                f'Мешают отправке: {blockers}.' if blockers else '',
                f'Не удалось проверить: {unknown}.' if unknown else '',
                f'Замечаний: {attention}.' if attention else '',
            ) if text) if blockers or unknown or attention else
                       'Текущих препятствий в проверенных данных не найдено.',
            'scope': 'Локальная проверка. Без входа в TikTok, отправок и изменения настроек.'})

    def run(self, profile_key=None, *, self_test=False):
        started = time.perf_counter()
        report = self.collect(profile_key, fresh_schedule=True)
        report.update(kind='self_test' if self_test else 'check', report_id=secrets.token_hex(8))
        if self_test:
            tick = time.perf_counter()
            try:
                probe = self.adapter.worker_starter_self_test(no_browser=True, diagnostic_only=True,
                                                              profile_key=report['profile_key'] or None)
                report['self_test'] = _self_test_result(probe, report['profile_key'])
            except Exception as exc:
                report['self_test'] = {'ok': False, 'reason': 'launch_error', 'error_type': type(exc).__name__,
                                       'details': 'Не удалось выполнить проверку отдельного процесса. Проверьте установку и права доступа.'}
            report['self_test'].update(checked_at=time.time(), duration_ms=round((time.perf_counter() - tick) * 1000))
            if not report['self_test']['ok']:
                report['status'] = 'warning'
                report['summary'] = 'Самотест запуска не пройден. ' + report['self_test']['details']
        report['duration_ms'] = round((time.perf_counter() - started) * 1000)
        report = redact_value(report)
        try:
            path = self.adapter.common_logs_dir / 'diagnostics_history.json'
            with file_lock(path):
                history = self._read_history(path)
                report['log_saved'] = True
                atomic_write_text(path, json.dumps((history + [report])[-20:], ensure_ascii=False, indent=2))
        except Exception as exc:
            report.update(log_saved=False, log_error=type(exc).__name__)
        return report

    @staticmethod
    def _read_history(path):
        data = read_json(path, [])
        if not isinstance(data, list) or any(
            not isinstance(item, dict) or not _valid_checks(item.get('checks'))
            or not isinstance(item.get('self_test', {}), dict)
            or not _valid_checks(item.get('self_test', {}).get('checks', []))
            for item in data
        ):
            raise ValueError('Не удалось прочитать журнал проверок. Файл сохранён.')
        return data

    def history(self):
        data = self._read_history(self.adapter.common_logs_dir / 'diagnostics_history.json')
        return redact_value(data[-20:][::-1])
