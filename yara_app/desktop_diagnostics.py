"""Project validation, runtime dependencies and desktop status reports.

The explicit, read-only self-test lives separately in diagnostic_service.
Each snapshot owns its file cache. Never retain it across refreshes or profiles.
"""
from __future__ import annotations

import importlib.util
import json
import platform
import re
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from yara_app.log_events import LOG_PAGE_BYTES, diagnostic_worker_lines, log_line_details, visible_worker_lines
from yara_app.performance import PHASE_HISTORY_LIMIT
from yara_app.profile_settings import RECOVERY_NOTICE
from yara_app.run_activity import attempt_rows, display_run
from yara_app.scheduler import schedule_enabled
from yara_app.telegram_errors import polling_issue

if TYPE_CHECKING:
    from yara_app.project_adapter import ProjectAdapter
    from yara_app.project_types import ProfileEntry, WorkerStatus


def process_summary(status: WorkerStatus) -> dict[str, Any]:
    """The live and full desktop snapshots expose the same process fields."""
    return {"running": status.running, "pid": status.pid, "started_at": status.started_at, "command": status.command}


def profile_summary(profile: ProfileEntry) -> dict[str, Any]:
    return {
        "key": profile.key,
        "label": profile.label,
        "enabled": profile.enabled,
        "active": profile.active,
        "target_count": profile.raw.get("target_count", 0),
    }


def _desktop_profiles(adapter: ProjectAdapter, profiles: list[ProfileEntry], state: dict[str, Any],
                      targets: dict[str, list] | None) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build the list revision and its cards from the same launch settings."""
    contexts = adapter._desktop_launch_contexts(profiles, state)
    active = adapter.active_message_stats(profiles, state, contexts=contexts)
    summary = {
        "revision": adapter._profile_list_revision(profiles, contexts),
        "total": len(profiles),
        "enabled": sum(1 for profile in profiles if profile.enabled),
        "active": sum(1 for profile in profiles if profile.active),
    }
    if targets is not None:
        cards = []
        for index, profile in enumerate(profiles):
            revision, version = contexts[profile.key]
            messages = (active if profile.key == state.get("active_profile")
                        else adapter._desktop_message_summary(profile, version))
            cards.append({
                "index": index,
                **profile_summary(profile),
                "edit_revision": adapter.profile_edit_revision(profile.key, profile.raw["source"]),
                "launch_revision": revision,
                "messages_ready": bool(messages["count"]),
                "duplicate_targets": profile.raw.get("duplicate_targets", False),
                "supports_enabled": bool(profile.raw.get("supports_enabled")),
                "targets": targets[profile.key],
            })
        summary["items"] = cards
    return summary, active


def desktop_status(adapter: ProjectAdapter, profiles: list[ProfileEntry], state: dict[str, Any],
                   *, targets: dict[str, list] | None = None, telegram_check=None, run_files=None) -> tuple[dict, list]:
    """Build live and full status for one schedule profile using this refresh's readings."""
    key = str(state.get("active_profile") or "").strip() or adapter._active_profile_name() or "default"
    current = next((p for p in profiles if p.key == key), None)
    worker = adapter.worker_status_from_state(state)
    telegram = adapter.telegram_status_from_state(state)
    telegram_ready, telegram_reason = telegram_check or adapter.telegram_bot_ready()
    profile_status, message_pool = _desktop_profiles(adapter, profiles, state, targets)
    logins = {profile.key: adapter.profile_login_confirmed(profile.key) for profile in profiles}
    queue, interruptions = adapter.worker_queue().desktop_snapshot(
        key, profiles=profiles, state=state, worker=worker, logins=logins)
    run = adapter.get_current_run_snapshot(key, interruptions=interruptions, file_checks=run_files)
    if run["is_active"] or run.get("reason") == "queue_interrupted" or not run["run_id"]:
        running = adapter._running_worker_profile(worker) == key
        run = display_run(adapter, run, running)
    return {
        "app": adapter.app_metadata(),
        "queue": adapter._recipient_queue(key, current, state, rows=targets.get(key) if targets else None),
        "worker_queue": queue,
        "base_dir": str(adapter.base_dir),
        "telegram_ready": telegram_ready,
        "telegram_ready_reason": telegram_reason,
        "worker": process_summary(worker),
        "telegram_bot": {
            "issue": polling_issue(adapter, telegram.pid if telegram.running else None),
            **process_summary(telegram),
        },
        "profile_login_confirmed": logins,
        "profiles": profile_status,
        "message_pool": message_pool,
        "message_pool_details": message_pool,  # alias used by UI
        "state": state,
        "run": run,
    }, interruptions


def read_log_tail(path: Path, lines: int = 30, *, byte_limit: int | None = None, strict: bool = False) -> list[str]:
    """Read complete lines from the bounded suffix. A diagnostic check must report I/O errors."""
    if lines <= 0:
        return []
    parts = []
    remaining = lines + 1
    try:
        with path.open('rb') as stream:
            offset = stream.seek(0, 2)
            # One extra byte distinguishes an exact line boundary from a truncated record.
            floor = max(0, offset - (LOG_PAGE_BYTES if byte_limit is None else byte_limit) - 1)
            while offset > floor and remaining > 0:
                size = min(offset - floor, 16384)
                offset -= size
                stream.seek(offset)
                chunk = stream.read(size)
                remaining -= chunk.count(b'\n')
                parts.append(chunk)
    except OSError:
        if strict:
            raise
        return []
    raw = b''.join(reversed(parts))
    if offset:
        raw = raw.partition(b'\n')[2]
    return raw.decode('utf-8', errors='replace').splitlines()[-lines:]


def _valid_json(path: Path, kind: str) -> dict[str, Any]:
    return {
        "path": str(path),
        "exists": True,
        "valid": True,
        "label": "JSON корректен",
        "kind": kind,
        "explanation": "Структура файла корректна. Значения полей проверяются отдельно.",
    }


def _missing_json(path: Path) -> dict:
    return {"path": str(path), "exists": False, "valid": False, "label": "Файл не найден",
            "explanation": "Файл отсутствует."}


def _run_file_check(path: Path, info, readable: bool) -> dict:
    if not readable:
        return {"valid": False, "label": "Данные недоступны",
                "explanation": "Не удалось прочитать данные запуска для этого профиля."}
    return _valid_json(path, "dict") if info else _missing_json(path)


def _read_checked_json(path: Path) -> tuple[Any, dict]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
        return payload, _valid_json(path, type(payload).__name__)
    except FileNotFoundError:
        return None, _missing_json(path)
    except (OSError, ValueError, RecursionError) as exc:
        return None, {
            "path": str(path),
            "exists": True,
            "valid": False,
            "label": "JSON повреждён",
            "error": str(exc),
            "explanation": "Не удалось прочитать файл. Проверьте доступ и восстановите настройки из копии.",
        }


def summarize_log(lines: list[str]) -> dict[str, Any]:
    errors = warnings = successes = 0
    last_error = last_success = None
    latest_result = None
    for line in lines:
        kind, keywords = log_line_details(line)
        if kind == 'error':
            errors += 1
            last_error = line[:120]
            latest_result = 'error'
        elif kind == 'warning':
            warnings += 1
        elif kind == 'success' or re.search(r'\bsuccess(?:_count)?\s*[=:]\s*[1-9]\d*\b|\bsuccessful(?:ly)?\b',
                                             keywords):
            successes += 1
            last_success = line[:120]
            latest_result = 'success'
    return {
        "errors": errors, "warnings": warnings, "successes": successes,
        "last_error": last_error, "last_success": last_success,
        "latest_result": latest_result,
    }


_REQUIRED_MODULES = (
    ("playwright", "Нужен для браузера TikTok и авторизации."),
    ("psutil", "Управляет процессами и очередью без вспышек cmd."),
    ("cryptography", "Шифрует профили и восстанавливает прежний ключ."),
    ("certifi", "Сертификаты для подключения к Telegram."),
)


class ProjectDiagnostics:
    """Diagnostic methods exposed by ProjectAdapter, shared by desktop and Telegram.

    The dependency report is cached per adapter. Full snapshots must instead use a
    fresh DesktopDiagnostics instance so file reads never leak across refreshes.
    """

    def telegram_bot_ready(self) -> tuple[bool, str]:
        return self._telegram_check(self._read_json(self.telegram_config_path, None))[:2]

    def _telegram_check(self, config) -> tuple[bool, str, str]:
        # Only file and token issues belong in installation checks.
        if config is None and not self.telegram_config_path.exists():
            return False, f"Не найден config Telegram: {self.telegram_config_path}", "warning"
        if not isinstance(config, dict):
            return False, f"Некорректный JSON конфига Telegram: {self.telegram_config_path}", "critical"
        token = str(config.get("token") or "").strip()
        if not token or token == "PUT_YOUR_TELEGRAM_BOT_TOKEN_HERE":
            return False, "Не заполнен token в control/telegram_bot_v2.json", "warning"
        from yara_app.telegram_setup import parse_chat_ids
        try:
            if not parse_chat_ids(config.get('allowed_chat_ids', [])):
                return False, 'Не указан ни один разрешённый Telegram ID', ""
        except ValueError as exc:
            return False, str(exc), ""
        return True, "ok", ""

    def validate_project(self) -> dict[str, Any]:
        self.ensure_runtime_files()
        return self._validate_installation(self._telegram_check(self._read_json(self.telegram_config_path, None)))

    def _validate_installation(self, telegram) -> dict[str, Any]:
        # Both callers have already validated profiles and control state under their file locks.
        critical_errors: list[str] = []
        warnings: list[str] = []

        if not self.main_script_path.exists():
            critical_errors.append(f"Не найден основной скрипт: {self.main_script_path}")

        if not self.telegram_script_path.exists():
            warnings.append(f"Не найден скрипт Telegram-бота: {self.telegram_script_path}")

        _, reason, severity = telegram
        if severity:
            (critical_errors if severity == 'critical' else warnings).append(reason)

        return {
            "ok": not critical_errors,
            "critical_errors": critical_errors,
            "warnings": warnings,
        }

    def dependency_report(self) -> dict[str, Any]:
        cached_at, cached_report = self._dependency_report_cache
        if cached_report and time.time() - cached_at < 120:
            return dict(cached_report)

        report = {
            "python": {
                "version": platform.python_version(),
                "executable": sys.executable,
                "platform": platform.platform(),
            },
            "modules": [
                {"module": name, "required": True, "installed": importlib.util.find_spec(name) is not None, "hint": hint}
                for name, hint in _REQUIRED_MODULES
            ],
            "commands": {
                "runtime": "python -m pip install -r requirements.txt && python -m playwright install chromium",
            },
        }
        self._dependency_report_cache = (time.time(), dict(report))
        return report

    def runtime_preflight(self, deps: dict[str, Any] | None = None) -> dict[str, Any]:
        deps = deps or self.dependency_report()
        modules = {item["module"]: item for item in deps["modules"]}
        issues: list[dict[str, Any]] = []

        def add_issue(level: str, title: str, details: str, command: str | None = None) -> None:
            issues.append({"level": level, "title": title, "details": details, "command": command or ""})

        if not self.main_script_path.exists():
            add_issue("critical", "Не найден tiktok_checker.py", f"Основной worker-скрипт отсутствует: {self.main_script_path}")
        if not modules.get("playwright", {}).get("installed"):
            add_issue("critical", "Не установлен playwright", "Worker не сможет открыть TikTok-браузер.", deps["commands"]["runtime"])
        if not self.message_pool_path.exists():
            add_issue("warning", "Нет message_pool.txt", "Будет создан файл по умолчанию, но лучше заполнить его своими сообщениями.")
        if not (self.base_dir / "profiles").exists():
            add_issue("info", "Не найдена папка profiles", "Если профили браузера хранятся отдельно, проверь путь к ним.")
        return {"ok": not any(item["level"] == "critical" for item in issues), "issues": issues}

    tail_file = staticmethod(read_log_tail)

    def app_metadata(self) -> dict[str, Any]:
        build_info = self._read_json(self.base_dir / "BUILD_INFO.json", {})
        # Compatible source updates can leave the shell package on an older version.
        if not isinstance(build_info, dict):
            build_info = {}
        version = build_info.get("version")
        version = version.strip() if isinstance(version, str) else ""
        if not version:
            package = self._read_json(self.base_dir / "package.json", {})
            version = str(package.get("version") or "") if isinstance(package, dict) else ""
        return {
            "name": "TikTok Heart",
            "version": version or "2.3.0",
            "build": build_info.get("build"),
            "notes": build_info.get("notes", []),
        }

    def live_status(self, *, defer_schedule: bool = False) -> dict[str, Any]:
        profiles, _, state = self._profile_snapshot()
        status, _ = desktop_status(self, profiles, state)
        if defer_schedule:
            # Populate the launch picker right away. Later live updates must
            # preserve the detailed profile list from the full diagnostics.
            status["profiles"]["items"] = [profile_summary(profile) for profile in profiles]
        return {
            **status,
            "mode": "live",
            "updated_at": time.time(),
            "browser_profile": self.browser_profile_live_status(status["queue"]["profile_key"]),
            # Startup immediately follows this snapshot with full diagnostics.
            "worker_schedule": ({"state": "pending"} if defer_schedule
                                else self.get_worker_schedule_status_cached(max_age_seconds=180.0)),
        }

    def diagnostics(self) -> dict[str, Any]:
        return DesktopDiagnostics(self).collect()


class DesktopDiagnostics:
    """Gather the desktop report without re-reading settings or logs for its separate views."""

    def __init__(self, adapter: ProjectAdapter):
        self.adapter = adapter
        self._checks: dict[Path, dict[str, Any]] = {}
        self._logs: dict[Path, list[str]] = {}
        self._run_files = {}

    def _tail(self, path: Path) -> list[str]:
        if path not in self._logs:
            if path in (self.adapter.worker_stdout_path, self.adapter.log_path):
                # One physical start and one finish usually form a single visible row.
                self._logs[path] = visible_worker_lines(self.adapter.tail_file(path, lines=400), 200)
            else:
                self._logs[path] = self.adapter.tail_file(path, lines=200)
        return self._logs[path]

    def build_health(
        self,
        worker_running: bool,
        telegram_running: bool,
        telegram_ready: bool,
        message_pool: dict[str, Any],
        profiles: list,
        state: dict[str, Any],
        preflight: dict[str, Any],
        browser_profile: dict[str, Any] | None = None,
        worker_schedule: dict[str, Any] | None = None,
        chrome_profiles: list[dict[str, Any]] | None = None,
        telegram_issue: dict | None = None,
    ) -> dict[str, Any]:
        issues: list[dict[str, Any]] = []
        recommendations: list[str] = []
        signals: list[dict[str, Any]] = []
        first_issue: dict[str, str] = {}

        def add_issue(severity: str, title: str, details: str, recommendation: str | None = None) -> None:
            issues.append({"severity": severity, "title": title, "details": details})
            first_issue.setdefault(severity, title)
            if recommendation and recommendation not in recommendations:
                recommendations.append(recommendation)

        def add_signal(key: str, label: str, state_label: str, severity: str, details: str) -> None:
            signals.append({
                "key": key,
                "label": label,
                "state": state_label,
                "severity": severity,
                "details": details,
            })

        worker_schedule = worker_schedule or {}
        automatic = schedule_enabled(worker_schedule)
        browser_profile = browser_profile or {}

        # Scores are normalized per category. Optional services should not make
        # the app look broken when the core worker/profile path is healthy.
        runtime_score = config_score = content_score = control_score = 100

        session_invalid = bool(browser_profile.get('session_import_required')) or (browser_profile.get('session_validation') or {}).get('valid') is False
        if state.get("stop_requested"):
            add_signal("worker", "Отправка", "Остановка", "warning", "Дождитесь завершения задания.")
        elif state.get("paused") and not worker_running:
            add_signal("worker", "Отправка", "На паузе", "warning", "Новые запуски приостановлены.")
        elif session_invalid and not worker_running:
            add_signal("worker", "Отправка", "Нужен вход", "warning", "Запуски остановлены до подтверждения новой сессии.")
        elif worker_running:
            add_signal("worker", "Отправка", "Запущен", "ok", "Задание выполняется.")
        elif automatic is None or (automatic and worker_schedule.get("next_run_stale")):
            add_signal("worker", "Отправка", "Не запущена", "info", "Проверьте состояние расписания.")
        elif automatic:
            add_signal("worker", "Отправка", "Ожидает", "ok", "Следующий запуск по расписанию.")
        else:
            runtime_score -= 10
            add_signal("worker", "Отправка", "Ручной запуск", "info", "Сейчас нет заданий. Автозапуск выключен.")

        if state.get("paused"):
            runtime_score -= 25
            add_signal("pause", "Пауза", "Включена", "warning", "Отправка приостановлена.")
            if state.get("settings_recovered_at"):
                add_issue("warning", "Настройки запуска сброшены", RECOVERY_NOTICE,
                          "Снять паузу можно в разделе «Профили и очередь».")
            else:
                add_issue("warning", "Включена общая пауза",
                          "Отправка приостановлена для всех профилей.",
                          "Снимите паузу в разделе «Профили и очередь», когда будете готовы.")
        elif state.get("dry_run"):
            runtime_score -= 8
            add_signal("mode", "Режим", "Проверка", "warning", "Сообщения не отправляются.")
            add_issue("warning", "Включена проверка без отправки",
                      "Приложение проверит чат без отправки сообщения.",
                      "Перед отправкой отключите проверочный режим.")
        else:
            add_signal("mode", "Режим", "Отправка", "ok", "Отправка сообщений разрешена.")

        critical_preflight = 0
        warning_preflight = 0
        for item in list(preflight.get("issues") or []):
            lvl = item.get("level", "")
            if lvl == "critical":
                critical_preflight += 1
                config_score -= 35
                add_issue("critical", item.get("title", ""), item.get("details", ""),
                          f"{item.get('title')}: {item.get('details')}")
            elif lvl == "warning":
                warning_preflight += 1
                config_score -= 15
                add_issue("warning", item.get("title", ""), item.get("details", ""))
        if critical_preflight:
            add_signal("environment", "Окружение", "Блокер", "critical",
                       f"Ошибок при проверке: {critical_preflight}.")
        elif warning_preflight:
            add_signal("environment", "Окружение", "Предупреждение", "warning",
                       f"Предупреждений при проверке: {warning_preflight}.")
        else:
            add_signal("environment", "Окружение", "Готово", "ok", "Зависимости и основные файлы на месте.")

        msg_count = int(message_pool.get("unique_count") or message_pool.get("count") or 0)
        if message_pool.get('missing_profile'):
            add_signal("messages", "Сообщения", "Нет профиля", "info", "Сначала выберите профиль расписания.")
        elif message_pool.get('error'):
            content_score -= 50
            detail = "Не удалось прочитать сообщения профиля. Проверьте набор в разделе «Сообщения»."
            add_signal("messages", "Сообщения", "Нет доступа", "critical", detail)
            add_issue("critical", "Не удалось прочитать сообщения", detail)
        elif msg_count == 0:
            content_score -= 50
            add_signal("messages", "Сообщения", "Пусто", "critical", "У профиля нет сообщений.")
            add_issue("critical", "Нет сообщений для профиля",
                      "Добавьте хотя бы одно сообщение.",
                      "Откройте раздел «Сообщения» и сохраните текст.")
        else:
            source = "Личный набор" if message_pool.get('source') == 'personal' else "Общий набор"
            add_signal("messages", "Сообщения", "Готово", "ok", f"{source} · сообщений {msg_count}.")

        if not profiles:
            content_score -= 30
            add_issue("warning", "Нет профилей",
                      "Для отправки нужен профиль.",
                      "Создайте профиль в разделе «Профили и очередь».")

        if browser_profile:
            backoff = int(browser_profile.get("auth_backoff_left") or 0)
            login_tip = 'В разделе «Браузер» выберите профиль, нажмите «Открыть TikTok» и завершите вход.'
            if browser_profile.get('manual_login_pending'):
                content_score -= 60
                login_tip = 'После входа закройте окно Chrome. В разделе «Браузер» нажмите «Я вошёл — проверить».'
                add_signal('browser', 'Авторизация', 'Ручной вход', 'critical', 'Отправка ждёт подтверждения входа.')
                add_issue('critical', 'Ручной вход не завершён', 'Отправка приостановлена до подтверждения.', login_tip)
            elif session_invalid:
                content_score -= 60
                add_signal('browser', 'Авторизация', 'Нужен вход', 'critical', 'Последняя проверка не подтвердила вход.')
                add_issue('critical', 'Вход в TikTok не подтверждён', 'Войдите в TikTok заново.', login_tip)
            elif browser_profile.get("needs_recovery"):
                content_score -= 60
                add_signal('browser', 'Авторизация', 'Нужен вход', 'critical', 'Не удалось прочитать профиль браузера.')
                add_issue('critical', 'Сохранённый вход недоступен', 'Пройдите ручной вход заново.', login_tip)
            elif not browser_profile.get("exists") or not browser_profile.get("default_profile_exists"):
                content_score -= 35
                add_signal('browser', 'Авторизация', 'Нет профиля', 'warning', 'Нет сохранённого входа.')
                add_issue('warning', 'Вход ещё не выполнен', 'Выберите способ входа в TikTok.', login_tip)
            elif not browser_profile.get("cookies_exists"):
                content_score -= 20
                add_signal('browser', 'Авторизация', 'Нужна проверка', 'warning', 'Данные входа не найдены.')
                add_issue('warning', 'Проверьте вход в TikTok', 'Возможно, потребуется войти заново.', login_tip)
            elif backoff <= 0:
                if (browser_profile.get('session_validation') or {}).get('valid') is True:
                    add_signal('browser', 'Авторизация', 'Проверена ранее', 'ok', 'Последняя проверка входа прошла успешно.')
                else:
                    add_signal('browser', 'Авторизация', 'Не проверена', 'info', 'Результата проверки входа пока нет.')
            if backoff > 0:
                content_score -= 25
                delay = f'Осталось примерно {(backoff + 59) // 60} мин.'
                add_signal('auth_backoff', 'Повторный вход', 'Пауза', 'warning', delay)
                add_issue('warning', 'Пауза перед повторной проверкой входа', delay, login_tip)
            if browser_profile.get("exists") and (
                not browser_profile.get("local_state_exists", True)
                or not browser_profile.get("preferences_exists")
            ):
                add_signal('profile_metadata', 'Файлы профиля', 'Не все найдены', 'info',
                           'Если вход работает, повторять его не нужно.')
        if chrome_profiles is not None and not chrome_profiles:
            add_signal("chrome", "Импорт из Chrome", "Недоступен", "info",
                       "Профили Google Chrome не найдены.")

        if not telegram_ready:
            add_signal("telegram", "Telegram", "Не настроен", "info",
                       "Удалённое управление через Telegram недоступно.")
            add_issue("info", "Telegram не настроен",
                      "Управление через Telegram выключено.",
                      "Если нужно удалённое управление, настройте Telegram в разделе «Управление».")
        elif telegram_issue:
            add_signal("telegram", "Telegram", telegram_issue['title'], "warning", telegram_issue['detail'])
            add_issue("warning", telegram_issue['title'], telegram_issue['detail'])
        elif telegram_running:
            add_signal("telegram", "Telegram", "Запущен", "ok", "Бот работает.")
        else:
            add_signal("telegram", "Telegram", "Готов", "info",
                       "Бот настроен и сейчас выключен.")

        if state.get("stop_requested"):
            control_score -= 30
            add_signal("stop_requested", "Остановка", "Запрошена", "warning",
                       "Ожидаем завершения задания.")
            add_issue("warning", "Запрошена остановка",
                      "Ожидаем завершения задания.",
                      "Дождитесь остановки перед следующим запуском.")

        if worker_schedule and automatic is False:
            control_score -= 15
            details = "Задачи Windows отключены." if worker_schedule.get("installed") else "Расписание не установлено."
            add_signal("schedule", "Автозапуск", "Выключен", "info", details)
            add_issue("info", "Автозапуск выключен", details, "Настроить расписание можно в разделе «Управление».")
        elif worker_schedule and automatic is None:
            control_score -= 15
            details = str(worker_schedule.get("error") or "Нет данных от планировщика Windows.")
            add_signal("schedule", "Автозапуск", "Нет данных", "warning", details)
            add_issue("warning", "Не удалось проверить автозапуск", details)
        elif worker_schedule and worker_schedule.get("installed") and worker_schedule.get("next_run_stale"):
            control_score -= 20
            next_run = worker_schedule.get("next_run_time") or "unknown"
            add_signal(
                "schedule",
                "Автозапуск",
                "Просрочен",
                "warning",
                f"Windows вернул дату запуска в прошлом: {next_run}.",
            )
            add_issue(
                "warning",
                "Расписание просрочено",
                f"Планировщик Windows указал прошедшее время запуска {next_run}.",
                "Откройте «Управление» и нажмите «Сохранить расписание».",
            )
        elif worker_schedule and worker_schedule.get("installed"):
            next_run = worker_schedule.get("next_run_time") or "по расписанию"
            add_signal("schedule", "Автозапуск", "Включён", "ok",
                       f"Следующий запуск: {next_run}.")

        log_summary_worker = summarize_log(diagnostic_worker_lines(self._tail(self.adapter.worker_stdout_path)))
        log_summary_telegram = summarize_log(self._tail(self.adapter.telegram_log_path))
        log_summary_launcher = summarize_log(self._tail(self.adapter.launcher_log_path))
        recent_success = (log_summary_worker.get("last_success") or
                          log_summary_launcher.get("last_success"))
        recent_error   = (log_summary_worker.get("last_error") or
                          log_summary_launcher.get("last_error"))

        if log_summary_worker.get("errors", 0) > 5:
            runtime_score -= 10
            add_signal("logs", "Логи", "Есть ошибки", "warning",
                       f"{log_summary_worker['errors']} ошибок за последние 200 строк.")
            add_issue("warning", "Повторяются ошибки запуска",
                      f"{log_summary_worker['errors']} ошибок за последние 200 строк.")
        elif recent_error and log_summary_worker.get('latest_result') == 'error':
            add_signal("logs", "Логи", "Последняя запись ошибка", "warning", recent_error[-160:])
        elif recent_success:
            add_signal("logs", "Логи", "Есть успех", "ok", recent_success[-160:])
        elif recent_error:
            add_signal("logs", "Логи", "Есть ошибка", "warning", recent_error[-160:])
        else:
            add_signal("logs", "Логи", "Нет данных", "info", "Свежих успешных событий пока нет.")

        scores = {"runtime": runtime_score, "config": config_score, "content": content_score, "control": control_score}
        breakdown = {name: max(0, min(100, score)) for name, score in scores.items()}
        total = round(sum(breakdown.values()) / len(breakdown))
        if "critical" in first_issue:
            total = min(total, 64)
        if total < 65:
            status = "critical"
            label = "Есть блокер"
            summary = first_issue.get("critical", "Нужно проверить критичные сигналы.")
        elif "warning" in first_issue or total < 85:
            status = "warning"
            label = "Нужно внимание"
            summary = first_issue.get("warning", "Есть предупреждения, но блокеров не найдено.")
        else:
            status = "ok"
            label = "Готово к работе"
            summary = "Локальные проверки пройдены. Статус входа основан на последней проверке, без обращения к TikTok."

        return {
            "score": total,
            "status": status,
            "label": label,
            "summary": summary,
            "issues": issues,
            "recommendations": recommendations,
            "signals": signals,
            "recent_success": recent_success,
            "recent_error": recent_error,
            "breakdown": breakdown,
            "log_summary": {
                "worker":   log_summary_worker,
                "telegram": log_summary_telegram,
                "launcher": log_summary_launcher,
            },
        }

    def file_details(self, run: dict[str, Any]) -> list[dict[str, Any]]:
        adapter = self.adapter
        run_history_path = Path(str(run.get("artifacts_dir"))) / "run_history.jsonl"
        entries: list[tuple[str, Path]] = [
            ("main_script",      adapter.main_script_path),
            ("telegram_script",  adapter.telegram_script_path),
            ("message_pool",     adapter.message_pool_path),
            ("control_state",    adapter.control_state_path),
            ("profiles",         adapter.profiles_path),
            ("telegram_config",  adapter.telegram_config_path),
            ("run_state",        Path(str(run.get("run_state_path")))),
            ("run_summary",      Path(str(run.get("run_summary_path")))),
            ("run_history",      run_history_path),
            ("worker_stdout",    adapter.worker_stdout_path),
            ("launcher_log",     adapter.launcher_log_path),
            ("telegram_log",     adapter.telegram_log_path),
            ("log",              adapter.log_path),
        ]
        result = []
        json_kinds = {"control_state", "profiles", "telegram_config", "run_state", "run_summary"}
        for kind, file_path in entries:
            if file_path in self._run_files:
                stat, readable = self._run_files[file_path]
                self._checks[file_path] = _run_file_check(file_path, stat, readable)
            else:
                try:
                    stat = file_path.stat()
                except OSError:
                    stat = None
            exists = stat is not None
            item = {
                "kind":        kind,
                "path":        str(file_path),
                "exists":      exists,
                "size":        stat.st_size if stat else 0,
                "modified_at": stat.st_mtime if stat else None,
            }
            if kind in json_kinds:
                check = self._checks[file_path]
                item.update({
                    "kind": "json",
                    "file_kind": kind,
                    "status": check.get("label"),
                    "meaning": check.get("explanation"),
                    "valid": check.get("valid", False),
                    "json_kind": check.get("kind"),
                })
            else:
                item.update({
                    "status": "OK" if exists else "Файл не найден",
                    "meaning": "Файл доступен для чтения." if exists else "Файл отсутствует в проекте.",
                })
            result.append(item)
        return result

    def collect(self) -> dict[str, Any]:
        adapter = self.adapter
        payload, state = adapter.ensure_runtime_files()
        profiles, archived = adapter._profile_groups(payload, str(state["active_profile"]))
        self._checks[adapter.profiles_path] = _valid_json(adapter.profiles_path, type(payload).__name__)
        self._checks[adapter.control_state_path] = _valid_json(adapter.control_state_path, "dict")
        config, self._checks[adapter.telegram_config_path] = _read_checked_json(adapter.telegram_config_path)
        telegram = adapter._telegram_check(config)
        validation = adapter._validate_installation(telegram)
        targets = {p.key: list(adapter._target_rows(p, state)) for p in profiles}
        status, interruptions = desktop_status(
            adapter, profiles, state, targets=targets, telegram_check=telegram[:2], run_files=self._run_files)
        key = status["queue"]["profile_key"]
        run = status["run"]
        # The three panels must see the same tail, even while the worker is appending.
        history_snapshot = adapter.get_run_history_snapshot(key, limit=PHASE_HISTORY_LIMIT, status_limit=40)
        history = history_snapshot['items']
        run_history = history[-40:]
        attempts = attempt_rows(run_history, interruptions, current=run)
        worker_lifecycle = adapter.worker_lifecycle_summary(key, history=history)
        dependencies = adapter.dependency_report()
        preflight = adapter.runtime_preflight(dependencies)
        browser_profile = adapter.browser_profile_summary(key)
        try:
            chrome_profiles = adapter.list_google_chrome_profiles()
        except Exception as exc:  # noqa: BLE001
            chrome_profiles = []
            chrome_profiles_error = str(exc)
        else:
            chrome_profiles_error = ""
        worker_schedule = adapter.get_worker_schedule_status_cached()
        details = self.file_details(run)
        files = {}
        for item in details:
            kind = item.get("file_kind", item["kind"])
            if not kind.startswith("run_"):
                files[kind] = item["exists"]
        files.update({name: path.exists() for name, path in adapter._log_files_in(adapter.active_profile_logs_dir).items() if name not in files})
        health = self.build_health(
            telegram_issue=status["telegram_bot"]["issue"],
            worker_running=status["worker"]["running"],
            telegram_running=status["telegram_bot"]["running"],
            telegram_ready=status["telegram_ready"],
            message_pool=status["message_pool"],
            profiles=profiles,
            state=state,
            preflight=preflight,
            browser_profile=browser_profile,
            worker_schedule=worker_schedule,
            chrome_profiles=chrome_profiles,
        )
        return {
            **status,
            "validation": validation,
            "files": files,
            "locks": {"telegram_lock": adapter._read_pid_file(adapter.telegram_lock_path)},
            "json_checks": [
                self._checks[adapter.control_state_path],
                self._checks[adapter.profiles_path],
                self._checks[adapter.telegram_config_path],
            ],
            "dependencies": dependencies,
            "preflight": preflight,
            "browser_profile": browser_profile,
            "chrome_profiles": {
                "total": len(chrome_profiles),
                "items": chrome_profiles,
                "error": chrome_profiles_error,
            },
            "worker_schedule": worker_schedule,
            "profiles": {
                **status["profiles"],
                "archived": [
                    {
                        "key": item.key,
                        "label": item.label,
                        "edit_revision": adapter.profile_edit_revision(item.key, item.raw["source"]),
                    }
                    for item in archived
                ],
            },
            "run_history": run_history,
            "recent_attempts": [{field: row[field] for field in ('at', 'duration', 'reason', 'outcome', 'total')}
                                for row in attempts[:6]],
            "run_history_state": {key: value for key, value in history_snapshot.items() if key != 'items'},
            "worker_lifecycle": worker_lifecycle,
            "performance": adapter.performance_summary(key, history=history),
            "file_details": details,
            "health": health,
            "health_score": health.get("score", 0),
            "issues": list(health.get("issues") or []),
            "recommendations": list(health.get("recommendations") or []),
            "recent_log": self._tail(adapter.log_path)[-30:],
            "recent_worker_stdout": self._tail(adapter.worker_stdout_path)[-30:],
            "recent_launcher_log": self._tail(adapter.launcher_log_path)[-30:],
            "recent_telegram_log": self._tail(adapter.telegram_log_path)[-30:],
        }
