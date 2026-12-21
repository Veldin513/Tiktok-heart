"""Safe Telegram errors with enough detail to diagnose failed buttons."""
from __future__ import annotations

import json
import os

from yara_app.fileio import atomic_write_text
from yara_app.redaction import redact_secrets

# Only these messages can reach the desktop. Never store server responses,
# chat IDs or bot credentials in the connection indicator.
POLLING_ISSUES = {
    'offline': ('Нет связи с Telegram', 'Бот сам восстановит связь. Команды, накопившиеся за время отключения, не выполнятся.'),
    'service': ('Telegram недоступен', 'Бот повторит подключение автоматически. После восстановления откройте меню заново.'),
    'storage': ('Ошибка записи Telegram', 'Проверьте свободное место и доступ к папке приложения. Бот повторит попытку.'),
    'token': ('Telegram отклонил токен', 'Бот остановлен. Проверьте токен в разделе «Управление» и включите бота заново.'),
    'conflict': ('Конфликт подключения', 'Бот остановлен. Проверьте, не запущен ли другой экземпляр бота, и включите управление снова.'),
}
TERMINAL_ISSUES = {'token', 'conflict'}


def record_polling_issue(adapter, reason: str | None) -> None:
    path = adapter.control_dir / 'telegram_connection.json'
    if reason is None:
        path.unlink(missing_ok=True)
        return
    record = {'pid': os.getpid(), 'reason': reason}
    if reason in TERMINAL_ISSUES:
        record['configured_at'] = adapter.telegram_config_path.stat().st_mtime_ns
    atomic_write_text(path, json.dumps(record))


def polling_issue(adapter, pid: int | None) -> dict | None:
    try:
        record = json.loads((adapter.control_dir / 'telegram_connection.json').read_bytes())
        reason = record.get('reason')
        title, detail = POLLING_ISSUES[reason]
        if pid is not None and record.get('pid') != pid:
            return None
        if reason in TERMINAL_ISSUES:
            if record.get('configured_at') != adapter.telegram_config_path.stat().st_mtime_ns:
                return None
        elif pid is None:
            return None
        return {'title': title, 'detail': detail}
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return None


class TelegramAPIError(RuntimeError):
    def __init__(self, method: str, code: int, description: str):
        self.method = method
        self.code = code
        self.description = redact_secrets(description)[:500]
        super().__init__(f'{method}: HTTP {code}: {self.description}')

    @property
    def unchanged(self) -> bool:
        return self.method == 'editMessageText' and 'message is not modified' in self.description.lower()

    @property
    def expired_callback(self) -> bool:
        return self.method == 'answerCallbackQuery' and self.code == 400 and any(
            item in self.description.lower() for item in ('query is too old', 'query id is invalid', 'query_id_invalid'))

    def user_message(self) -> str:
        if self.code in {401, 404}:
            return 'Telegram не принял токен бота. Проверьте его в настройках приложения.'
        if self.code == 403:
            return 'Бот не может написать в этот чат. Разблокируйте его и нажмите «Начать».'
        if self.code == 429:
            return 'Нажатия приходят слишком часто. Подождите немного и повторите.'
        return 'Telegram не принял запрос. Откройте главное меню и повторите действие.'
