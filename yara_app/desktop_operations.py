"""User-initiated desktop actions. Never echo payload fields, names, paths or exceptions."""
from __future__ import annotations

from typing import Any

Operation = tuple[str, str]

# Labels and positive outcomes are fixed text. More specific responses are handled below.
DESKTOP_ACTIONS = {
    'start_all': ('Запуск служб', 'запущены настроенные службы'),
    'restart_all': ('Перезапуск служб', 'настроенные службы перезапущены'),
    'stop_all': ('Общая остановка', 'текущая работа остановлена, расписание сохранено'),
    'start_worker': ('Запуск задания', 'процесс запущен'),
    'stop_worker': ('Остановка отправки', 'задание остановлено'),
    'restart_worker': ('Перезапуск задания', 'процесс перезапущен'),
    'start_telegram': ('Запуск бота Telegram', 'бот запущен'),
    'stop_telegram': ('Остановка бота Telegram', 'бот остановлен'),
    'clear_telegram_lock': ('Снятие блокировки бота', 'блокировка снята'),
    'reset_runtime_flags': ('Сброс паузы и остановки', 'работу можно продолжить'),
    'set_pause': ('Изменение паузы', 'пауза снята'),
    'set_dry_run': ('Режим запуска', 'включена отправка сообщений'),
}

_PROFILE_ACTIONS = {
    'create': ('Создание профиля', 'профиль создан'),
    'set_active': ('Профиль расписания', 'выбор сохранён'),
    'enable': ('Доступ к профилю', 'включён'),
    'disable': ('Доступ к профилю', 'выключен'),
    'toggle': ('Доступ к профилю', 'изменён'),
    'start': DESKTOP_ACTIONS['start_worker'],
    'stop': DESKTOP_ACTIONS['stop_worker'],
    'cancel_queue': ('Отмена ожидания', 'в очереди нет подходящих заявок'),
}

_TARGET_ACTIONS = {
    'add': ('Добавление адресата', 'адресат добавлен'),
    'remove': ('Удаление адресата', 'адресат удалён'),
    'reset_cooldown': ('Сброс интервала отправки', 'интервал сброшен'),
    'set_streak': ('Изменение серии', 'счётчик сохранён'),
    'confirm_visible': ('Проверка отправки вручную', ''),  # Recorded by the profile on success.
}

DESKTOP_OPERATIONS = {
    '/api/schedule': ('Настройка расписания', 'настройки сохранены'),
    '/api/message-pool': ('Общий набор сообщений', 'изменения сохранены'),
    '/api/message-pool/backup': ('Копия сообщений', 'копия создана'),
    '/api/profile-messages': ('Сообщения профиля', 'настройки сохранены'),
    '/api/protection/restore': ('Восстановление профилей', 'данные восстановлены'),
    '/api/telegram/settings': ('Настройка Telegram', 'изменения сохранены'),
    '/api/telegram/check': ('Проверка Telegram', 'бот ответил'),
    '/api/telegram/chats': ('Поиск чатов Telegram', 'чаты найдены'),
    '/api/telegram/test': ('Проверочное уведомление Telegram', 'доставка подтверждена'),
    '/api/updates/check': ('Проверка обновлений', 'доступно обновление'),
    '/api/updates/install': ('Установка обновления', 'перезапустите приложение для завершения'),
    '/api/updates/rollback': ('Возврат предыдущей версии', 'перезапустите приложение для завершения'),
    '/api/worker-queue/cancel': _PROFILE_ACTIONS['cancel_queue'],
    '/api/worker-queue/resume': ('Продолжение очереди', 'обработка заявок возобновлена'),
    '/api/checks/run': ('Диагностика', 'препятствий не найдено'),
    '/api/checks/self-test': ('Самотест запуска', 'проверка пройдена без отправки'),
    '/api/worker-self-test': ('Самотест запуска', 'проверка пройдена без отправки'),
    '/api/export-diagnostics': ('Экспорт диагностики', 'отчёт сохранён'),
    '/api/recover-profiles': ('Восстановление профилей', 'Список восстановлен из копии. Повреждённый файл сохранён'),
    '/api/recover-controls': ('Восстановление настроек', 'Исходный файл сохранён в backups. Включены пауза и проверка без отправки'),
    '/api/project-backup': ('Копия проекта', 'копия создана'),
    '/api/auth-backup': ('Копия входа', 'копия создана'),
    '/api/validate-auth-backup': ('Проверка копии входа', 'проверка пройдена'),
    '/api/delete-backups': ('Удаление копий', 'выбранные копии удалены'),
    '/api/prune-browser-backups': ('Очистка старых копий', 'старые копии удалены'),
    '/api/maintenance': ('Обслуживание приложения', 'все этапы завершены'),
}

_ACTIONS = {'/api/action': DESKTOP_ACTIONS, '/api/profile-action': _PROFILE_ACTIONS, '/api/target-action': _TARGET_ACTIONS}
_CHECK = DESKTOP_OPERATIONS['/api/updates/check']
_INSTALL = DESKTOP_OPERATIONS['/api/updates/install']
_ROLLBACK = DESKTOP_OPERATIONS['/api/updates/rollback']


def desktop_operation(path: str, payload: dict[str, Any]) -> Operation | None:
    if path in _ACTIONS:
        return _ACTIONS[path].get(str(payload.get('action') or '').strip())
    return DESKTOP_OPERATIONS.get(path)


def _outcome(operation: Operation, payload: dict[str, Any], status: int) -> tuple[str, str]:
    if operation in (_CHECK, _INSTALL, _ROLLBACK) and status >= 400:
        # A failed status read may follow a committed replacement. Never infer
        # a rollback or copy arbitrary exceptions into the shared journal.
        if payload.get('restart_required') is True:
            return 'ERROR', 'результат не подтверждён, перезапустите приложение'
        if status == 400 and payload.get('type') == 'UpdateError':
            error = payload.get('error')
            if error == 'Нет связи с GitHub. Проверьте подключение и повторите попытку.':
                return 'ERROR', 'нет связи с GitHub, проверьте подключение'
            if operation == _INSTALL:
                if error == 'Установка не удалась. Прежняя версия восстановлена.':
                    return 'ERROR', 'не удалось обновить приложение, прежняя версия восстановлена'
                if error == 'Установка прервана. Проверьте доступ к папке и выполните откат.':
                    return 'ERROR', 'установка прервана, проверьте доступ к папке и выполните откат'
            if operation == _ROLLBACK and error == 'После обновления исходники изменились. Автоматический откат отменён.':
                return 'ERROR', 'исходники изменились, откат отменён'
    if status >= 500:
        return 'ERROR', 'ошибка выполнения'
    if status == 409 and payload.get('type') == 'StaleWorkerError':
        return 'WARNING', 'запуск изменился, команда отменена'
    if status == 409 and payload.get('type') == 'QueueControlError':
        return 'WARNING', 'действие отменено, проверьте состояние очереди'
    if status == 409 and payload.get('type') == 'WorkerBusyError':
        return 'WARNING', 'сейчас идёт отправка или проверка, повторите действие после её окончания'
    if status == 409:
        return 'WARNING', 'операция сейчас недоступна, обновите данные и повторите попытку'
    if status >= 400:
        return 'ERROR', 'запрос отклонён'
    if payload.get('ok') is False:
        return 'ERROR', 'операция не выполнена'

    value = payload.get('data')
    data = value if isinstance(value, dict) else {}
    if data.get('busy'):
        return 'WARNING', 'изменения не применены, другая операция ещё выполняется'
    if operation == DESKTOP_OPERATIONS['/api/auth-backup']:
        if data.get('included_count') == 0:
            return 'ERROR', 'в копию не попали файлы'
        if data.get('error_count'):
            return 'WARNING', 'копия создана без части файлов, проверьте её перед восстановлением'
    if data.get('ok') is False or data.get('success') is False or data.get('error'):
        return 'ERROR', 'операция завершилась с ошибкой'
    if operation in (DESKTOP_OPERATIONS['/api/profile-messages'], _TARGET_ACTIONS['remove']) and data.get('queue_update_failed'):
        return 'WARNING', 'изменения сохранены, но не удалось обновить очередь'
    if operation == DESKTOP_OPERATIONS['/api/profile-messages']:
        if data.get('source') == 'shared':
            return 'INFO', 'подключён общий набор'
        if data.get('source') == 'personal':
            return 'INFO', 'сохранён личный набор'
    if operation in (DESKTOP_ACTIONS['start_worker'], DESKTOP_ACTIONS['restart_worker'],
                     DESKTOP_ACTIONS['start_telegram']) and not data.get('queued') and data.get('running') is False:
        return 'ERROR', 'процесс не запустился'
    if operation in (DESKTOP_ACTIONS['stop_worker'], DESKTOP_ACTIONS['stop_telegram']) and data.get('running'):
        return 'ERROR', 'процесс ещё работает'
    if operation in (DESKTOP_OPERATIONS['/api/checks/run'], DESKTOP_OPERATIONS['/api/checks/self-test']):
        test = data.get('self_test')
        if isinstance(test, dict) and test.get('ok') is False:
            return 'ERROR', 'самотест не пройден, откройте «Диагностику»'
        if data.get('log_saved') is False:
            return 'WARNING', 'проверка завершена, результат не сохранился в истории'
        if data.get('status') in ('warning', 'error') or data.get('blockers') or data.get('unknown'):
            return 'WARNING', 'есть замечания, откройте «Диагностику»'
    elif operation in (_INSTALL, _ROLLBACK):
        message = data.get('message')
        if data.get('restart_required') is True:
            if operation == _INSTALL:
                if message == 'Перезапустите приложение, чтобы завершить сохранение копии.':
                    return 'WARNING', 'файлы обновлены, перезапустите приложение, чтобы завершить сохранение копии'
                if message == 'Обновление установлено. Перезапустите приложение.':
                    return 'SUCCESS', 'файлы обновлены, перезапустите приложение'
            elif message == 'Прежняя версия восстановлена. Перезапустите приложение.':
                return 'SUCCESS', 'прежняя версия восстановлена, перезапустите приложение'
            return 'WARNING', 'результат не подтверждён, перезапустите приложение'
        return 'WARNING', 'результат не подтверждён, проверьте раздел «Управление»'
    elif operation == _CHECK:
        if data.get('restart_required'):
            return 'WARNING', 'требуется перезапуск приложения'
        if not data.get('install_token'):
            if data.get('message') == 'На GitHub нет более новой версии.':
                return 'INFO', 'новых версий нет'
            return 'WARNING', 'обновление недоступно, проверьте раздел «Управление»'
    elif operation == DESKTOP_OPERATIONS['/api/telegram/chats'] and not value:
        return 'INFO', 'доступных чатов не найдено'
    elif operation == DESKTOP_OPERATIONS['/api/telegram/test']:
        if not data.get('delivered_count'):
            return 'ERROR', 'доставка не подтверждена'
        if data.get('interrupted'):
            reason = 'настройки изменились' if data['interrupted'] == 'settings_changed' else 'нет подтверждения'
            return 'WARNING', f"доставка подтверждена для {data['delivered_count']} из {data['total_count']} чатов, {reason}"
    elif operation == DESKTOP_ACTIONS['set_pause'] and data.get('paused'):
        return 'INFO', 'включена общая пауза'
    elif operation == DESKTOP_ACTIONS['set_dry_run'] and data.get('dry_run'):
        return 'INFO', 'включена проверка без отправки'
    elif operation == DESKTOP_OPERATIONS['/api/schedule']:
        if data.get('state') == 'unknown' or data.get('available') is False or data.get('error'):
            return 'WARNING', 'не удалось проверить состояние расписания'
        if data.get('save_confirmed') is False:
            return 'WARNING', 'Windows не подтвердила выбранные настройки расписания'
        if data.get('installed') is False or data.get('enabled') is False:
            return 'INFO', 'автозапуск выключен'
    elif operation == DESKTOP_OPERATIONS['/api/worker-queue/resume'] and data.get('resumed') is False:
        return 'ERROR', 'очередь не запустилась'
    elif operation in (DESKTOP_OPERATIONS['/api/delete-backups'], DESKTOP_OPERATIONS['/api/prune-browser-backups']):
        removed = data.get('removed_count')
        backups = data.get('auth_backups')
        results = backups.get('removed') if isinstance(backups, dict) else None
        failed = isinstance(results, list) and any(isinstance(item, dict) and item.get('ok') is False for item in results)
        if data.get('skipped_count') or failed:
            return 'WARNING', 'удалена только часть копий' if removed else 'копии не удалены'
        if not removed:
            return 'INFO', 'нет копий для удаления'
    elif operation == _PROFILE_ACTIONS['cancel_queue'] and data.get('removed'):
        return 'INFO', ''  # WorkerQueue already recorded the cancellation.
    elif data.get('queued'):
        return 'INFO', ''  # Queue position is already in the queue journal.
    elif operation == _TARGET_ACTIONS['reset_cooldown'] and not data.get('removed'):
        return 'INFO', 'интервал уже сброшен'
    return 'INFO', operation[1]


def desktop_event(operation: Operation, payload: dict[str, Any], status: int) -> tuple[str, str] | None:
    """Return one safe event, or none when the owning journal already covers it."""
    level, result = _outcome(operation, payload if isinstance(payload, dict) else {'ok': False}, status)
    if result:
        return f'{operation[0]} — {result}.', level
    return None
