from __future__ import annotations

import hashlib
import importlib.util
import json
import math
import os
import platform
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing, contextmanager, nullcontext, suppress
from dataclasses import dataclass, field
from pathlib import Path
from threading import RLock
from typing import Any
from urllib.parse import urlparse

from yara_app.backups import BackupService
from yara_app.delivery import guard_deadline, read_send_guard, send_guard_seconds
from yara_app.desktop_diagnostics import DesktopDiagnostics, read_log_tail, safe_json_check
from yara_app.fileio import atomic_write_text, file_lock, missing_file, read_json, read_text
from yara_app.journal_writer import append_event, login_action, rotate_if_full
from yara_app.native_login import (
    LOGIN_PENDING,
    browser_lease,
    chrome_profile_running,
    find_google_chrome,
    login_attempt_status,
    mark_google_chrome,
    require_login_attempt,
    uses_google_chrome,
    verify_chrome_session,
)
from yara_app.performance import PerformanceService
from yara_app.processes import run_bounded
from yara_app.profile_settings import (
    effective_messages,
    legacy_profile_mapping,
    message_lines,
    messages_revision,
    profile_handle,
    profile_record,
    recovery_defaults,
    shared_message_lines,
)
from yara_app.restore_transaction import MARKER as RESTORE_MARKER
from yara_app.restore_transaction import RestorePending, RestoreTransaction
from yara_app.run_activity import display_run
from yara_app.run_history import history_revision as run_history_revision
from yara_app.run_history import read_history_tail, run_file_stat
from yara_app.run_results import attempt_reason, is_check_run, outcome
from yara_app.runtime_paths import browser_profile_needs_recovery, extend_env_with_site_packages
from yara_app.scheduler import WorkerScheduleService
from yara_app.telegram_errors import polling_issue
from yara_app.ttbot.models import (
    DUPLICATE_RECIPIENTS,
    InvalidSendTime,
    cooldown_seconds,
    has_duplicate_recipients,
    normalize_display_name,
    parse_cooldown_hours,
    read_last_send,
    read_streak_stats,
    remaining_seconds,
    safe_name_key,
    target_state_keys,
)

_PROFILE_EDIT_LOCK = RLock()
_UNCHECKED_STREAK = object()

try:
    import psutil
except Exception:  # noqa: BLE001
    psutil = None

CONTROL_DIR_NAME = "control"
CONTROL_STATE_NAME = "control_state.json"
PROFILES_NAME = "profiles.json"
MESSAGE_POOL_NAME = "message_pool.txt"
LOG_NAME = "tiktok_bot.log"
WORKER_STDOUT_NAME = "tiktok_worker.out.log"
DEFAULT_MAIN_SCRIPT = "yara_app/tiktok_checker.py"
DEFAULT_TELEGRAM_SCRIPT = "yara_app/telegram_control_bot.py"
LEGACY_MAIN_SCRIPT = "tiktok_checker.py"
LEGACY_TELEGRAM_SCRIPT = "telegram_control_bot.py"
TELEGRAM_CONFIG_NAME = "telegram_bot_v2.json"
LAUNCHER_LOG_NAME = "launcher.log"
TELEGRAM_LOG_NAME = "telegram_control_bot_v2.log"
APP_SHELL_PERF_LOG_NAME = "app_shell_perf.log"
TELEGRAM_LOCK_NAME = "telegram_bot_v2.lock"
COMMON_LOGS_DIR_NAME = "logs"
AUTH_DEBUG_LOG_NAME = "auth_debug.log"
WORKER_SCHEDULE_TASK_NAME = "Yara TikTok Worker"
TIKTOK_AUTH_COOKIE_DOMAINS = (
    "tiktok.com",
    "tiktokv.com",
    "tiktokcdn.com",
    "ttwstatic.com",
    "bytedance.com",
    "bytedance.net",
    "byteoversea.com",
    "bytefcdn-oversea.com",
    "ibytedtos.com",
    "isnssdk.com",
    "musical.ly",
    "pangle.io",
    "snssdk.com",
    "ttlivecdn.com",
    "ttwebview.com",
)
TIKTOK_STORAGE_TOKENS = (
    "tiktok",
    "byteoversea",
    "ibytedtos",
    "musical",
)
CHROMIUM_COMPACT_DIRS = (
    "Cache",
    "Code Cache",
    "Service Worker",
    "Extensions",
    "Local Extension Settings",
    "Extension State",
    "DNR Extension Rules",
    "GPUCache",
    "DawnGraphiteCache",
    "DawnWebGPUCache",
    "ShaderCache",
    "GrShaderCache",
    "Shared Dictionary",
    "OptimizationGuidePredictionModels",
    "component_crx_cache",
    "Crashpad",
)
CHROMIUM_COMPACT_FILES = (
    "History",
    "History-journal",
    "Visited Links",
    "Top Sites",
    "Top Sites-journal",
    "Favicons",
    "Favicons-journal",
    "Media History",
    "Media History-journal",
    "Network Action Predictor",
    "Network Action Predictor-journal",
    "Shortcuts",
    "Shortcuts-journal",
)


@dataclass(slots=True)
class ProfileEntry:
    key: str
    label: str
    enabled: bool = True
    active: bool = False
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class WorkerStatus:
    running: bool
    pid: int | None
    started_at: float | None = None
    command: list[str] | None = None
    queued: bool = False
    queue_position: int | None = None


class DamagedSettings(ValueError):
    def __init__(self, path: Path):
        self.settings_file = 'control' if path.name == 'control_state.json' else 'profiles'
        self.revision = hashlib.sha256(path.read_bytes()).hexdigest()
        super().__init__(f'{path.name} повреждён. Исходный файл сохранён. Проверьте резервные копии.')


class StaleWorkerError(ValueError):
    """The running process no longer matches the one in the desktop dialog."""


class QueueControlError(ValueError):
    """A queue change could not be applied to the displayed jobs."""


class WorkerBusyError(RuntimeError):
    """The operation requires the active send or check to finish first."""

    def __init__(self, message: str = 'Дождитесь окончания отправки или проверки и повторите действие.'):
        super().__init__(message)


class PartialStopError(RuntimeError):
    """The adapter has already recorded a single result for all failed steps."""


class ProjectAdapter:
    """Project runtime adapter for the web shell, worker and Telegram control.

    The adapter intentionally owns all process-management responsibilities so the
    UI does not need to know how worker/Telegram processes are started,
    discovered, or stopped on each platform.
    """

    DEFAULT_MESSAGE_POOL = "❤️\n"
    DEFAULT_COOLDOWN_HOURS = 12

    def __init__(self, base_dir: Path | str | None = None) -> None:
        self.base_dir = self._discover_project_root(base_dir)
        self.control_dir = self.base_dir / CONTROL_DIR_NAME
        self.control_state_path = self.control_dir / CONTROL_STATE_NAME
        self.profiles_path = self.control_dir / PROFILES_NAME
        self.message_pool_path = self.base_dir / MESSAGE_POOL_NAME
        self.main_script_path = self._runtime_script_path(DEFAULT_MAIN_SCRIPT, LEGACY_MAIN_SCRIPT)
        self.telegram_script_path = self._runtime_script_path(DEFAULT_TELEGRAM_SCRIPT, LEGACY_TELEGRAM_SCRIPT)
        self.telegram_config_path = self.control_dir / TELEGRAM_CONFIG_NAME
        self.telegram_lock_path = self.control_dir / TELEGRAM_LOCK_NAME
        self.common_logs_dir = self.base_dir / COMMON_LOGS_DIR_NAME
        self.windows_scripts_dir = self.base_dir / "scripts" / "windows"
        self.worker_schedule_register_script_path = self._helper_script_path("register_worker_schedule.ps1")
        self.worker_schedule_unregister_script_path = self._helper_script_path("unregister_worker_schedule.ps1")
        self._last_run_display = None
        self._dir_size_cache: dict[str, tuple[int, float, int]] = {}
        self._chrome_profiles_cache: tuple[float, list[dict[str, Any]]] = (0.0, [])
        self._dependency_report_cache: tuple[float, dict[str, Any]] = (0.0, {})
        self._shared_message_count: tuple[tuple[int, int, int], int] | None = None
        self.backups = BackupService(self)
        self.performance_reports = PerformanceService(self)
        self.scheduler = WorkerScheduleService(self, task_name=WORKER_SCHEDULE_TASK_NAME)
        self.control_dir.mkdir(parents=True, exist_ok=True)
        self.common_logs_dir.mkdir(parents=True, exist_ok=True)
        self.restore_notice = self.recover_interrupted_restore()
        self._refresh_runtime_paths()

    def recover_interrupted_restore(self) -> str:
        # Run before even reading the active profile. A global restore may
        # have temporarily moved the control files out of the installation.
        marker = self.control_dir / RESTORE_MARKER
        if not marker.exists():
            return ''
        try:
            with file_lock(self.control_dir / 'worker_launch'):
                if not marker.exists():
                    return ''
                transaction = RestoreTransaction.load(self.base_dir)
                profile = self._bot_profile_root(transaction.profile)
                browser = profile / 'browser'
                if browser.resolve() != browser or (browser / LOGIN_PENDING).exists():
                    raise RestorePending('Завершите вход в отдельном Chrome и перезапустите приложение.')
                committed = transaction.data['phase'] == 'committed'
                with browser_lease(browser, recovering=True), file_lock(self.control_dir / 'auth_backup'):
                    if chrome_profile_running(browser / 'user_data'):
                        raise RestorePending('Закройте отдельный Chrome и перезапустите приложение.')
                    transaction.recover(self.backups.classify_auth_backup_member)
                result = ('Восстановление из копии завершено.' if committed else
                          'Восстановление из копии прервалось. Возвращены исходные файлы.')
                notice = f'Профиль «{transaction.profile}». {result}'
                append_event(profile / 'logs/auth_debug.log', notice, 'INFO' if committed else 'WARNING')
                return notice
        except Exception as exc:
            message = (str(exc) if isinstance(exc, RestorePending) else
                       'Восстановление профиля не завершено. Закройте отдельный Chrome и повторите запуск. '
                       'Сохраните папки backups, profiles и control.')
            append_event(self.common_logs_dir / 'launcher.log', message, 'ERROR')
            raise RestorePending(message) from exc

    def _helper_script_path(self, name: str) -> Path:
        primary = self.windows_scripts_dir / name
        if primary.exists():
            return primary
        return self.base_dir / name

    def _runtime_script_path(self, primary_name: str, legacy_name: str) -> Path:
        primary = self.base_dir / primary_name
        if primary.exists():
            return primary
        legacy = self.base_dir / legacy_name
        if legacy.exists():
            return legacy
        return primary

    @staticmethod
    def _discover_project_root(base_dir: Path | str | None) -> Path:
        if base_dir is not None:
            return Path(base_dir).resolve()

        current = Path(__file__).resolve().parent
        candidates = [current, *current.parents]
        markers = (DEFAULT_MAIN_SCRIPT, LEGACY_MAIN_SCRIPT, CONTROL_DIR_NAME, MESSAGE_POOL_NAME)
        for candidate in candidates:
            score = sum((candidate / marker).exists() for marker in markers)
            if score >= 2:
                return candidate
        return current

    def _read_active_profile_name_quick(self) -> str:
        state = self._read_json(self.control_state_path, {})
        if isinstance(state, dict):
            active_name = str(state.get("active_profile") or "").strip()
            if active_name:
                return active_name
        profiles = self._read_json(self.profiles_path, {})
        if isinstance(profiles, dict) and profiles:
            return str(next(iter(profiles.keys())))
        return "default"

    def _profile_logs_dir(self, profile_name: str | None = None) -> Path:
        profile_key = str(profile_name or self._read_active_profile_name_quick() or "default")
        from yara_app.paths import profile_directory
        path = profile_directory(self.base_dir, profile_key) / 'logs'
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _refresh_runtime_paths(self, profile_name: str | None = None) -> None:
        profile_key = str(profile_name or self._read_active_profile_name_quick() or "default")
        self.active_profile_logs_dir = self._profile_logs_dir(profile_key)
        self.log_path = self.active_profile_logs_dir / LOG_NAME
        self.auth_debug_log_path = self.active_profile_logs_dir / AUTH_DEBUG_LOG_NAME
        self.worker_stdout_path = self.active_profile_logs_dir / WORKER_STDOUT_NAME
        self.launcher_log_path = self.common_logs_dir / LAUNCHER_LOG_NAME
        self.telegram_log_path = self.common_logs_dir / TELEGRAM_LOG_NAME
        self.app_shell_perf_log_path = self.common_logs_dir / APP_SHELL_PERF_LOG_NAME

    def _append_file_contents(self, src: Path, dst: Path) -> None:
        dst.parent.mkdir(parents=True, exist_ok=True)
        payload = src.read_text(encoding="utf-8", errors="replace")
        if not payload:
            with suppress(Exception):
                src.unlink()
            return
        prefix = ""
        if dst.exists() and dst.stat().st_size > 0:
            prefix = "\n"
        with dst.open("a", encoding="utf-8") as handle:
            handle.write(prefix + payload)
        with suppress(Exception):
            src.unlink()

    def _migrate_legacy_log_files(self) -> None:
        mapping = {
            self.base_dir / LOG_NAME: self.log_path,
            self.base_dir / WORKER_STDOUT_NAME: self.worker_stdout_path,
            self.base_dir / LAUNCHER_LOG_NAME: self.launcher_log_path,
            self.base_dir / TELEGRAM_LOG_NAME: self.telegram_log_path,
        }
        for src, dst in mapping.items():
            if not src.exists() or src.resolve() == dst.resolve():
                continue
            try:
                if not dst.exists():
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    src.replace(dst)
                elif src.stat().st_size > 0:
                    self._append_file_contents(src, dst)
                else:
                    src.unlink()
            except Exception:
                continue

    def get_active_profile_logs_dir(self) -> Path:
        self._refresh_runtime_paths()
        return self.active_profile_logs_dir

    def get_common_logs_dir(self) -> Path:
        self.common_logs_dir.mkdir(parents=True, exist_ok=True)
        return self.common_logs_dir

    def _default_state(self, first_profile: str) -> dict[str, Any]:
        return {
            "active_profile": first_profile,
            "cooldown_hours": self.DEFAULT_COOLDOWN_HOURS,
            "dry_run": False,
            "paused": False,
            "stop_requested": False,
            "last_run_pid": None,
            "last_run_started_at": None,
            "telegram_bot_pid": None,
            "telegram_bot_started_at": None,
        }

    def _read_json(self, path: Path, default: Any) -> Any:
        try:
            return read_json(path, default)
        except (json.JSONDecodeError, UnicodeError):
            return default

    def _write_json(self, path: Path, payload: Any) -> None:
        atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2))

    def _preserve_damaged_file(self, path: Path, revision: str) -> None:
        changed = 'Настройки изменились. Обновите данные перед восстановлением.'
        if not revision or not path.is_file() or path.is_symlink():
            raise ValueError(changed)
        raw = path.read_bytes()
        valid_type = (dict, list) if path == self.profiles_path else dict
        if hashlib.sha256(raw).hexdigest() != revision or isinstance(self._read_json(path, None), valid_type):
            raise ValueError(changed)
        folder = self.base_dir / 'backups'
        folder.mkdir(exist_ok=True)
        if folder.resolve() != self.base_dir.resolve() / 'backups':
            raise ValueError('Проверьте папку резервных копий. Настройки не изменены.')
        copy = folder / f'{path.stem}_damaged_{time.time_ns()}.json'
        with copy.open('xb') as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        if path.read_bytes() != raw:
            raise ValueError(changed)

    def _check_recovered_owners(self, profiles: dict) -> None:
        # A creator ID can automatically grant a profile on a later invitation.
        # Preserve that link only if the current config still confirms it.
        from yara_app.telegram_setup import parse_chat_ids

        config = self._read_json(self.telegram_config_path, {})
        if not isinstance(config, dict):
            config = {}
        owners = config.get('profile_owners')
        try:
            allowed = set(parse_chat_ids(config.get('allowed_chat_ids', [])))
        except ValueError:
            allowed = set()
        for key, record in profiles.items():
            if not isinstance(record, dict) or 'telegram_owner_id' not in record:
                continue
            creator = record['telegram_owner_id']
            try:
                assigned = parse_chat_ids(owners.get(key, [])) if isinstance(owners, dict) else []
            except ValueError:
                assigned = []
            if type(creator) is not int or creator not in allowed or creator not in assigned:
                del record['telegram_owner_id']

    def recover_damaged_settings(self, revision: str, *, profile_copy: str | None = None) -> None:
        """A damaged list can only be replaced from an explicit local copy. Always pause before publishing it."""
        recovered = None
        if profile_copy is not None:
            with file_lock(self.control_dir / 'auth_backup'):
                recovered = self.backups.read_profile_copy(profile_copy)
        access_lock = file_lock(self.telegram_config_path) if recovered is not None else nullcontext()
        with access_lock, file_lock(self.control_dir / 'worker_launch'):
            self.recover_interrupted_restore()
            with file_lock(self.profiles_path), file_lock(self.control_state_path):
                if recovered is None:
                    profiles = self._read_json(self.profiles_path, None)
                    if isinstance(profiles, list):
                        profiles = legacy_profile_mapping(profiles)
                    if not isinstance(profiles, dict):
                        raise ValueError('Сначала восстановите список профилей из резервной копии.')
                    self._preserve_damaged_file(self.control_state_path, revision)
                    state = self._default_state(next(iter(profiles), 'default'))
                else:
                    profiles = legacy_profile_mapping(recovered) if isinstance(recovered, list) else recovered
                    self._check_recovered_owners(profiles)
                    self._preserve_damaged_file(self.profiles_path, revision)
                    state = self._read_json(self.control_state_path, None)
                    if state is None and missing_file(self.control_state_path):
                        state = self._default_state('default')
                    if not isinstance(state, dict):
                        # A damaged control file will keep launches blocked until separately repaired.
                        self._write_json(self.profiles_path, recovered)
                        return
                    if state.get('active_profile') not in profiles:
                        state['active_profile'] = next(iter(profiles))
                state.update(paused=True, dry_run=True, settings_recovered_at=time.time())
                self._write_json(self.control_state_path, state)
                if recovered is not None:
                    self._write_json(self.profiles_path, recovered)

    def ensure_runtime_files(self) -> None:
        self.control_dir.mkdir(parents=True, exist_ok=True)
        self.common_logs_dir.mkdir(parents=True, exist_ok=True)

        with file_lock(self.profiles_path):
            profiles = self._read_json(self.profiles_path, None)
            if not isinstance(profiles, (dict, list)):
                if not missing_file(self.profiles_path):
                    raise DamagedSettings(self.profiles_path)
                profiles = {"default": []}
                self._write_json(self.profiles_path, profiles)
        first_profile = next(iter(profiles), 'default') if isinstance(profiles, dict) else 'default'
        with file_lock(self.control_state_path):
            state = self._read_json(self.control_state_path, None)
            defaults = self._default_state(first_profile)
            if not isinstance(state, dict):
                if not missing_file(self.control_state_path):
                    raise DamagedSettings(self.control_state_path)
                state = {}
            if not state.get('active_profile') or any(key not in state for key in defaults):
                merged = {**defaults, **state}
                if not state.get('active_profile'):
                    merged.update(recovery_defaults(profiles))
                if merged != state:
                    self._write_json(self.control_state_path, merged)

        if missing_file(self.message_pool_path):
            with file_lock(self.message_pool_path):
                if missing_file(self.message_pool_path):
                    atomic_write_text(self.message_pool_path, self.DEFAULT_MESSAGE_POOL)

        self._refresh_runtime_paths()
        self._migrate_legacy_log_files()
        for path in self.log_files().values():
            if not path.exists():
                path.parent.mkdir(parents=True, exist_ok=True)
                with suppress(FileExistsError), path.open('x', encoding='utf-8'):
                    pass

    def log_files(self, profile_key: str | None = None) -> dict[str, Path]:
        # A manual launch may belong to a different profile. Never switch the
        # adapter's shared runtime paths while another request reads the logs.
        if profile_key is not None and not any(p.key == profile_key for p in self.get_profiles()):
            raise ValueError("Профиль для просмотра журнала не найден.")
        directory = self._profile_logs_dir(profile_key)
        return {
            "log": directory / LOG_NAME,
            "auth_debug": directory / AUTH_DEBUG_LOG_NAME,
            "worker_stdout": directory / WORKER_STDOUT_NAME,
            "launcher_log": self.launcher_log_path,
            "installation": self.common_logs_dir / "install.log",
            "telegram_log": self.telegram_log_path,
            "app_shell_perf": self.app_shell_perf_log_path,
            "worker_scheduler": self.common_logs_dir / "worker_scheduler.log",
            "worker_queue": self.common_logs_dir / "worker_queue.log",
        }

    def app_shell_performance_summary(self) -> dict[str, Any]:
        return self.performance_reports.app_shell_summary()

    def worker_phase_summary(self, profile_key: str | None = None) -> dict[str, Any]:
        return self.performance_reports.worker_phase_summary(profile_key)

    def performance_summary(self, profile_key: str | None = None) -> dict[str, Any]:
        return self.performance_reports.summary(profile_key)

    def validate_project(self) -> dict[str, Any]:
        self.ensure_runtime_files()
        critical_errors: list[str] = []
        warnings: list[str] = []

        if not self.main_script_path.exists():
            critical_errors.append(f"Не найден основной скрипт: {self.main_script_path}")

        if not self.telegram_script_path.exists():
            warnings.append(f"Не найден скрипт Telegram-бота: {self.telegram_script_path}")

        profiles_raw = self._read_json(self.profiles_path, None)
        if not isinstance(profiles_raw, (dict, list)):
            critical_errors.append(f"Некорректный profiles.json: {self.profiles_path}")

        state_raw = self._read_json(self.control_state_path, None)
        if not isinstance(state_raw, dict):
            critical_errors.append(f"Некорректный control_state.json: {self.control_state_path}")

        if self.telegram_config_path.exists():
            config = self._read_json(self.telegram_config_path, None)
            if not isinstance(config, dict):
                critical_errors.append(f"Некорректный JSON конфига Telegram: {self.telegram_config_path}")
            else:
                token = str(config.get("token") or "").strip()
                if not token or token == "PUT_YOUR_TELEGRAM_BOT_TOKEN_HERE":
                    warnings.append("Не заполнен token в control/telegram_bot_v2.json")
        else:
            warnings.append("Не найден control/telegram_bot_v2.json")

        return {
            "ok": not critical_errors,
            "critical_errors": critical_errors,
            "warnings": warnings,
        }

    def telegram_bot_ready(self) -> tuple[bool, str]:
        if not self.telegram_config_path.exists():
            return False, f"Не найден config Telegram: {self.telegram_config_path}"
        config = self._read_json(self.telegram_config_path, None)
        if not isinstance(config, dict):
            return False, f"Некорректный JSON конфига Telegram: {self.telegram_config_path}"
        token = str(config.get("token") or "").strip()
        if not token or token == "PUT_YOUR_TELEGRAM_BOT_TOKEN_HERE":
            return False, "Не заполнен token в control/telegram_bot_v2.json"
        from yara_app.telegram_setup import parse_chat_ids
        try:
            if not parse_chat_ids(config.get('allowed_chat_ids', [])):
                return False, 'Не указан ни один разрешённый Telegram ID'
        except ValueError as exc:
            return False, str(exc)
        return True, "ok"

    def get_control_state(self) -> dict[str, Any]:
        self.ensure_runtime_files()
        state = self._read_json(self.control_state_path, None)
        if not isinstance(state, dict):
            raise ValueError('Не удалось прочитать настройки запуска. Проверьте доступ к файлу.')
        profiles = self._read_json(self.profiles_path, {})
        first_profile = next(iter(profiles.keys()), "default") if isinstance(profiles, dict) and profiles else "default"
        for key, value in self._default_state(first_profile).items():
            state.setdefault(key, value)
        return state

    def update_control_state(self, patch: dict[str, Any]) -> dict[str, Any]:
        self.ensure_runtime_files()
        with file_lock(self.control_state_path):
            state = self._read_json(self.control_state_path, None)
            if not isinstance(state, dict):
                raise ValueError('Не удалось прочитать состояние; изменения не записаны.')
            # Даже после возврата к прежнему профилю старый таймер уже не актуален.
            if 'active_profile' in patch and patch['active_profile'] != state.get('active_profile'):
                state['schedule_cancelled_at'] = time.time_ns()
            state.update(patch)
            if patch.get('paused') is False:
                state.pop('settings_recovered_at', None)
            self._write_json(self.control_state_path, state)
        if "active_profile" in patch:
            self._refresh_runtime_paths(str(state.get("active_profile") or "default"))
            self._migrate_legacy_log_files()
        return state

    def _extract_targets(self, raw: Any) -> list[dict[str, Any]]:
        if isinstance(raw, list):
            return [item for item in raw if isinstance(item, dict)]
        if isinstance(raw, dict) and isinstance(raw.get("targets"), list):
            return [item for item in raw["targets"] if isinstance(item, dict)]
        return []

    def _profiles_from_mapping(self, payload: dict[str, Any], active_name: str) -> list[ProfileEntry]:
        items: list[ProfileEntry] = []
        for index, (key, raw) in enumerate(payload.items()):
            key_text = str(key)
            targets = self._extract_targets(raw)
            label = key_text
            supports_enabled = isinstance(raw, dict) and "enabled" in raw
            enabled = True
            if isinstance(raw, dict):
                label = str(raw.get("name") or key_text)
                if supports_enabled:
                    enabled = bool(raw.get("enabled"))
            items.append(
                ProfileEntry(
                    key=key_text,
                    label=label,
                    enabled=enabled,
                    active=key_text == active_name,
                    raw={
                        "target_count": len(targets),
                        "targets": targets,
                        "duplicate_targets": has_duplicate_recipients(targets),
                        "index": index,
                        "supports_enabled": supports_enabled,
                        "source": raw,
                    },
                )
            )
        return items

    def _profiles_from_sequence(self, payload: list[Any], active_name: str) -> list[ProfileEntry]:
        items = self._profiles_from_mapping(legacy_profile_mapping(payload), active_name)
        for item in items:
            item.raw['supports_enabled'] = True
        return items

    def get_profiles(self) -> list[ProfileEntry]:
        payload = self._read_json(self.profiles_path, {})
        state = self.get_control_state()
        active_name = str(state.get("active_profile") or "")

        if isinstance(payload, dict):
            return self._profiles_from_mapping(payload, active_name)
        if isinstance(payload, list):
            return self._profiles_from_sequence(payload, active_name)
        return []

    def set_active_profile(self, index: int) -> ProfileEntry:
        profiles = self.get_profiles()
        if index < 0 or index >= len(profiles):
            raise IndexError("profile index out of range")
        return self.set_active_profile_key(profiles[index].key)

    def create_profile(self, profile_key: str) -> ProfileEntry:
        key = str(profile_key or '').strip()
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,47}', key) or key.upper() in {
            'CON', 'PRN', 'AUX', 'NUL', *(f'COM{i}' for i in range(10)), *(f'LPT{i}' for i in range(10)),
        }:
            raise ValueError('Название профиля: 1–48 латинских букв, цифр, дефисов или подчёркиваний. Например: main.')
        with _PROFILE_EDIT_LOCK, file_lock(self.profiles_path):
            if self.get_worker_status().running:
                raise WorkerBusyError()
            if any(item.key.casefold() == key.casefold() for item in self.get_profiles()):
                raise ValueError('Профиль с таким названием уже существует.')
            payload = self._read_json(self.profiles_path, {})
            if not isinstance(payload, dict):
                raise ValueError('Создание профиля требует стандартного формата profiles.json: объект профилей.')
            payload[key] = []
            self._write_json(self.profiles_path, payload)
        return next(item for item in self.get_profiles() if item.key == key)

    @staticmethod
    def _check_duplicate_recipient(targets, name, url, *, skip_index=None):
        display = normalize_display_name(name).casefold()
        handle = profile_handle(url)
        for index, target in enumerate(targets):
            if index == skip_index:
                continue
            if (normalize_display_name(target.get('name')).casefold() == display
                    or handle and profile_handle(target.get('url')) == handle):
                raise ValueError('Этот адресат уже добавлен в выбранный профиль.')

    def _recipient_hold_path(self, profile_key, target):
        handle = profile_handle(target.get('url'))
        if not handle:
            return None
        # A display name can change when a recipient is removed and later added again.
        key = hashlib.sha256(handle.encode('utf-8')).hexdigest()
        return self._get_profile_state_dir(profile_key) / 'recipient_holds' / f'{key}.json'

    def _remember_recipient_hold(self, profile_key, target):
        path = self._recipient_hold_path(profile_key, target)
        if path is None:
            return
        name = target.get('name') or target['url']
        state = self.get_target_state(name, profile_key)
        now = time.time()
        if state['delivery_unconfirmed']:
            payload = {'status': 'unconfirmed'}
        elif state['reviewed_pause']:
            payload = {'status': 'reviewed', 'reviewed_at': now, 'until': state['next_send_at']}
        elif (state.get('next_send_at') or 0) > now:
            guard = read_send_guard(self._recipient_guard_path(profile_key, name))
            # Keep the ordinary interval separate from the short duplicate protection.
            payload = {'status': 'sent', 'sent_at': (guard or {}).get('started_at') or state['last_send_at'],
                       'has_guard': bool(guard), 'last_send_at': state['last_send_at']}
        else:
            path.unlink(missing_ok=True)
            return
        atomic_write_text(path, json.dumps(payload))

    def _recipient_guard_path(self, profile_key, name):
        return self._get_profile_state_dir(profile_key) / 'target_send_guards' / (safe_name_key(name) + '.json')

    def _restore_recipient_hold(self, profile_key, target):
        path = self._recipient_hold_path(profile_key, target)
        hold = read_send_guard(path) if path else None
        if not hold:
            return
        name = target['name']
        state = self.get_target_state(name, profile_key)
        if state['delivery_unconfirmed']:
            return
        guard_path = self._recipient_guard_path(profile_key, name)
        now = time.time()
        if hold['status'] == 'sent':
            stamp = hold.get('last_send_at')
            if stamp is not None and not (type(stamp) in (float, int) and 0 <= stamp < 32_503_680_000):
                raise ValueError('Не удалось восстановить время отправки. Проверьте данные адресата.')
            if stamp and stamp > (state['last_send_at'] or 0) and stamp + state['cooldown_total_s'] > now:
                atomic_write_text(self._iter_target_state_paths(name, profile_key)['last_send'][0], str(stamp))
            if not hold.get('has_guard') or state['reviewed_pause']:
                return
            previous = read_send_guard(guard_path)
            if guard_deadline(hold, send_guard_seconds()) <= now or (
                    previous and previous.get('started_at', 0) >= hold['started_at']):
                return
            hold = {'status': 'sent', 'sent_at': hold['started_at']}
        elif hold['status'] == 'reviewed':
            if hold['until'] <= now or state['reviewed_pause'] and state['next_send_at'] >= hold['until']:
                return
        else:
            # The old UI must not be able to clear this reattached recipient.
            hold = {'status': 'unconfirmed', 'review_id': os.urandom(16).hex()}
        atomic_write_text(guard_path, json.dumps(hold))

    def add_target(self, profile_key: str, target_name: str, profile_url: str) -> dict[str, str]:
        name = str(target_name or '').strip()
        value = str(profile_url or '').strip()
        if not normalize_display_name(name) or len(name) > 80 or any(ord(c) < 32 or ord(c) == 127 for c in name):
            raise ValueError('Укажите имя адресата из списка чатов TikTok (до 80 символов).')
        if value.startswith('@'):
            value = 'https://www.tiktok.com/' + value
        url = urlparse(value)
        if url.scheme != 'https' or url.netloc not in ('www.tiktok.com', 'tiktok.com') or not re.fullmatch(r'/@[A-Za-z0-9._]{1,64}/?', url.path):
            raise ValueError('Укажите @username или ссылку вида https://www.tiktok.com/@username.')
        target = {'name': name, 'url': 'https://www.tiktok.com/' + url.path.strip('/')}
        with file_lock(self.control_dir / 'worker_launch'), _PROFILE_EDIT_LOCK, file_lock(self.profiles_path):
            if self.get_worker_status().running:
                raise WorkerBusyError()
            payload = self._read_json(self.profiles_path, {})
            raw = profile_record(payload, profile_key)
            targets = raw.setdefault('targets', [])
            if not isinstance(targets, list) or any(not isinstance(item, dict) for item in targets):
                raise ValueError('Неподдерживаемый формат списка адресатов.')
            self._check_duplicate_recipient(targets, name, target['url'])
            self._restore_recipient_hold(profile_key, target)
            targets.append(target)
            self._write_json(self.profiles_path, payload)
        return target

    def update_target_recipient(self, profile_key: str, target_index: int, profile_url: str,
                                *, expected_name: str, expected_url: str | None = None) -> dict:
        """Replace one recipient, rejecting stale buttons and changes during a run."""
        value = str(profile_url).strip()
        if value.startswith('@'):
            value = 'https://www.tiktok.com/' + value
        parsed = urlparse(value)
        if (parsed.scheme != 'https' or parsed.netloc not in ('www.tiktok.com', 'tiktok.com')
                or not re.fullmatch(r'/@[A-Za-z0-9._]{1,64}/?', parsed.path) or parsed.query or parsed.fragment):
            raise ValueError('Пришлите @username или ссылку https://www.tiktok.com/@username.')
        normalized = 'https://www.tiktok.com/' + parsed.path.strip('/')
        with file_lock(self.control_dir / 'worker_launch'), _PROFILE_EDIT_LOCK, file_lock(self.profiles_path):
            if self.get_worker_status().running:
                raise WorkerBusyError()
            data = self._read_json(self.profiles_path, None)
            targets = profile_record(data, profile_key).get('targets')
            if (not isinstance(targets, list) or target_index < 0 or target_index >= len(targets)
                    or any(not isinstance(item, dict) for item in targets)):
                raise ValueError('Адресат больше не существует. Обновите меню.')
            target = targets[target_index]
            if target.get('name') != expected_name or target.get('url') != expected_url:
                raise ValueError('Адресат уже изменён. Обновите меню и выберите его снова.')
            if profile_handle(target.get('url')) == profile_handle(normalized):
                return dict(target)
            name = parsed.path.strip('/').lstrip('@')
            self._check_duplicate_recipient(targets, name, normalized, skip_index=target_index)
            updated = {**target, 'name': name, 'url': normalized}
            self._remember_recipient_hold(profile_key, target)
            self._restore_recipient_hold(profile_key, updated)
            targets[target_index] = updated
            self._write_json(self.profiles_path, data)
            return updated

    def ensure_telegram_profile(self, user_id: int, username: str, display_name: str = '', *,
                                owned_keys: set[str]) -> ProfileEntry | None:
        if user_id <= 0:
            raise ValueError('Для личного профиля нужен Telegram ID пользователя.')
        nick = re.sub(r'[^A-Za-z0-9_]', '', username).strip('_') or 'user'
        label = f'@{username} · {user_id}' if username else f'{display_name or "Telegram"} · {user_id}'
        key = f'tg_{user_id}_{nick}'[:48]
        with _PROFILE_EDIT_LOCK, file_lock(self.profiles_path):
            data = self._read_json(self.profiles_path, None)
            if not isinstance(data, (dict, list)):
                if not missing_file(self.profiles_path):
                    raise DamagedSettings(self.profiles_path)
                data = {}
            if not isinstance(data, dict):
                raise ValueError('Сначала переведите старый список профилей в формат объекта.')
            existing_key = next((name for name, raw in data.items() if isinstance(raw, dict)
                                 and raw.get('telegram_owner_id') == user_id), None)
            if existing_key:
                # The original creator is not necessarily the current owner.
                if existing_key not in owned_keys:
                    return None
                key = existing_key
                name = f'default · {label}' if key == 'default' else label
                if data[key].get('name') != name:
                    data[key]['name'] = name
                    self._write_json(self.profiles_path, data)
            else:
                # An older list may omit a profile whose browser remains on disk.
                if any(name.casefold() == key.casefold() for name in data) or not missing_file(self._bot_profile_root(key)):
                    return None
                data[key] = {'name': label, 'enabled': True, 'telegram_owner_id': user_id, 'targets': []}
                self._write_json(self.profiles_path, data)
        return next(profile for profile in self.get_profiles() if profile.key == key)

    def bind_telegram_profile(self, profile_key: str, user_id: int, username: str, display_name: str = '') -> list[str]:
        """Attach an existing account to a user; discard only empty duplicate entries."""
        if self.get_worker_status().running:
            raise WorkerBusyError()
        with _PROFILE_EDIT_LOCK, file_lock(self.profiles_path):
            data = self._read_json(self.profiles_path, None)
            if not isinstance(data, dict) or profile_key not in data:
                raise ValueError('Профиль для объединения не найден.')
            target = data[profile_key]
            if isinstance(target, list):
                target = {'name': profile_key, 'enabled': True, 'targets': target}
            if not isinstance(target, dict) or target.get('telegram_owner_id') not in (None, user_id):
                raise ValueError('У этого профиля уже другой владелец.')
            duplicates = [key for key, raw in data.items() if key != profile_key and isinstance(raw, dict)
                          and raw.get('telegram_owner_id') == user_id]
            for key in duplicates:
                browser = self._bot_profile_root(key) / 'browser'
                user_data = browser / 'user_data'
                if (self._extract_targets(data[key]) or self.profile_login_confirmed(key)
                        or (browser / LOGIN_PENDING).exists() or (user_data.exists() and any(user_data.iterdir()))):
                    raise ValueError('Другой личный профиль уже настроен. Автоматическое объединение отменено.')
            nick = '@' + username if username else display_name or 'Telegram'
            data[profile_key] = {**target, 'name': f'{profile_key} · {nick} · {user_id}', 'telegram_owner_id': user_id}
            for key in duplicates:
                del data[key]  # The directories are retained; no cookies/state are moved or deleted.
            self._write_json(self.profiles_path, data)
        if self._active_profile_name() in duplicates:
            self.set_active_profile_key(profile_key)
        return duplicates

    def set_active_profile_key(self, profile_key: str) -> ProfileEntry:
        key = str(profile_key or "").strip()
        with file_lock(self.control_dir / 'worker_launch'):
            if not any(item.key == key for item in self.get_profiles()):
                raise ValueError(f"Unknown profile: {key}")
            self.update_control_state({"active_profile": key})
            return next(item for item in self.get_profiles() if item.key == key)

    def _google_chrome_user_data_dir(self) -> Path:
        local_app_data = os.environ.get("LOCALAPPDATA")
        if not local_app_data:
            raise RuntimeError("LOCALAPPDATA is not set; cannot find Google Chrome profile directory.")
        return Path(local_app_data) / "Google" / "Chrome" / "User Data"

    def list_google_chrome_profiles(self) -> list[dict[str, Any]]:
        cached_at, cached_profiles = self._chrome_profiles_cache
        if cached_profiles and time.time() - cached_at < 60:
            return [dict(item) for item in cached_profiles]

        root = self._google_chrome_user_data_dir()
        if not root.exists():
            return []

        local_state = self._read_json(root / "Local State", {})
        info_cache = {}
        if isinstance(local_state, dict):
            info_cache = local_state.get("profile", {}).get("info_cache", {})
            if not isinstance(info_cache, dict):
                info_cache = {}

        profiles: list[dict[str, Any]] = []
        for child in sorted(root.iterdir(), key=lambda item: (item.name != "Default", item.name.lower())):
            if not child.is_dir():
                continue
            looks_like_profile = (
                child.name == "Default"
                or child.name.lower().startswith("profile ")
                or child.name in info_cache
            )
            if not looks_like_profile or not (child / "Preferences").exists():
                continue
            cache = info_cache.get(child.name, {}) if isinstance(info_cache.get(child.name, {}), dict) else {}
            profile_name = str(cache.get("name") or child.name).strip()
            label = child.name if "@" in profile_name else (profile_name or child.name)
            try:
                mtime = child.stat().st_mtime
            except OSError:
                mtime = None
            profiles.append({
                "id": child.name,
                "label": label,
                "last_modified": mtime,
            })
        self._chrome_profiles_cache = (time.time(), [dict(item) for item in profiles])
        return profiles

    def _bot_profile_root(self, profile_key: str | None = None) -> Path:
        key = str(profile_key or self._active_profile_name() or "default").strip() or "default"
        from yara_app.paths import profile_directory
        return profile_directory(self.base_dir, key)

    def _running_process_pids_by_name(self, process_names: set[str]) -> list[int]:
        names = {name.lower() for name in process_names}
        pids: list[int] = []
        if psutil is not None:
            for proc in psutil.process_iter(["pid", "name"]):
                try:
                    proc_name = str(proc.info.get("name") or "").lower()
                    pid = int(proc.info.get("pid") or 0)
                except Exception:
                    continue
                if proc_name in names and pid > 0:
                    pids.append(pid)
            return sorted(set(pids))

        if os.name == "nt":
            for name in names:
                result = run_bounded(
                    ["tasklist", "/FI", f"IMAGENAME eq {name}", "/FO", "CSV", "/NH"],
                    capture_output=True,
                    check=False,
                    **self._windows_subprocess_kwargs(),
                )
                output = self._decode_process_output(result.stdout or b"")
                for line in output.splitlines():
                    if not line.lower().startswith(f'"{name}"'):
                        continue
                    parts = [part.strip().strip('"') for part in line.split(",")]
                    if len(parts) > 1:
                        with suppress(ValueError):
                            pids.append(int(parts[1]))
        return sorted(set(pids))

    def _copy_existing_file(self, source: Path, destination: Path) -> bool:
        if not source.exists() or not source.is_file():
            return False
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
        return True

    def _copy_existing_dir(self, source: Path, destination: Path) -> bool:
        if not source.exists() or not source.is_dir():
            return False
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(source, destination, dirs_exist_ok=True)
        return True

    def _dir_size_bytes(self, path: Path) -> int:
        if not path.exists():
            return 0
        if path.is_file():
            try:
                return path.stat().st_size
            except OSError:
                return 0
        try:
            stat = path.stat()
            cache_key = str(path.resolve())
            cache_marker = int(stat.st_mtime_ns)
            cached = self._dir_size_cache.get(cache_key)
            now = time.time()
            if cached and cached[0] == cache_marker and now - cached[1] < 15:
                return cached[2]
        except OSError:
            cache_key = ""
            cache_marker = 0
            now = time.time()
        total = 0
        for item in path.rglob("*"):
            try:
                if item.is_file():
                    total += item.stat().st_size
            except OSError:
                continue
        if cache_key:
            self._dir_size_cache[cache_key] = (cache_marker, now, total)
        return total

    def _cookie_keep_clause(self) -> tuple[str, list[str]]:
        parts: list[str] = []
        params: list[str] = []
        for domain in TIKTOK_AUTH_COOKIE_DOMAINS:
            parts.append("(lower(host_key) = ? OR lower(host_key) LIKE ?)")
            params.extend([domain, f"%.{domain}"])
        return " OR ".join(parts), params

    def _filter_tiktok_cookie_db(self, cookies_path: Path) -> dict[str, Any]:
        before = 0
        kept = 0
        con = sqlite3.connect(cookies_path)
        try:
            with suppress(sqlite3.DatabaseError):
                con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            before = int(con.execute("SELECT COUNT(*) FROM cookies").fetchone()[0])
            clause, params = self._cookie_keep_clause()
            kept = int(con.execute(f"SELECT COUNT(*) FROM cookies WHERE {clause}", params).fetchone()[0])
            con.execute(f"DELETE FROM cookies WHERE NOT ({clause})", params)
            con.commit()
            with suppress(sqlite3.DatabaseError):
                con.execute("VACUUM")
        finally:
            con.close()
        for suffix in ("-wal", "-shm"):
            with suppress(Exception):
                Path(str(cookies_path) + suffix).unlink(missing_ok=True)
        return {"before": before, "kept": kept, "path": str(cookies_path)}

    def _copy_filtered_tiktok_cookies(self, source_profile: Path, dest_profile: Path) -> dict[str, Any]:
        source_network = source_profile / "Network"
        source_cookies = source_network / "Cookies"
        if not source_cookies.exists():
            source_network = source_profile
            source_cookies = source_profile / "Cookies"
        if not source_cookies.exists():
            return {"copied": False, "before": 0, "kept": 0, "path": ""}

        dest_network = dest_profile / "Network"
        dest_network.mkdir(parents=True, exist_ok=True)
        dest_cookies = dest_network / "Cookies"
        shutil.copy2(source_cookies, dest_cookies)
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(source_cookies) + suffix)
            if sidecar.exists():
                shutil.copy2(sidecar, Path(str(dest_cookies) + suffix))

        return {"copied": True, **self._filter_tiktok_cookie_db(dest_cookies)}

    def _is_tiktok_storage_name(self, name: str) -> bool:
        normalized = name.lower()
        return any(token in normalized for token in TIKTOK_STORAGE_TOKENS)

    def _copy_tiktok_indexeddb(self, source_profile: Path, dest_profile: Path) -> list[str]:
        copied: list[str] = []
        source_indexeddb = source_profile / "IndexedDB"
        if not source_indexeddb.exists():
            return copied
        dest_indexeddb = dest_profile / "IndexedDB"
        for item in source_indexeddb.iterdir():
            if not self._is_tiktok_storage_name(item.name):
                continue
            target = dest_indexeddb / item.name
            if item.is_dir():
                self._copy_existing_dir(item, target)
            elif item.is_file():
                self._copy_existing_file(item, target)
            copied.append(item.name)
        return copied

    def _copy_tiktok_session_profile(self, source_root: Path, source_profile: Path, user_data_dir: Path) -> dict[str, Any]:
        dest_profile = user_data_dir / "Default"
        dest_profile.mkdir(parents=True, exist_ok=True)

        copied_root_files: list[str] = []
        for file_name in ("Local State", "Last Version", "First Run"):
            if self._copy_existing_file(source_root / file_name, user_data_dir / file_name):
                copied_root_files.append(file_name)

        copied_profile_files: list[str] = []
        for file_name in (
            "Preferences",
            "Secure Preferences",
            "Network Persistent State",
            "TransportSecurity",
            "Trust Tokens",
        ):
            if self._copy_existing_file(source_profile / file_name, dest_profile / file_name):
                copied_profile_files.append(file_name)

        copied_small_dirs: list[str] = []
        for dir_name in ("Local Storage", "Session Storage"):
            if self._copy_existing_dir(source_profile / dir_name, dest_profile / dir_name):
                copied_small_dirs.append(dir_name)

        cookie_result = self._copy_filtered_tiktok_cookies(source_profile, dest_profile)
        copied_indexeddb = self._copy_tiktok_indexeddb(source_profile, dest_profile)
        return {
            "copied_root_files": copied_root_files,
            "copied_profile_files": copied_profile_files,
            "copied_small_dirs": copied_small_dirs,
            "copied_indexeddb": copied_indexeddb,
            "cookies": cookie_result,
        }

    def _validate_staged_chromium_import(
        self,
        user_data_dir: Path,
        *,
        copy_mode: str,
        import_details: dict[str, Any],
    ) -> dict[str, Any]:
        """Check a staged Chrome import before it can replace a live profile."""
        default_dir = user_data_dir / "Default"
        preferences_path = default_dir / "Preferences"
        local_state_path = user_data_dir / "Local State"
        cookie_paths = [default_dir / "Network" / "Cookies", default_dir / "Cookies"]
        cookies_path = next((path for path in cookie_paths if path.is_file()), cookie_paths[0])
        errors: list[str] = []

        if not default_dir.is_dir():
            errors.append("В staged-профиле отсутствует папка Default.")
        if not preferences_path.is_file():
            errors.append("В staged-профиле отсутствуют настройки браузера.")
        if not local_state_path.is_file():
            errors.append("В staged-профиле отсутствует файл Local State.")
        elif browser_profile_needs_recovery(user_data_dir):
            errors.append('Windows не может расшифровать ключ cookies этого профиля. Текущий профиль сохранён без изменений.')

        if cookies_path.is_file():
            with closing(sqlite3.connect(cookies_path)) as database:
                columns = {row[1] for row in database.execute('PRAGMA table_info(cookies)')}
                if 'encrypted_value' in columns:
                    protected = database.execute(
                        "SELECT COUNT(*) FROM cookies WHERE (host_key = 'tiktok.com' OR host_key LIKE '%.tiktok.com') "
                        'AND substr(encrypted_value, 1, 3) = ?', (b'v20',),
                    ).fetchone()[0]
                    if protected:
                        errors.append('Cookies TikTok защищены ключом приложения Chrome (v20). Простое копирование не переносит эту авторизацию. Текущий профиль сохранён без изменений.')

        cookies = import_details.get("cookies") if isinstance(import_details.get("cookies"), dict) else {}
        kept_cookies = int(cookies.get("kept") or 0)
        if copy_mode == "tiktok_session":
            if not cookies.get("copied") or not cookies_path.is_file():
                errors.append("В выбранном профиле Chrome не найдена база cookies TikTok.")
            elif kept_cookies <= 0:
                errors.append("В выбранном профиле Chrome не найдена авторизация TikTok.")

        return {
            "ok": not errors,
            "copy_mode": copy_mode,
            "default_profile_exists": default_dir.is_dir(),
            "preferences_exists": preferences_path.is_file(),
            "local_state_exists": local_state_path.is_file(),
            "cookies_exists": cookies_path.is_file(),
            "tiktok_cookies": kept_cookies,
            "errors": errors,
        }

    def _commit_staged_browser_profile(
        self,
        *,
        browser_dir: Path,
        user_data_dir: Path,
        staged_user_data_dir: Path,
        timestamp: str,
    ) -> tuple[Path | None, dict[str, Any]]:
        """Atomically promote a staged profile and restore the old one on error."""
        backup_path: Path | None = None
        old_profile_moved = False
        had_profile = user_data_dir.exists()
        rollback = {"attempted": False, "restored": False, "error": ""}
        try:
            if user_data_dir.exists():
                backup_path = browser_dir / f"user_data_before_chrome_import_{timestamp}"
                suffix = 1
                while backup_path.exists():
                    suffix += 1
                    backup_path = browser_dir / f"user_data_before_chrome_import_{timestamp}_{suffix}"
                shutil.move(str(user_data_dir), str(backup_path))
                old_profile_moved = True
            shutil.move(str(staged_user_data_dir), str(user_data_dir))
        except Exception:
            rollback["attempted"] = True
            try:
                if user_data_dir.exists() and (old_profile_moved or not had_profile):
                    self._remove_profile_path_for_compact(user_data_dir, browser_dir)
                if old_profile_moved and backup_path and backup_path.exists():
                    shutil.move(str(backup_path), str(user_data_dir))
                    rollback["restored"] = True
            except Exception as rollback_exc:  # noqa: BLE001
                rollback["error"] = str(rollback_exc)
            raise
        return backup_path, rollback

    def import_google_chrome_profile(
        self, *, chrome_profile_id: str = "Default", bot_profile_key: str | None = None,
        copy_mode: str = "tiktok_session",
    ) -> dict[str, Any]:
        profile_root = self._bot_profile_root(bot_profile_key)
        with browser_lease(profile_root / 'browser'):
            if (profile_root / 'browser' / LOGIN_PENDING).exists():
                raise RuntimeError('Сначала завершите ручной вход через отдельный Chrome.')
            return self._import_google_chrome_profile(
                chrome_profile_id=chrome_profile_id, bot_profile_key=bot_profile_key, copy_mode=copy_mode,
            )

    def _import_google_chrome_profile(
        self,
        *,
        chrome_profile_id: str = "Default",
        bot_profile_key: str | None = None,
        copy_mode: str = "tiktok_session",
    ) -> dict[str, Any]:
        source_root = self._google_chrome_user_data_dir()
        source_profile = (source_root / chrome_profile_id).resolve()
        if not source_root.exists():
            raise FileNotFoundError(f"Google Chrome User Data not found: {source_root}")
        try:
            source_profile.relative_to(source_root.resolve())
        except ValueError as exc:
            raise ValueError(f"Invalid Chrome profile: {chrome_profile_id}") from exc
        if not source_profile.exists():
            raise FileNotFoundError(f"Chrome profile not found: {source_profile}")
        if not (source_profile / "Preferences").exists():
            raise FileNotFoundError(f"Chrome profile does not look complete: {source_profile}")

        chrome_pids = self._running_process_pids_by_name({"chrome.exe", "chrome"})
        if chrome_pids:
            raise RuntimeError(
                "Закрой все окна Google Chrome перед импортом. "
                f"Chrome сейчас запущен, PID: {', '.join(str(pid) for pid in chrome_pids[:8])}"
            )

        worker = self.get_worker_status()
        if worker.running:
            raise WorkerBusyError()

        profile_root = self._bot_profile_root(bot_profile_key)
        browser_dir = profile_root / "browser"
        user_data_dir = browser_dir / "user_data"
        state_dir = profile_root / "state"
        auth_backoff_path = state_dir / "auth_backoff.json"
        browser_dir.mkdir(parents=True, exist_ok=True)

        timestamp = time.strftime("%Y%m%d_%H%M%S")
        temp_user_data_dir = browser_dir / f"user_data_import_tmp_{timestamp}"
        suffix = 1
        while temp_user_data_dir.exists():
            suffix += 1
            temp_user_data_dir = browser_dir / f"user_data_import_tmp_{timestamp}_{suffix}"
        temp_user_data_dir.mkdir(parents=True, exist_ok=False)

        import_details: dict[str, Any]
        try:
            mode = str(copy_mode or "tiktok_session").strip().lower()
            if mode in {"full", "full_profile", "profile"}:
                copied_root_files: list[str] = []
                for file_name in ("Local State", "Last Version", "First Run"):
                    source_file = source_root / file_name
                    if source_file.exists():
                        shutil.copy2(source_file, temp_user_data_dir / file_name)
                        copied_root_files.append(file_name)
                shutil.copytree(source_profile, temp_user_data_dir / "Default", dirs_exist_ok=True)
                import_details: dict[str, Any] = {
                    "copy_mode": "full_profile",
                    "copied_root_files": copied_root_files,
                    "cookies": {},
                }
            else:
                import_details = self._copy_tiktok_session_profile(source_root, source_profile, temp_user_data_dir)
                import_details["copy_mode"] = "tiktok_session"

            default_import_dir = temp_user_data_dir / "Default"
            for lock_path in list(temp_user_data_dir.glob("Singleton*")) + list(default_import_dir.glob("Singleton*")):
                try:
                    if lock_path.is_dir():
                        shutil.rmtree(lock_path, ignore_errors=True)
                    else:
                        lock_path.unlink(missing_ok=True)
                except Exception:
                    pass

            validation = self._validate_staged_chromium_import(
                temp_user_data_dir,
                copy_mode=str(import_details["copy_mode"]),
                import_details=import_details,
            )
            if not validation["ok"]:
                raise RuntimeError("Импорт отменён: " + " ".join(validation["errors"]))
        except Exception:
            if temp_user_data_dir.exists():
                shutil.rmtree(temp_user_data_dir, ignore_errors=True)
            raise

        pre_import_auth_backup = self.create_auth_backup(profile_root.name) if user_data_dir.exists() else None
        try:
            backup_path, rollback = self._commit_staged_browser_profile(
                browser_dir=browser_dir,
                user_data_dir=user_data_dir,
                staged_user_data_dir=temp_user_data_dir,
                timestamp=timestamp,
            )
        except Exception:
            if temp_user_data_dir.exists():
                shutil.rmtree(temp_user_data_dir, ignore_errors=True)
            raise

        return {
            "chrome_profile_id": chrome_profile_id,
            "source_profile": str(source_profile),
            "bot_profile_key": profile_root.name,
            "destination": str(user_data_dir),
            "backup": str(backup_path) if backup_path else "",
            "pre_import_auth_backup": pre_import_auth_backup,
            "rollback": rollback,
            "validation": validation,
            "size_bytes": self._dir_size_bytes(user_data_dir),
            "auth_backoff_removed": False,
            "auth_backoff_reset_error": "",
            "auth_backoff_preserved": auth_backoff_path.exists(),
            **import_details,
        }

    def begin_dedicated_login(self, bot_profile_key: str | None = None) -> dict[str, Any]:
        profile_root = self._bot_profile_root(bot_profile_key)
        browser_dir = profile_root / 'browser'
        with login_action(profile_root, 'открыть Chrome для входа', 'Начат вход через отдельный Chrome.'), browser_lease(browser_dir):
            chrome = find_google_chrome()
            if self.get_worker_status().running:
                raise WorkerBusyError()
            active = browser_dir / 'user_data'
            # Reauthentication reuses the same Chrome profile and device storage.
            # Only the first migration stages a new, independent login.
            mode = 'active' if uses_google_chrome(active) else 'staged'
            target = active if mode == 'active' else browser_dir / 'dedicated_login' / 'user_data'
            already_open = chrome_profile_running(target)
            if mode == 'active' and not already_open and not (browser_dir / LOGIN_PENDING).exists():
                self.create_auth_backup(profile_root.name)
            mark_google_chrome(target)
            pending = browser_dir / LOGIN_PENDING
            if not already_open or not pending.exists():
                atomic_write_text(pending, json.dumps({'mode': mode, 'id': os.urandom(8).hex()}))
            if not already_open:
                try:
                    subprocess.Popen(
                        [str(chrome), f'--user-data-dir={target}', '--profile-directory=Default',
                         '--no-first-run', '--no-default-browser-check', '--disable-background-mode',
                         'https://www.tiktok.com/messages'],
                        cwd=str(self.base_dir), stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    )
                except OSError:
                    raise RuntimeError('Не удалось открыть Google Chrome. Повторите вход по кнопке.') from None
            return {'bot_profile_key': profile_root.name, 'pending': True, 'already_open': already_open}

    def finish_dedicated_login(self, bot_profile_key: str | None = None, *, expected_revision: str) -> dict[str, Any]:
        from yara_app.auth_flow import clear_auth_backoff, record_session_validation

        profile_root = self._bot_profile_root(bot_profile_key)
        browser_dir = profile_root / 'browser'
        with login_action(profile_root, 'подтвердить вход через Chrome', '✅ Вход через Chrome подтверждён.'), browser_lease(browser_dir):
            if self.get_worker_status().running:
                raise WorkerBusyError()
            pending = browser_dir / LOGIN_PENDING
            data = require_login_attempt(pending, expected_revision)
            if data.get('mode') not in {'active', 'staged'}:
                raise RuntimeError('Сначала нажмите «Открыть Chrome для входа».')
            destination = browser_dir / 'user_data'
            target = destination if data['mode'] == 'active' else browser_dir / 'dedicated_login' / 'user_data'
            if not uses_google_chrome(target):
                raise RuntimeError('Отдельный профиль не найден. Откройте Chrome для входа заново.')
            if chrome_profile_running(target):
                raise RuntimeError('Закройте отдельное окно Chrome для входа, затем нажмите «Проверить вход». Обычные окна Chrome можно оставить.')
            verify_chrome_session(target)
            from yara_app.profile_keys import ProfileProtection
            ProfileProtection(self.base_dir).prepare_browser()
            if self.get_worker_status().running:
                raise WorkerBusyError('Начался запуск. Дождитесь его окончания и снова проверьте вход.')
            previous = None
            if target != destination:
                if destination.exists():
                    self.create_auth_backup(profile_root.name)
                previous, _rollback = self._commit_staged_browser_profile(
                    browser_dir=browser_dir, user_data_dir=destination, staged_user_data_dir=target,
                    timestamp=time.strftime('%Y%m%d_%H%M%S'),
                )
            clear_auth_backoff(profile_root / 'state' / 'auth_backoff.json')
            (profile_root / 'state' / 'session_import_required.json').unlink(missing_ok=True)
            record_session_validation(profile_root / 'state', valid=True, source='dedicated_chrome')
            pending.unlink()
            return {'bot_profile_key': profile_root.name, 'verified': True, 'channel': 'chrome',
                    'backup': str(previous) if previous else ''}

    def cancel_dedicated_login(self, bot_profile_key: str | None = None, *, expected_revision: str) -> dict[str, Any]:
        profile_root = self._bot_profile_root(bot_profile_key)
        browser_dir = profile_root / 'browser'
        with login_action(profile_root, 'отменить вход через Chrome', 'Вход через Chrome отменён.'), browser_lease(browser_dir):
            pending = browser_dir / LOGIN_PENDING
            data = require_login_attempt(pending, expected_revision)
            target = browser_dir / 'user_data' if data.get('mode') == 'active' else browser_dir / 'dedicated_login' / 'user_data'
            if chrome_profile_running(target):
                raise RuntimeError('Сначала закройте отдельное окно Chrome для входа.')
            if data.get('mode') == 'active':
                # The active session may have changed during manual login.
                from yara_app.auth_flow import record_session_validation
                state_dir = profile_root / 'state'
                state_dir.mkdir(parents=True, exist_ok=True)
                (state_dir / 'session_import_required.json').write_text(
                    json.dumps({'reason': 'manual_login_cancelled', 'at': time.time()}), encoding='utf-8',
                )
                record_session_validation(state_dir, valid=None, source='manual_login_cancelled')
            pending.unlink(missing_ok=True)
            return {'bot_profile_key': profile_root.name, 'cancelled': True}

    def import_chrome_request(self, *, request_text: str, bot_profile_key: str | None = None) -> dict[str, Any]:
        root = self._bot_profile_root(bot_profile_key)
        with login_action(root, 'перенести вход', '✅ Перенос входа завершён.'), browser_lease(root / 'browser'):
            return self._import_chrome_request(request_text=request_text, bot_profile_key=root.name)

    def _import_chrome_request(self, *, request_text: str, bot_profile_key: str | None = None) -> dict[str, Any]:
        from yara_app.auth_flow import clear_auth_backoff, record_session_validation
        from yara_app.session_import import cookies_from_curl, prepare_session

        cookies = cookies_from_curl(request_text)
        profile_root = self._bot_profile_root(bot_profile_key)
        if self.get_worker_status().running:
            raise WorkerBusyError()
        browser_dir = profile_root / 'browser'
        if (browser_dir / LOGIN_PENDING).exists():
            raise RuntimeError('Сначала завершите ручной вход через отдельный Chrome.')
        browser_dir.mkdir(parents=True, exist_ok=True)
        lock = browser_dir / '.session_import.lock'
        try:
            lock_fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            raise RuntimeError('Импорт уже выполняется. Дождитесь результата.') from None
        try:
            with tempfile.TemporaryDirectory(prefix='session_import_', dir=browser_dir) as temp_dir:
                staged = Path(temp_dir) / 'user_data'
                prepare_session(staged, cookies)
                if self.get_worker_status().running:
                    raise WorkerBusyError('Начался запуск. Дождитесь его окончания и повторите перенос входа.')
                destination = browser_dir / 'user_data'
                backup = self.create_auth_backup(profile_root.name) if destination.exists() else None
                previous, _rollback = self._commit_staged_browser_profile(
                    browser_dir=browser_dir, user_data_dir=destination, staged_user_data_dir=staged,
                    timestamp=time.strftime('%Y%m%d_%H%M%S'),
                )
                clear_auth_backoff(profile_root / 'state' / 'auth_backoff.json')
                (profile_root / 'state' / 'session_import_required.json').unlink(missing_ok=True)
                record_session_validation(profile_root / 'state', valid=True, source='import')
                return {
                    'bot_profile_key': profile_root.name, 'verified': True, 'cookies_count': len(cookies),
                    'backup': str(previous) if previous else '', 'pre_import_auth_backup': backup,
                }
        finally:
            os.close(lock_fd)
            lock.unlink(missing_ok=True)

    def _remove_profile_path_for_compact(self, path: Path, allowed_root: Path) -> int:
        if not path.exists():
            return 0
        resolved_path = path.resolve()
        resolved_root = allowed_root.resolve()
        try:
            resolved_path.relative_to(resolved_root)
        except ValueError as exc:
            raise ValueError(f"Refusing to remove path outside browser profile: {resolved_path}") from exc
        size = self._dir_size_bytes(path)
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink(missing_ok=True)
        return size

    def compact_browser_profile(
        self, profile_key: str | None = None, *, filter_cookies: bool = True,
    ) -> dict[str, Any]:
        profile_root = self._bot_profile_root(profile_key)
        self.recover_interrupted_restore()
        # Keep the selected profile stable and exclude scheduled/manual launches throughout cleanup.
        with (login_action(profile_root, 'очистить кэш браузера', 'Кэш браузера очищен.'),
              file_lock(self.control_dir / 'worker_launch'), browser_lease(profile_root / 'browser'),
              file_lock(self.control_dir / 'auth_backup')):
            if (profile_root / 'browser' / LOGIN_PENDING).exists() or chrome_profile_running(profile_root / 'browser' / 'user_data'):
                raise RuntimeError('Завершите ручной вход и закройте отдельный Chrome перед очисткой кэша.')
            return self._compact_browser_profile(profile_root.name, filter_cookies=filter_cookies)

    def _compact_browser_profile(
        self,
        profile_key: str | None = None,
        *,
        filter_cookies: bool = True,
    ) -> dict[str, Any]:
        worker = self.get_worker_status()
        if worker.running:
            raise WorkerBusyError()

        profile_root = self._bot_profile_root(profile_key)
        user_data_dir = profile_root / "browser" / "user_data"
        default_dir = user_data_dir / "Default"
        if not default_dir.exists():
            raise FileNotFoundError(f"Chromium profile not found: {default_dir}")

        removed: list[dict[str, Any]] = []
        freed_bytes = 0
        for base_dir in (default_dir, user_data_dir):
            for name in CHROMIUM_COMPACT_DIRS:
                # Site/service-worker storage may hold device and session state.
                if name == 'Service Worker':
                    continue
                target = base_dir / name
                size = self._remove_profile_path_for_compact(target, user_data_dir)
                if size:
                    freed_bytes += size
                    removed.append({"path": str(target), "bytes": size, "type": "dir"})
            for name in CHROMIUM_COMPACT_FILES:
                target = base_dir / name
                size = self._remove_profile_path_for_compact(target, user_data_dir)
                if size:
                    freed_bytes += size
                    removed.append({"path": str(target), "bytes": size, "type": "file"})

        indexeddb_dir = default_dir / "IndexedDB"
        dedicated = uses_google_chrome(user_data_dir)
        if indexeddb_dir.exists() and not dedicated:
            for item in indexeddb_dir.iterdir():
                if self._is_tiktok_storage_name(item.name):
                    continue
                size = self._remove_profile_path_for_compact(item, user_data_dir)
                if size:
                    freed_bytes += size
                    removed.append({"path": str(item), "bytes": size, "type": "indexeddb"})

        cookie_results: list[dict[str, Any]] = []
        if filter_cookies and not dedicated:
            for cookies_path in (default_dir / "Network" / "Cookies", default_dir / "Cookies"):
                if not cookies_path.exists():
                    continue
                result = self._filter_tiktok_cookie_db(cookies_path)
                result["copied"] = True
                cookie_results.append(result)

        return {
            "profile_key": profile_root.name,
            "user_data_dir": str(user_data_dir),
            "removed_count": len(removed),
            "removed": removed,
            "freed_bytes": freed_bytes,
            "size_bytes": self._dir_size_bytes(user_data_dir),
            "cookies": cookie_results,
        }

    def _browser_backup_dirs(self, browser_dir: Path) -> list[Path]:
        if not browser_dir.exists():
            return []
        return [
            path for path in browser_dir.iterdir()
            if path.is_dir() and (
                path.name.startswith("user_data_backup_")
                or path.name.startswith("user_data_before_chrome_import_")
            )
        ]

    def _auth_backup_files(self, profile_key: str) -> list[Path]:
        return self.backups.auth_backup_files(profile_key)

    def validate_auth_backup(
        self,
        profile_key: str | None,
        backup_name: str,
        *,
        include_global: bool = False,
        deep: bool = False,
    ) -> dict[str, Any]:
        return self.backups.validate_auth_backup(
            profile_key,
            backup_name,
            include_global=include_global,
            deep=deep,
        )

    def restore_auth_backup(
        self,
        profile_key: str | None,
        backup_name: str,
        *,
        include_global: bool = False,
        expected_revision: str | None = None,
    ) -> dict[str, Any]:
        profile_root = self._bot_profile_root(profile_key)
        self.recover_interrupted_restore()
        # Keep the selected profile stable and exclude scheduled/manual launches throughout restore.
        with (login_action(profile_root, 'восстановить копию', 'Восстановление из резервной копии завершено.'),
              file_lock(self.control_dir / 'worker_launch'), browser_lease(profile_root / 'browser'),
              file_lock(self.control_dir / 'auth_backup')):
            if (profile_root / 'browser' / LOGIN_PENDING).exists() or chrome_profile_running(profile_root / 'browser' / 'user_data'):
                raise RuntimeError('Завершите ручной вход и закройте отдельный Chrome перед восстановлением.')
            return self.backups.restore_auth_backup(
                profile_root.name, backup_name, include_global=include_global, expected_revision=expected_revision,
            )

    def prune_auth_backups(
        self,
        profile_key: str | None = None,
        *,
        keep_latest: int = 1,
    ) -> dict[str, Any]:
        with file_lock(self.control_dir / 'auth_backup'):
            return self.backups.prune_auth_backups(profile_key, keep_latest=keep_latest)

    def delete_selected_backups(self, profile_key: str | None, selections: list[dict[str, Any]]) -> dict[str, Any]:
        with file_lock(self.control_dir / 'auth_backup'):
            return self.backups.delete_selected_backups(profile_key, selections)

    def prune_browser_backups(
        self,
        profile_key: str | None = None,
        *,
        keep_latest: int = 1,
    ) -> dict[str, Any]:
        return self.backups.prune_browser_backups(profile_key, keep_latest=keep_latest)

    def _auth_backoff_seconds_left(self, path: Path) -> int:
        try:
            payload = json.loads(path.read_text(encoding="utf-8-sig"))
            until_ts = float(payload.get("until", 0))
        except Exception:
            return 0
        return max(0, int(until_ts - time.time()))

    def _session_validation_summary(self, profile_root: Path) -> dict[str, Any]:
        payload = self._read_json(profile_root / 'state' / 'session_validation.json', {})
        if not isinstance(payload, dict) or type(payload.get('valid')) is not bool:
            return {'valid': None, 'checked_at': None}
        checked_at = payload.get('checked_at')
        if not isinstance(checked_at, (int, float)) or not 0 < checked_at <= time.time() + 60:
            return {'valid': None, 'checked_at': None}
        return {'valid': payload['valid'], 'checked_at': checked_at}

    def profile_login_confirmed(self, profile_key: str) -> bool:
        """Last verified local state; never contact TikTok to render a button."""
        root = self._bot_profile_root(profile_key)
        if self._session_validation_summary(root).get('valid') is not True:
            return False
        if (root / 'state' / 'session_import_required.json').exists() or (root / 'browser' / LOGIN_PENDING).exists():
            return False
        data = root / 'browser' / 'user_data'
        status = self._browser_vault_status(data.parent)
        if status.get('sealed'):
            return status.get('cookies_exists', False)
        return (
            any((data / 'Default' / rel).is_file() for rel in ('Network/Cookies', 'Cookies'))
            and not browser_profile_needs_recovery(data)
        )

    def browser_profile_summary(self, profile_key: str | None = None) -> dict[str, Any]:
        return self._browser_profile_status(profile_key, detailed=True)

    def browser_profile_live_status(self, profile_key: str | None = None) -> dict[str, Any]:
        return self._browser_profile_status(profile_key, detailed=False)

    def _browser_profile_status(self, profile_key: str | None, *, detailed: bool) -> dict[str, Any]:
        profile_root = self._bot_profile_root(profile_key)
        browser_dir = profile_root / "browser"
        user_data_dir = browser_dir / "user_data"
        default_dir = user_data_dir / "Default"
        local_state_path = user_data_dir / "Local State"
        preferences_path = default_dir / "Preferences"
        cookies_candidates = [
            default_dir / "Network" / "Cookies",
            default_dir / "Cookies",
        ]
        cookies_path = next((path for path in cookies_candidates if path.exists()), cookies_candidates[0])
        auth_backoff_path = profile_root / "state" / "auth_backoff.json"
        auth_backoff_exists = auth_backoff_path.exists()
        backup_dirs = self._browser_backup_dirs(browser_dir)
        auth_backup_files = self._auth_backup_files(profile_root.name)
        data_exists = user_data_dir.exists()
        try:
            needs_recovery = browser_profile_needs_recovery(user_data_dir) if data_exists else False
        except Exception:
            needs_recovery = False
        status = {
            "profile_key": profile_root.name,
            "browser_dir": str(browser_dir),
            "user_data_dir": str(user_data_dir),
            "exists": data_exists,
            "default_profile_exists": default_dir.exists(),
            "local_state_exists": local_state_path.exists(),
            "preferences_exists": preferences_path.exists(),
            "cookies_exists": cookies_path.exists(),
            "cookies_path": str(cookies_path),
            "needs_recovery": needs_recovery,
            "session_import_required": (profile_root / 'state' / 'session_import_required.json').exists(),
            **login_attempt_status(browser_dir),
            "browser_channel": 'chrome' if uses_google_chrome(user_data_dir) else 'chromium',
            "session_validation": self._session_validation_summary(profile_root),
            "auth_backoff_exists": auth_backoff_exists,
            "auth_backoff_left": self._auth_backoff_seconds_left(auth_backoff_path) if auth_backoff_exists else 0,
            "backup_count": len(backup_dirs),
            "auth_backup_count": len(auth_backup_files),
            **self._browser_vault_status(browser_dir),
        }
        if not detailed:
            return status

        backups: list[dict[str, Any]] = []
        for backup in sorted(backup_dirs, key=lambda path: path.stat().st_mtime if path.exists() else 0, reverse=True)[:5]:
            try:
                modified_at = backup.stat().st_mtime
            except OSError:
                modified_at = None
            backups.append({
                "name": backup.name,
                "path": str(backup),
                "modified_at": modified_at,
                "size_bytes": self._dir_size_bytes(backup),
                "kind": "browser",
            })

        auth_backups: list[dict[str, Any]] = []
        for backup in sorted(auth_backup_files, key=lambda path: path.stat().st_mtime if path.exists() else 0, reverse=True)[:5]:
            try:
                revision = self.backups.revision(backup)
                metadata = backup.stat()
                modified_at = metadata.st_mtime
                size_bytes = metadata.st_size
            except OSError:
                continue
            validation = self.validate_auth_backup(profile_root.name, backup.name, deep=False)
            auth_backups.append({
                "name": backup.name,
                "path": str(backup),
                "modified_at": modified_at,
                "size_bytes": size_bytes,
                "kind": "auth",
                "revision": revision,
                "valid": bool(validation.get("ok")),
                "encrypted": bool(validation.get("encrypted")),
                "has_browser": validation.get("has_browser"),
                "entry_count": int(validation.get("entry_count") or 0),
                "blocked_count": int(validation.get("blocked_count") or 0),
                "manifest_profile": str(validation.get("manifest_profile") or ""),
            })

        try:
            user_data_stat = user_data_dir.stat() if data_exists else None
        except OSError:
            user_data_stat = None

        return {
            **status,
            "profile_root": str(profile_root),
            "size_bytes": self._dir_size_bytes(user_data_dir),
            "backup_bytes": sum(self._dir_size_bytes(path) for path in backup_dirs),
            "auth_backup_bytes": sum(path.stat().st_size for path in auth_backup_files if path.exists()),
            "browser_total_bytes": self._dir_size_bytes(browser_dir),
            "modified_at": user_data_stat.st_mtime if user_data_stat else None,
            "auth_backoff_path": str(auth_backoff_path),
            "latest_backups": backups,
            "latest_auth_backups": auth_backups,
        }

    @staticmethod
    def _browser_vault_status(browser_dir):
        from yara_app.profile_vault import browser_vault_status
        return browser_vault_status(browser_dir)

    def queue_snapshot(self, profile_key: str | None = None, *, include_recipients: bool = False) -> dict[str, Any]:
        # Здесь считаем готовых адресатов одного профиля и время до следующей отправки.
        # Очерёдность запуска самих профилей показывает WorkerQueue.snapshot().
        profiles = self.get_profiles()
        selected_key = str(profile_key or self._active_profile_name() or "")
        profile = next((item for item in profiles if item.key == selected_key), None)
        if profile is None or profile.raw.get('duplicate_targets'):
            return {
                "profile_key": selected_key or "default",
                "target_count": profile.raw['target_count'] if profile else 0,
                "duplicate_targets": bool(profile),
                "ready_count": 0,
                "cooldown_count": 0,
                "unconfirmed_count": 0,
                "next_target": "",
                "next_send_at": None,
                "next_send_at_text": "",
                "next_send_in_s": 0,
                "next_send_in_text": "проверьте адресатов" if profile else "профиль не найден",
            }

        state = self.get_control_state()
        cooldown_h = parse_cooldown_hours(state.get("cooldown_hours"))
        targets = list(profile.raw.get("targets") or [])
        ready_count = 0
        cooldown_count = 0
        unconfirmed_count = 0
        next_item: dict[str, Any] | None = None
        recipients = []
        for target in targets:
            name = str(target.get("name") or target.get("url") or "")
            target_state = self.get_target_state(name, profile.key, cooldown_hours=cooldown_h)
            if include_recipients:
                recipients.append({
                    'name': name, 'ready': bool(target_state.get('ready')),
                    'unconfirmed': bool(target_state.get('delivery_unconfirmed')),
                    'next_send_at': target_state.get('next_send_at'),
                    'streak': target_state.get('streak_count'),
                })
            if target_state.get("ready"):
                ready_count += 1
                continue
            if target_state.get('delivery_unconfirmed'):
                unconfirmed_count += 1
                continue
            cooldown_count += 1
            next_send_at = target_state.get("next_send_at")
            if next_send_at and (next_item is None or float(next_send_at) < float(next_item.get("next_send_at") or 0)):
                next_item = {
                    "target": name,
                    "next_send_at": next_send_at,
                    "next_send_at_text": target_state.get("next_send_at_text") or "",
                    "next_send_in_s": int(target_state.get("cooldown_left_s") or 0),
                    "next_send_in_text": target_state.get("cooldown_left_text") or "",
                }

        return {
            "profile_key": profile.key,
            "target_count": len(targets),
            **({'recipients': recipients} if include_recipients else {}),
            "ready_count": ready_count,
            "cooldown_count": cooldown_count,
            "unconfirmed_count": unconfirmed_count,
            "next_target": str((next_item or {}).get("target") or ""),
            "next_send_at": (next_item or {}).get("next_send_at"),
            "next_send_at_text": str((next_item or {}).get("next_send_at_text") or ""),
            "next_send_in_s": int((next_item or {}).get("next_send_in_s") or 0),
            "next_send_in_text": str((next_item or {}).get("next_send_in_text") or ("сейчас" if ready_count else "нет данных")),
        }

    # ── Target state helpers ──────────────────────────────────────────────────

    def _get_profile_state_dir(self, profile_key: str | None = None) -> Path:
        """Return the state dir for a profile (profiles/<key>/state/)."""
        if profile_key is None:
            state = self.get_control_state()
            profile_key = str(state.get("active_profile") or "default")
        return self._bot_profile_root(profile_key) / 'state'

    def _iter_target_state_paths(self, target_name: str, profile_key: str | None = None) -> dict[str, list[Path]]:
        """Return candidate state files for the target.

        Keys are derived exactly like the runtime does so UI actions affect the
        same files that ``StateStore`` reads and writes.
        """
        state_dir = self._get_profile_state_dir(profile_key)
        keys = target_state_keys(target_name)
        return {
            'last_send': [state_dir / f'last_send_{key}.txt' for key in keys],
            'stats': [state_dir / f'stats_{key}.txt' for key in keys],
        }

    def get_target_state(
        self,
        target_name: str,
        profile_key: str | None = None,
        *,
        cooldown_hours: float | None = None,
    ) -> dict[str, Any]:
        """Read runtime state for a target using the same file rules as worker."""
        import time

        paths = self._iter_target_state_paths(target_name, profile_key)

        last_send_at: float | None = None

        invalid_time = None
        try:
            last_send_at = read_last_send(paths['last_send'])
        except InvalidSendTime as exc:
            invalid_time = exc

        try:
            _, streak_count, streak_date = read_streak_stats(paths['stats'])
        except OSError:
            streak_count, streak_date = None, ''

        if cooldown_hours is None:
            cooldown_hours = self.get_control_state().get('cooldown_hours')
        cooldown_total_s = cooldown_seconds(cooldown_hours)
        cooldown_left_h: float = 0.0
        cooldown_left_s: int = 0
        next_send_at: float | None = None
        if last_send_at is not None:
            cooldown_left_s = remaining_seconds(last_send_at, cooldown_total_s, time.time())
            cooldown_left_h = cooldown_left_s / 3600
            next_send_at = last_send_at + cooldown_total_s

        existing_last_send = [str(path) for path in paths['last_send'] if path.exists()]
        existing_stats = [str(path) for path in paths['stats'] if path.exists()]
        delivery_guard = read_send_guard(
            self._recipient_guard_path(profile_key, target_name)
        )
        delivery_unconfirmed = invalid_time is not None or (delivery_guard or {}).get('status') == 'unconfirmed'
        reviewed = False
        if delivery_guard and delivery_guard['status'] in {'sent', 'reviewed'}:
            until = guard_deadline(delivery_guard, send_guard_seconds())
            now = time.time()
            reviewed = delivery_guard['status'] == 'reviewed' and until > now
            if until > max(next_send_at or 0, now):
                next_send_at = until
                cooldown_left_s = math.ceil(until - now)
                cooldown_left_h = cooldown_left_s / 3600
        cooldown_progress = 100.0 - cooldown_left_s / cooldown_total_s * 100.0

        return {
            'last_send_at': last_send_at,
            'streak_count': streak_count,
            'streak_date': streak_date,
            'cooldown_left_h': round(cooldown_left_h, 2),
            'cooldown_left_s': cooldown_left_s,
            'cooldown_total_s': cooldown_total_s,
            'cooldown_progress_percent': round(max(0.0, min(100.0, cooldown_progress)), 1),
            'cooldown_left_text': self._format_seconds_short(cooldown_left_s),
            'next_send_at': next_send_at,
            'next_send_at_text': time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(next_send_at)) if next_send_at else '',
            'ready': cooldown_left_s <= 0 and not delivery_unconfirmed,
            'delivery_unconfirmed': delivery_unconfirmed,
            'can_review_delivery': delivery_unconfirmed and invalid_time is None and bool((delivery_guard or {}).get('revision')),
            'reviewed_pause': reviewed,
            'guard_revision': self._review_revision(delivery_guard, invalid_time),
            'state_files': {
                'last_send': existing_last_send,
                'stats': existing_stats,
            },
        }

    @staticmethod
    def _format_seconds_short(seconds: int) -> str:
        seconds = max(0, int(seconds))
        if seconds <= 0:
            return 'сейчас'
        hours = seconds // 3600
        minutes = (seconds % 3600) // 60
        if hours and minutes:
            return f'{hours} ч {minutes} мин'
        if hours:
            return f'{hours} ч'
        if minutes:
            return f'{minutes} мин'
        return 'меньше минуты'

    @staticmethod
    def _review_revision(guard, invalid_time):
        guard = guard or {}
        if guard.get('status') == 'unconfirmed' and not guard.get('revision'):
            return ''
        if invalid_time is not None and not invalid_time.revision:
            return ''
        return guard.get('revision', '') + ('.' + invalid_time.revision if invalid_time is not None else '')

    @contextmanager
    def displayed_target(self, profile_key: str, name: str, url: str):
        """Keep the displayed recipient stable until its state has been updated."""
        if not profile_key:
            raise ValueError('Выберите профиль адресата.')
        with file_lock(self.control_dir / 'worker_launch'), _PROFILE_EDIT_LOCK, file_lock(self.profiles_path):
            record = profile_record(self._read_json(self.profiles_path, {}), profile_key)
            matches = [t for t in self._extract_targets(record)
                       if str(t.get('name') or t.get('url') or '').strip() == name]
            if len(matches) != 1 or str(matches[0].get('url') or '') != url:
                raise ValueError('Адресат изменился. Обновите список и проверьте профиль.')
            yield

    def confirm_visible_message(self, target_name: str, profile_key: str, reviewed_guard: str) -> float:
        """A manual review protects the interval. It is not a TikTok receipt or a streak update."""
        with file_lock(self.control_dir / 'worker_launch'):
            if self.get_worker_status().running:
                raise WorkerBusyError('Дождитесь окончания отправки или проверки и обновите страницу.')
            state = self.get_target_state(target_name, profile_key)
            if not state['can_review_delivery'] or not reviewed_guard or reviewed_guard != state['guard_revision']:
                raise ValueError('Результат изменился. Обновите список и снова проверьте чат.')
            path = self._recipient_guard_path(profile_key, target_name)
            now = time.time()
            until = now + max(send_guard_seconds(), state['cooldown_total_s'])
            atomic_write_text(path, json.dumps({'status': 'reviewed', 'reviewed_at': now, 'until': until}))
            append_event(self._profile_logs_dir(profile_key) / LOG_NAME,
                         f'[{target_name}] Пользователь нашёл сообщение в чате. Включена пауза до '
                         + time.strftime('%d.%m.%Y %H:%M', time.localtime(until)) + '.')
            return until

    def reset_target_cooldown(self, target_name: str, profile_key: str | None = None, *,
                              reviewed_guard: str = '') -> tuple[int, str]:
        with file_lock(self.control_dir / 'worker_launch'):
            if self.get_worker_status().running:
                raise WorkerBusyError('Дождитесь окончания отправки или проверки и обновите страницу.')
            return self._reset_target_locked(target_name, profile_key, reviewed_guard)

    def _reset_target_locked(self, target_name, profile_key, reviewed_guard):
        guard_path = self._recipient_guard_path(profile_key, target_name)
        guard = read_send_guard(guard_path) or {}
        if guard.get('status') == 'reviewed' and guard_deadline(guard, send_guard_seconds()) > time.time():
            raise ValueError('После проверки чата действует пауза до следующей отправки.')
        cleared_guard = guard.get('status') == 'unconfirmed'
        # Согласие относится к одной конкретной попытке, даже если окно давно открыто.
        paths = self._iter_target_state_paths(target_name, profile_key)['last_send']
        invalid_time = None
        try:
            read_last_send(paths)
        except InvalidSendTime as exc:
            invalid_time = exc
        if (cleared_guard or invalid_time is not None or reviewed_guard) and (
                not reviewed_guard or reviewed_guard != self._review_revision(guard, invalid_time)):
            raise ValueError('Обновите страницу и проверьте чат TikTok перед новой попыткой.')
        if cleared_guard:
            guard_path.unlink(missing_ok=True)
        for path in paths:
            if path.exists():
                try:
                    path.unlink()
                except FileNotFoundError:
                    return 0, ''
                return 1, str(path)
        return (1, str(guard_path)) if cleared_guard else (0, '')

    def set_target_streak(self, target_name: str, new_count: int, profile_key: str | None = None,
                          *, expected_count=_UNCHECKED_STREAK) -> tuple[int, str]:
        if type(new_count) is not int or not 0 <= new_count <= 1_000_000:
            raise ValueError('Введите целое число от 0 до 1000000.')
        with file_lock(self._iter_target_state_paths(target_name, profile_key)['stats'][0]):
            return self._set_target_streak_locked(target_name, new_count, profile_key, expected_count)

    def _set_target_streak_locked(self, target_name: str, new_count: int,
                                  profile_key: str | None, expected_count) -> tuple[int, str]:
        """Preserve the day marker unless today's send missed the counter update."""
        import datetime

        paths = self._iter_target_state_paths(target_name, profile_key)
        path, count, date = read_streak_stats(paths['stats'])
        if expected_count is not _UNCHECKED_STREAK and (
                type(expected_count) is not type(count) or expected_count != count):
            raise ValueError('Серия уже изменилась. Откройте её заново и проверьте число дней.')
        target_path = path or paths['stats'][0]
        today = datetime.date.today()
        marker = date or today.isoformat()
        if marker != today.isoformat():
            try:
                sent_at = read_last_send(paths['last_send'])
                if sent_at is not None and datetime.date.fromtimestamp(sent_at) == today:
                    marker = today.isoformat()
            except InvalidSendTime:
                # A damaged timestamp never proves a send and is handled separately.
                pass
        if count == new_count and date == marker:
            return 0, str(target_path)
        payload = f'{int(new_count)}|{marker}'
        with file_lock(target_path):
            atomic_write_text(target_path, payload)
        return 1, str(target_path)

    def toggle_profile(self, index: int) -> ProfileEntry:
        with file_lock(self.profiles_path):
            return self._toggle_profile_locked(index)

    def _toggle_profile_locked(self, index: int) -> ProfileEntry:
        payload = self._read_json(self.profiles_path, {})
        if isinstance(payload, list):
            if index < 0 or index >= len(payload) or not isinstance(payload[index], dict):
                raise IndexError("profile index out of range")
            current = bool(payload[index].get("enabled", True))
            payload[index]["enabled"] = not current
            self._write_json(self.profiles_path, payload)
            return self.get_profiles()[index]
        if isinstance(payload, dict):
            profiles = self.get_profiles()
            if index < 0 or index >= len(profiles):
                raise IndexError("profile index out of range")
            profile = profiles[index]
            raw = payload.get(profile.key)
            if isinstance(raw, list):
                raw = {'name': profile.label, 'targets': raw, 'enabled': True}
            if not isinstance(raw, dict):
                raise ValueError('Некорректный формат профиля.')
            raw["enabled"] = not bool(raw.get("enabled", True))
            payload[profile.key] = raw
            self._write_json(self.profiles_path, payload)
            return next(item for item in self.get_profiles() if item.key == profile.key)
        raise ValueError("Profiles configuration must be a list or object")

    def toggle_profile_key(self, profile_key: str) -> ProfileEntry:
        return self._change_profile_enabled(profile_key, None)

    def set_profile_enabled(self, profile_key: str, enabled: bool) -> ProfileEntry:
        """Repeating the same enable/disable request must not reverse the first one."""
        if not isinstance(enabled, bool):
            raise ValueError('Укажите, должен ли профиль быть включён.')
        return self._change_profile_enabled(profile_key, enabled)

    def _change_profile_enabled(self, profile_key: str, enabled: bool | None) -> ProfileEntry:
        key = str(profile_key or "").strip()
        # A concurrent edit can change the order of profiles. Resolve the index
        # under the same lock as the write, including for legacy list files.
        with file_lock(self.profiles_path):
            for index, profile in enumerate(self.get_profiles()):
                if profile.key == key:
                    if profile.enabled == enabled:
                        return profile
                    return self._toggle_profile_locked(index)
        raise ValueError(f"Unknown profile: {key}")

    def _message_pool_stats_from_text(self, raw: str, *, exists: bool = True) -> dict[str, Any]:
        all_lines = str(raw or "").splitlines()
        raw_lines = len(all_lines)
        blank_lines = sum(1 for ln in all_lines if not ln.strip())
        comment_lines = sum(1 for ln in all_lines if ln.strip().startswith("#"))
        messages = [ln.strip() for ln in all_lines if ln.strip() and not ln.strip().startswith("#")]
        seen: set[str] = set()
        unique: list[str] = []
        for item in messages:
            if item not in seen:
                seen.add(item)
                unique.append(item)
        lengths = [len(m) for m in unique]
        return {
            "exists": exists,
            "count": len(unique),
            "unique_count": len(unique),
            "raw_lines": raw_lines,
            "usable_count": len(messages),
            "duplicates": len(messages) - len(unique),
            "duplicate_count": len(messages) - len(unique),
            "blank_lines": blank_lines,
            "comment_lines": comment_lines,
            "max_length": max(lengths) if lengths else 0,
            "avg_length": round(sum(lengths) / len(lengths)) if lengths else 0,
            "sample": unique[:8],
        }

    def _message_pool_version(self) -> tuple[int, int, int] | None:
        try:
            info = self.message_pool_path.stat()
        except FileNotFoundError:
            return None
        return info.st_ino, info.st_size, info.st_mtime_ns

    def get_message_pool_stats(self) -> dict[str, Any]:
        version = self._message_pool_version()
        if version is None:
            return self._message_pool_stats_from_text("", exists=False)
        raw = self.get_message_pool_text()
        stats = self._message_pool_stats_from_text(raw, exists=True)
        self._shared_message_count = (version, stats['count'])
        return stats

    def normalize_message_pool_text(self, text: str) -> str:
        normalized = str(text or "").replace("\r\n", "\n")
        lines = normalized.split("\n")
        cleaned: list[str] = []
        seen: set[str] = set()
        for line in lines:
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith("#"):
                cleaned.append(stripped)
                continue
            if stripped not in seen:
                seen.add(stripped)
                cleaned.append(stripped)
        return "\n".join(cleaned) + ("\n" if cleaned else "")

    def get_message_pool_text(self) -> str:
        try:
            return read_text(self.message_pool_path)
        except FileNotFoundError:
            return self.DEFAULT_MESSAGE_POOL

    def get_message_pool_snapshot(self) -> dict[str, Any]:
        # Сохраняем в версии также комментарии, пустые строки и дубликаты.
        text = self.get_message_pool_text()
        return {'text': text, 'stats': self._message_pool_stats_from_text(text),
                'revision': messages_revision('pool', [text])}

    def save_message_pool_text_raw(self, text: str, *, expected_revision: str | None = None,
                                   backup: bool = False) -> dict[str, Any]:
        payload = str(text or "").removeprefix('\ufeff').replace("\r\n", "\n")
        if payload and not payload.endswith("\n"):
            payload += "\n"
        with file_lock(self.control_dir / 'worker_launch'), file_lock(self.message_pool_path):
            if self.get_worker_status().running:
                raise WorkerBusyError('Дождитесь окончания отправки или проверки, затем сохраните общий текст.')
            if expected_revision is not None or backup:
                previous = self.get_message_pool_text()
                if expected_revision is not None and expected_revision != messages_revision('pool', [previous]):
                    raise ValueError('Общий текст уже изменён. Сохраните копию черновика и заново откройте общий набор.')
                if previous == payload and not missing_file(self.message_pool_path):
                    return {**self._message_pool_stats_from_text(payload), 'revision': messages_revision('pool', [payload])}
                if backup:
                    self.create_message_pool_backup(previous)
            atomic_write_text(self.message_pool_path, payload)
        return {**self._message_pool_stats_from_text(payload), 'revision': messages_revision('pool', [payload])}

    def create_message_pool_backup(self, text: str | None = None) -> Path:
        backup_dir = self.base_dir / "backups" / "message_pool"
        # Manual drafts and automatic pre-save copies share the same filename sequence.
        with file_lock(self.message_pool_path):
            payload = self.get_message_pool_text() if text is None else str(text)
            stamp = time.strftime("%Y%m%d_%H%M%S")
            target = backup_dir / f"message_pool_{stamp}.txt"
            counter = 1
            while not missing_file(target):
                target = backup_dir / f"message_pool_{stamp}_{counter}.txt"
                counter += 1
            atomic_write_text(target, payload.replace("\r\n", "\n"))
            return target

    def create_public_project_backup(self) -> dict[str, Any]:
        return self.backups.create_public_project_backup()

    def create_auth_backup(self, profile_key: str | None = None) -> dict[str, Any]:
        return self.backups.create_auth_backup(profile_key)

    def get_profile_messages(self, profile_key: str) -> dict[str, Any]:
        record = profile_record(self._read_json(self.profiles_path, {}), profile_key)
        source, values = effective_messages(record, self.get_message_pool_text)
        return self._message_snapshot(profile_key, source, values)

    @staticmethod
    def _message_snapshot(profile_key, source, values):
        return {'profile_key': profile_key, 'source': source, 'text': '\n'.join(values),
                'count': len(values), 'revision': messages_revision(source, values)}

    def save_profile_messages(self, profile_key: str, text: str = '', *, use_shared: bool = False,
                              expected_revision: str | None = None,
                              expected_shared_revision: str | None = None) -> dict[str, Any]:
        values = None if use_shared else message_lines(text)
        # Блокируем запуск до сохранения и отмены старой заявки. revision защищает
        # от перезаписи правок, внесённых через другое окно или Telegram.
        with file_lock(self.control_dir / 'worker_launch'), _PROFILE_EDIT_LOCK, file_lock(self.profiles_path):
            if self.get_profile_worker_status(profile_key).running:
                raise WorkerBusyError('Дождитесь окончания отправки или проверки этого профиля, затем сохраните текст.')
            current = self.get_profile_messages(profile_key)
            if expected_revision is not None and current['revision'] != expected_revision:
                raise ValueError('Сообщения уже изменены. Сравните черновик с сохранённым текстом.')
            # A normalized draft can equal the saved set. Do not invalidate
            # queued work unless the effective text or its source changes.
            if (use_shared and current['source'] == 'shared'
                    or values is not None and current['source'] == 'personal' and current['text'] == '\n'.join(values)):
                return {**current, 'cancelled_jobs': 0}
            payload = self._read_json(self.profiles_path, {})
            record = profile_record(payload, profile_key, update=True)
            previous = record.get('message_settings')
            settings = dict(previous) if isinstance(previous, dict) else {}
            settings['source'] = 'shared' if use_shared else 'personal'
            if values is None:
                # Read before switching. A busy shared file must not erase a usable personal set.
                shared = self.get_message_pool_text()
                if expected_shared_revision is not None and expected_shared_revision != messages_revision('pool', [shared]):
                    raise ValueError('Общий набор изменился. Проверьте его и подтвердите переход заново.')
                values = shared_message_lines(shared)
                if not values:
                    raise ValueError('В общем наборе нет сообщений. Личный текст сохранён без изменений.')
                settings.pop('messages', None)
            else:
                settings['messages'] = values
            record['message_settings'] = settings
            self._write_json(self.profiles_path, payload)
            return {**self._message_snapshot(profile_key, settings['source'], values),
                    **self._cancel_after_profile_edit(profile_key)}

    def _cancel_after_profile_edit(self, profile_key: str) -> dict[str, Any]:
        # The profile is already committed. Dispatch independently rechecks both
        # the recipients and messages, even if removing an old job fails here.
        try:
            return {'cancelled_jobs': self.worker_queue().cancel(profile_key)}
        except (OSError, ValueError):
            return {'queue_update_failed': True}

    def remove_target(self, profile_key: str, target_index: int, *, expected_name: str,
                      expected_url: str | None = None) -> dict[str, Any]:
        with file_lock(self.control_dir / 'worker_launch'), _PROFILE_EDIT_LOCK, file_lock(self.profiles_path):
            if self.get_profile_worker_status(profile_key).running:
                raise WorkerBusyError('Дождитесь окончания отправки или проверки этого профиля, затем удалите адресата.')
            payload = self._read_json(self.profiles_path, {})
            record = profile_record(payload, profile_key, update=True)
            targets = record.get('targets')
            if not isinstance(targets, list) or not 0 <= target_index < len(targets):
                raise ValueError('Адресат больше не существует. Обновите список.')
            target = targets[target_index]
            if target.get('name') != expected_name or target.get('url') != expected_url:
                raise ValueError('Адресат уже изменён. Обновите список.')
            self._remember_recipient_hold(profile_key, target)
            targets.pop(target_index)
            self._write_json(self.profiles_path, payload)
            return {'removed': True, **self._cancel_after_profile_edit(profile_key)}

    def _desktop_launch_context(self, profile, state):
        from yara_app.worker_queue import launch_revision
        source = profile.raw.get('source')
        settings = source.get('message_settings') if isinstance(source, dict) else None
        if isinstance(settings, dict) and settings.get('source') == 'personal':
            version = settings
        else:
            try:
                version = self._message_pool_version()
            except OSError:
                version = 'unavailable'
        return launch_revision(profile, {'revision': version}, state.get('dry_run')), version

    def _desktop_launch_revision(self, profile, state):
        return self._desktop_launch_context(profile, state)[0]

    def _desktop_message_summary(self, profile, version):
        # Сводка и кнопка запуска относятся к одной версии сообщений.
        # Текст личного набора не отправляем в окно при обновлении главной.
        record = profile.raw.get('source')
        try:
            source, values = effective_messages(record if isinstance(record, dict) else {})
            if source == 'personal':
                return {'source': source, 'count': len(values)}
            if version == 'unavailable':
                return {'source': source, 'count': 0, 'error': True}
            cached = self._shared_message_count
            if cached and cached[0] == version:
                count = cached[1]
            else:
                count = len(shared_message_lines(self.get_message_pool_text()))
                if version is not None:
                    self._shared_message_count = (version, count)
            return {'source': source, 'count': count}
        except (OSError, ValueError):
            return {'source': 'personal' if isinstance(version, dict) else 'shared', 'count': 0, 'error': True}

    def active_message_stats(self, profiles, state):
        """Counts for the scheduled profile only. Keep personal text out of status responses."""
        profile = next((p for p in profiles if p.key == state.get('active_profile')), None)
        if profile is None:
            return {'source': 'shared', 'count': 0, 'unique_count': 0, 'missing_profile': True}
        _, version = self._desktop_launch_context(profile, state)
        summary = self._desktop_message_summary(profile, version)
        return {**summary, 'unique_count': summary['count']}

    def _profile_list_revision(self, profiles, state) -> str:
        # Быстрая сводка сообщает окну, когда изменились список или кнопки запуска.
        rows = [(p.key, p.label, p.enabled, p.active, p.raw.get('supports_enabled'),
                 self._desktop_launch_revision(p, state)) for p in profiles]
        return hashlib.sha256(json.dumps(rows, ensure_ascii=False).encode()).hexdigest()[:24]

    def _check_displayed_launch(self, profile_key, revision):
        profile = next((p for p in self.get_profiles() if p.key == profile_key), None)
        state = self.get_control_state()
        if state.get('stop_requested'):
            raise ValueError('Остановка ещё не завершена. Обновите состояние перед запуском.')
        if not profile or self._desktop_launch_revision(profile, state) != revision:
            raise ValueError('Настройки изменились. Обновите страницу и проверьте профиль перед запуском.')
        if not profile.raw.get('targets') or not self.get_profile_messages(profile_key)['count']:
            raise ValueError('Добавьте адресата и текст сообщения перед запуском.')
        if not self.profile_login_confirmed(profile_key):
            raise ValueError('Вход не подтверждён. Проверьте профиль в разделе «Браузер».')
        if not profile.enabled or profile.raw.get('duplicate_targets') or state.get('paused'):
            raise ValueError('Запуск недоступен. Проверьте профиль и общую паузу.')

    def start_displayed_profile(self, profile_key, revision):
        with file_lock(self.control_dir / 'worker_launch'):
            self._check_displayed_launch(profile_key, revision)
            return self.start_profile_worker(profile_key)

    def get_profile_overview(self, profile_key: str, *, compact: bool = False) -> dict[str, Any]:
        profile = next((p for p in self.get_profiles() if p.key == profile_key), None)
        if profile is None:
            raise ValueError('Выберите существующий профиль.')
        browser = self.browser_profile_live_status(profile_key)
        queue = self.queue_snapshot(profile_key, include_recipients=True)
        history = {} if compact else self.get_run_history_snapshot(profile_key)
        history_revision = run_history_revision(self._bot_profile_root(profile_key) / 'artifacts' / 'run_history.jsonl')
        state = self.get_control_state()
        revision, version = self._desktop_launch_context(profile, state)
        if compact:
            messages = {}
            message_summary = self._desktop_message_summary(profile, version)
        else:
            messages = self.get_profile_messages(profile_key)
            message_summary = {'source': messages['source'], 'count': messages['count']}
        if not profile.enabled:
            readiness = {'label': 'Профиль выключен', 'kind': 'warn', 'action': 'profiles'}
        elif profile.raw.get('duplicate_targets'):
            readiness = {'label': 'Адресаты повторяются', 'kind': 'warn', 'action': 'profiles'}
        elif not profile.raw.get('targets'):
            readiness = {'label': 'Добавьте адресата', 'kind': 'warn', 'action': 'profiles'}
        elif browser.get('session_import_required') or not self.profile_login_confirmed(profile_key):
            readiness = {'label': 'Нужен вход в TikTok', 'kind': 'warn', 'action': 'browser'}
        elif queue.get('unconfirmed_count'):
            readiness = {'label': 'Проверьте предыдущую отправку', 'kind': 'warn', 'action': 'profiles'}
        elif not message_summary['count']:
            label = 'Проверьте сообщения' if message_summary.get('error') else 'Добавьте сообщение'
            readiness = {'label': label, 'kind': 'warn', 'action': 'messages'}
        else:
            readiness = {'label': 'Можно запустить', 'kind': 'ok', 'action': None}
        run = self.get_current_run_snapshot(profile_key)
        if history_revision == 'empty' and run.get('run_id') and run.get('completed_at'):
            history_revision = 'summary:' + run['run_id']
        running = self.get_profile_worker_status(profile_key).running
        return {'profile_key': profile.key, 'label': profile.label, 'enabled': profile.enabled,
                'launch_revision': revision, 'dry_run': bool(state.get('dry_run')),
                'worker_running': running,
                'targets': profile.raw.get('targets') or [], 'readiness': readiness,
                'queue': queue, 'browser': browser, 'run': display_run(self, run, running, revision=history_revision),
                'history': history, 'history_revision': history_revision, 'scheduled': profile.active,
                'messages': messages, 'message_summary': message_summary}

    def get_current_run_snapshot(self, profile_key: str | None = None, *, interruptions=None) -> dict[str, Any]:
        profile = str(profile_key or self._active_profile_name() or 'default')
        artifacts_dir = self._bot_profile_root(profile) / 'artifacts'
        run_state_path = artifacts_dir / "run_state.json"
        run_summary_path = artifacts_dir / "run_summary.json"

        def record(value):
            if not isinstance(value, dict) or value.get('profile_name', profile) != profile:
                return {}
            identity = value.get('run_id')
            if identity is not None and not (isinstance(identity, str) and re.fullmatch(r'[a-f0-9]{32}', identity)):
                return {}
            return value

        def number(value, convert=float):
            try:
                parsed = convert(value)
                return parsed if math.isfinite(parsed) and parsed >= 0 else 0
            except (TypeError, ValueError, OverflowError):
                return 0

        def artifact(path):
            # Missing is normal before the first run. A present but unreadable
            # state may belong to a newer attempt than the last good summary.
            try:
                run_file_stat(path)
                return record(self._read_json(path, {})) or None
            except FileNotFoundError:
                return {}
            except OSError:
                return None

        run_state = artifact(run_state_path)
        run_summary = artifact(run_summary_path)
        unreadable = run_state is None or (not run_state and run_summary is None)
        if unreadable:
            run_state = {'status': 'unknown', 'reason': 'run_unreadable'}
            run_summary = {}
        elif run_summary is None:
            run_summary = {}
        # Старые файлы без номера запуска совместимы между собой. С данными
        # другой попытки их нельзя объединять, даже если профиль тот же.
        run_id = (run_state or run_summary).get('run_id')
        # The worker writes the final summary first. A failed state write must
        # not leave the same attempt apparently running or claim another run.
        if (run_id and run_summary.get('run_id') == run_id
                and run_state.get('status') in {'starting', 'running'}
                and run_summary.get('status') in {'success', 'partial', 'skipped', 'failed', 'stopped'}
                and number(run_summary.get('completed_at'))):
            run_state = {}
        interrupted = self.worker_queue().interrupted_runs(profile) if interruptions is None else interruptions
        if interrupted and not unreadable:
            latest = interrupted[0]
            current = run_state or run_summary
            last_update = number(current.get('completed_at')) or number(current.get('timestamp'))
            # A late dispatcher restart must not hide a newer manual run.
            if (latest['run_id'] == run_id and not number(current.get('completed_at'))
                    or latest['run_id'] != run_id and latest['started_at'] > last_update):
                run_state = latest
                run_id = latest['run_id']
        summary = {}
        for source in (record(run_state.get('summary')), run_summary):
            if source.get('run_id') == run_id:
                summary.update(source)
        results = summary.get('results')
        results = [item for item in results if isinstance(item, dict)] if isinstance(results, list) else []
        if 'results' in summary:
            summary['results'] = results
        for key in ('success_count', 'skipped_count', 'failed_count', 'total_targets'):
            if key in summary:
                summary[key] = number(summary[key], int)
        if 'duration_seconds' in summary:
            summary['duration_seconds'] = number(summary['duration_seconds'])
        success_count = summary.get("success_count", 0)
        skipped_count = summary.get("skipped_count", 0)
        failed_count = summary.get("failed_count", 0)
        status = str(run_state.get("status") or summary.get("status") or ("idle" if summary else "unknown"))
        if status == "idle" and summary:
            if any(item.get('reason') in ('stop_requested', 'paused') for item in results):
                status = 'stopped'
            elif failed_count or (success_count and skipped_count):
                status = "partial" if success_count else "failed"
            elif success_count:
                status = "success"
            elif skipped_count:
                status = "skipped"
        completed_at = number(run_state.get('completed_at')) or number(summary.get('completed_at'))
        updated_at = completed_at or number(run_state.get("timestamp")) or number(summary.get('timestamp'))
        reason = str(run_state.get('reason') or attempt_reason(summary, results))
        notification = run_state.get('notification') or summary.get('notification')
        if run_id:
            report = artifact(artifacts_dir / f'notification_{run_id}.json') or {}
            if report.get('run_id') == run_id and isinstance(report.get('notification'), dict):
                notification = report['notification']

        result = {**summary, 'status': status, 'reason': reason, 'dry_run': run_state.get('dry_run', summary.get('dry_run'))}
        dry_run = is_check_run(result, results)
        return {
            "profile_name": profile,
            "run_id": run_id,
            "dry_run": dry_run,
            "outcome": outcome(result),
            "notification": notification,
            "artifacts_dir": str(artifacts_dir),
            "run_state_path": str(run_state_path),
            "run_summary_path": str(run_summary_path),
            "state_exists": run_state_path.exists(),
            "summary_exists": run_summary_path.exists(),
            "status": status,
            "reason": reason,
            "updated_at": updated_at or None,
            "completed_at": completed_at or None,
            "is_active": status in {"starting", "running"},
            "current_target": run_state.get("current_target"),
            "total_targets": number(run_state.get("total_targets"), int) or summary.get("total_targets", 0),
            "success_count": success_count,
            "delivery_verified": (bool(run_id) or status not in {'starting', 'running'}) and success_count > 0 and sum(
                1 for result in results if result.get('success') is True
                and result.get('confirmation') == 'server_ack'
            ) == success_count,
            "skipped_count": skipped_count,
            "failed_count": failed_count,
            "duration_seconds": summary.get("duration_seconds", 0),
            "results_count": len(results),
            "summary": summary,
        }

    def get_run_history(self, profile_key: str | None = None, *, limit: int = 40) -> list[dict[str, Any]]:
        return self.get_run_history_snapshot(profile_key, limit=limit)['items']

    def get_run_history_snapshot(self, profile_key: str | None = None, *, limit: int = 40) -> dict[str, Any]:
        profile = str(profile_key or self._active_profile_name() or "default")
        history_path = self._bot_profile_root(profile) / 'artifacts' / 'run_history.jsonl'
        limit = max(1, min(300, int(limit)))
        items: list[dict[str, Any]] = []
        try:
            raw, truncated, incomplete = read_history_tail(history_path)
        except OSError:
            return {'items': [], 'status': 'unavailable', 'message': 'Не удалось прочитать историю. Не повторяйте отправку без проверки чата.'}
        if not raw and not truncated:
            return {'items': [], 'status': 'empty', 'message': 'Отправок пока нет.'}
        damaged = 0
        # JSON strings can themselves contain Unicode line separators.
        for line in reversed(raw.decode("utf-8-sig", errors="replace").removesuffix('\n').split('\n')):
            try:
                payload = json.loads(line)
            except Exception:
                damaged += 1
                continue
            if isinstance(payload, dict) and payload.get('profile_name', profile) == profile:
                payload.setdefault("profile_name", profile)
                payload['outcome'] = outcome(payload)
                items.append(payload)
                if len(items) == limit:
                    break
            else:
                damaged += 1
        items.reverse()
        partial = damaged or incomplete
        return {'items': items, 'status': 'partial' if partial else 'ok' if items else 'empty',
                'message': 'Часть истории не удалось прочитать.' if partial else '',
                'damaged_records': damaged, 'older_records_omitted': truncated}

    def worker_lifecycle_summary(self, profile_key: str | None = None, *, limit: int = 12) -> dict[str, Any]:
        events = [
            item for item in self.get_run_history(profile_key, limit=max(limit * 4, 40))
            if item.get("event") in {"lifecycle", "phase_timing", "run_started", "run_finished", "run_failed"}
        ]
        recent = events[-limit:]
        last = recent[-1] if recent else {}
        phase_events = [item for item in recent if item.get("event") == "phase_timing"]
        slow = [
            item for item in phase_events
            if float(item.get("elapsed_ms") or 0) >= 5000
        ]
        return {
            "profile_key": str(profile_key or self._active_profile_name() or "default"),
            "last": last,
            "events": recent,
            "event_count": len(recent),
            "slow_count": len(slow),
            "last_stage": str(last.get("stage") or last.get("phase") or last.get("event") or ""),
        }

    def _resume_locked(self, state, *, reset_stop=False, expected_token=None):
        from yara_app.worker_queue import resume_token

        # The dispatcher must acquire worker_launch before it can read the pause
        # and start a job. Leave the flags untouched if it cannot be started.
        if expected_token is not None:
            try:
                waiting = self.worker_queue().read()['waiting']
            except (OSError, ValueError) as exc:
                raise QueueControlError('Не удалось прочитать очередь. Пауза сохранена.') from exc
            if resume_token(waiting, state) != expected_token:
                if state.get('settings_recovered_at'):
                    raise QueueControlError('Проверьте настройки запуска и состав очереди перед снятием паузы.')
                raise QueueControlError('Состав очереди изменился. Проверьте заявки перед снятием паузы.')
        try:
            resumed = self.resume_worker_queue()
        except (OSError, ValueError) as exc:
            raise QueueControlError('Не удалось запустить очередь. Настройки паузы и остановки сохранены.') from exc
        if not resumed:
            raise QueueControlError('Не удалось запустить очередь. Настройки паузы и остановки сохранены.')
        patch = {'paused': False}
        if reset_stop:
            patch['stop_requested'] = False
        return self.update_control_state(patch)

    def set_paused(self, value: bool, *, expected_token=None) -> dict[str, Any]:
        with file_lock(self.control_dir / 'worker_launch'):
            state = self.get_control_state()
            if not value and state.get('stop_requested'):
                raise QueueControlError('Остановка ещё не завершена. Обновите состояние очереди.')
            if bool(state.get('paused')) == value:
                return state
            if value:
                return self.update_control_state({'paused': True})
            return self._resume_locked(state, expected_token=expected_token)

    def set_dry_run(self, value: bool) -> dict[str, Any]:
        with file_lock(self.control_dir / 'worker_launch'):
            if self.get_worker_status().running:
                raise WorkerBusyError('Дождитесь окончания отправки или проверки перед сменой режима.')
            return self.update_control_state({"dry_run": bool(value)})

    def _decode_process_output(self, data: bytes) -> str:
        for enc in ("utf-8", "cp866", "cp1251", sys.getdefaultencoding()):
            try:
                return data.decode(enc)
            except Exception:
                continue
        return data.decode("utf-8", errors="replace")

    def _windows_subprocess_kwargs(self, *, hide_window: bool = True) -> dict[str, Any]:
        if os.name != "nt":
            return {}
        kwargs: dict[str, Any] = {}
        startupinfo_factory = getattr(subprocess, "STARTUPINFO", None)
        startf_use_showwindow = getattr(subprocess, "STARTF_USESHOWWINDOW", 0)
        if startupinfo_factory is not None:
            startupinfo = startupinfo_factory()
            startupinfo.dwFlags |= startf_use_showwindow
            startupinfo.wShowWindow = 0
            kwargs["startupinfo"] = startupinfo
        if hide_window:
            kwargs["creationflags"] = self._windows_creation_flags(hide_window=True)
        return kwargs

    def _run_powershell_script(self, script_path: Path, args: list[str] | None = None) -> subprocess.CompletedProcess:
        if os.name != "nt":
            raise RuntimeError("Планировщик worker поддерживается только в Windows.")
        if not script_path.exists():
            raise FileNotFoundError(f"PowerShell script not found: {script_path}")
        cmd = [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script_path),
            *(args or []),
        ]
        result = run_bounded(
            cmd,
            cwd=str(self.base_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            **self._windows_subprocess_kwargs(hide_window=True),
        )
        if result.returncode != 0:
            output = "\n".join(part.strip() for part in (result.stdout, result.stderr) if part and part.strip())
            raise RuntimeError(output or f"PowerShell exited with code {result.returncode}")
        return result

    def _run_powershell_command(self, command: str, args: list[str] | None = None) -> subprocess.CompletedProcess:
        if os.name != "nt":
            raise RuntimeError("PowerShell command is available only on Windows.")
        result = run_bounded(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command, *(args or [])],
            cwd=str(self.base_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            **self._windows_subprocess_kwargs(hide_window=True),
        )
        if result.returncode != 0:
            output = "\n".join(part.strip() for part in (result.stdout, result.stderr) if part and part.strip())
            raise RuntimeError(output or f"PowerShell exited with code {result.returncode}")
        return result

    def _cancel_schedule_wait(self) -> None:
        # Отмена нужна до вызова PowerShell. Уже запущенный таймер живёт отдельно от задачи Windows.
        with file_lock(self.control_dir / 'worker_launch'):
            self.update_control_state({'schedule_cancelled_at': time.time_ns()})

    def register_worker_schedule(
        self,
        *,
        at_startup: bool = True,
        at_logon: bool = False,
        every_12_hours: bool = True,
        interval_hours: int = 12,
        first_run_at: str | None = None,
    ) -> dict[str, Any]:
        if not every_12_hours and (at_startup or at_logon):
            self._cancel_schedule_wait()
        return self.scheduler.register(
            at_startup=at_startup,
            at_logon=at_logon,
            every_12_hours=every_12_hours,
            interval_hours=interval_hours,
            first_run_at=first_run_at,
        )

    def unregister_worker_schedule(self) -> dict[str, Any]:
        self._cancel_schedule_wait()
        return self.scheduler.unregister()

    def get_worker_schedule_status_cached(self, *, max_age_seconds: float = 60.0) -> dict[str, Any]:
        return self.scheduler.status_cached(max_age_seconds=max_age_seconds)

    def get_worker_schedule_status(self) -> dict[str, Any]:
        return self.scheduler.status()

    def _resolve_python_executable(self, *, prefer_windowless: bool = True) -> str:
        executable = sys.executable
        if os.name != "nt" or not prefer_windowless:
            return executable
        if executable.lower().endswith("pythonw.exe"):
            return executable
        candidate = os.path.join(os.path.dirname(executable), "pythonw.exe")
        if os.path.exists(candidate):
            return candidate
        return executable

    def _read_pid_file(self, path: Path) -> int | None:
        if not path.exists():
            return None
        try:
            payload = path.read_text(encoding="utf-8").strip()
        except Exception:
            return None
        if not payload:
            return None
        try:
            data = json.loads(payload)
            pid = data.get("pid") if isinstance(data, dict) else payload
        except Exception:
            pid = payload
        try:
            value = int(pid)
        except Exception:
            return None
        return value if value > 0 else None

    def _write_pid_file(self, path: Path, pid: int) -> None:
        if not isinstance(pid, int) or pid <= 0:
            return
        payload = {"pid": pid, "updated_at": time.time()}
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    def _clear_pid_file(self, path: Path) -> None:
        try:
            path.unlink()
        except FileNotFoundError:
            return
        except Exception:
            return

    def _iter_python_script_pids(self, script_path: Path) -> list[int]:
        if psutil is None:
            return []
        matches: list[int] = []
        script_name = script_path.name.lower()
        script_resolved = script_path.resolve()
        script_full = str(script_resolved).lower()
        base_resolved = self.base_dir.resolve()
        module_name = ""
        try:
            relative = script_resolved.relative_to(base_resolved)
            if relative.suffix == ".py":
                module_name = ".".join(relative.with_suffix("").parts).lower()
        except Exception:
            module_name = ""
        for proc in psutil.process_iter(["pid", "cmdline", "cwd"]):
            try:
                cmdline = proc.info.get("cmdline") or []
            except Exception:
                continue
            lowered = [str(part).lower() for part in cmdline]
            if not lowered:
                continue
            try:
                proc_cwd = Path(str(proc.info.get("cwd") or "")).resolve()
            except Exception:
                proc_cwd = None
            same_root = proc_cwd == base_resolved
            script_match = False
            for part in cmdline:
                raw_part = str(part)
                low_part = raw_part.lower()
                if low_part == script_full:
                    script_match = True
                    break
                candidate = Path(raw_part)
                if not candidate.is_absolute() and same_root:
                    candidate = base_resolved / candidate
                try:
                    if candidate.resolve() == script_resolved:
                        script_match = True
                        break
                except Exception:
                    pass
                if same_root and low_part.endswith(script_name):
                    script_match = True
                    break
            module_match = bool(module_name and same_root and module_name in lowered)
            if module_match or script_match:
                pid = int(proc.info.get("pid") or 0)
                if pid > 0:
                    matches.append(pid)
        return sorted(set(matches))

    def _discover_running_script_pid(self, script_path: Path, fallback_path: Path | None = None) -> int | None:
        fallback_path = fallback_path or script_path
        lock_pid = self._read_pid_file(fallback_path)
        if isinstance(lock_pid, int) and self._pid_matches_script(lock_pid, script_path):
            return lock_pid
        return next((pid for pid in self._iter_python_script_pids(script_path)
                     if self._pid_matches_script(pid, script_path)), None)

    def _discover_running_script_pids(self, script_path: Path, fallback_path: Path | None = None) -> list[int]:
        fallback_path = fallback_path or script_path
        pids: list[int] = []
        lock_pid = self._read_pid_file(fallback_path)
        if isinstance(lock_pid, int):
            pids.append(lock_pid)
        pids.extend(self._iter_python_script_pids(script_path))
        return sorted(pid for pid in set(pids) if self._pid_matches_script(pid, script_path))

    def _terminate_pid(self, pid: int, *, label: str, timeout: float = 8.0) -> None:
        # A worker or dispatcher launched from Telegram must survive stopping the bot.
        try:
            process = psutil.Process(pid)
            if not self._pid_matches_script(pid, self.telegram_script_path):
                return
            process.terminate()
            process.wait(timeout=timeout)
        except psutil.NoSuchProcess:
            return
        except psutil.Error as exc:
            raise RuntimeError(f"Не удалось остановить {label}.") from exc

    def _pid_exists(self, pid: int) -> bool:
        if not isinstance(pid, int) or pid <= 0:
            return False
        if psutil is not None:
            try:
                proc = psutil.Process(pid)
                if not proc.is_running():
                    return False
                zombie_status = getattr(psutil, "STATUS_ZOMBIE", None)
                return not (zombie_status is not None and proc.status() == zombie_status)
            except Exception:
                pass
        if os.name == "nt":
            try:
                result = run_bounded(
                    ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                    capture_output=True,
                    check=False,
                    **self._windows_subprocess_kwargs(),
                )
            except Exception:
                return False
            output = self._decode_process_output(result.stdout or b"")
            if "No tasks are running" in output or "Информация:" in output:
                return False
            return f'"{pid}"' in output
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        return True

    def _windows_creation_flags(self, *, hide_window: bool = False) -> int:
        flags = 0
        if os.name != "nt":
            return flags
        flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        if hide_window:
            flags |= getattr(subprocess, "CREATE_NO_WINDOW", 0)
        return flags

    def _pid_matches_script(self, pid: int, script_path: Path, *, started_at: float | None = None) -> bool:
        """A saved PID can belong to another process after the worker exits."""
        if not self._pid_exists(pid) or psutil is None:
            return False
        try:
            proc = psutil.Process(pid)
            if started_at is not None and proc.create_time() > float(started_at) + 1:
                return False
            cmdline = proc.cmdline()
            if not cmdline or not re.fullmatch(r"pythonw?(?:\d+(?:\.\d+)*)?(?:\.exe)?", Path(cmdline[0]).name, re.I):
                return False
            script_resolved = script_path.resolve()
            proc_cwd = Path(proc.cwd()).resolve()
            for index, argument in enumerate(cmdline[1:], start=1):
                if argument == "-c":
                    return False
                if argument == "-m" and index + 1 < len(cmdline):
                    relative = script_resolved.relative_to(self.base_dir.resolve())
                    module_name = ".".join(relative.with_suffix("").parts)
                    return proc_cwd == self.base_dir.resolve() and cmdline[index + 1] == module_name
                if argument.startswith("-"):
                    continue
                candidate = Path(argument)
                if not candidate.is_absolute():
                    candidate = proc_cwd / candidate
                return candidate.resolve() == script_resolved
        except (OSError, ValueError, psutil.Error):
            return False
        return False

    def _get_process_status(self, *, pid_key: str, started_key: str, script_path: Path) -> WorkerStatus:
        state = self.get_control_state()
        pid = state.get(pid_key)
        started_at = state.get(started_key)
        if not isinstance(pid, int) or not self._pid_matches_script(pid, script_path, started_at=started_at):
            return WorkerStatus(running=False, pid=None, started_at=started_at)
        return WorkerStatus(running=True, pid=pid, started_at=started_at, command=[sys.executable, str(script_path)])

    def _launch_python_process(
        self,
        *,
        script_path: Path,
        stdout_path: Path | None,
        state_pid_key: str,
        state_started_key: str,
        extra_args: list[str] | None = None,
        hide_window: bool = True,
    ) -> WorkerStatus:
        cmd = [self._resolve_python_executable(prefer_windowless=hide_window), "-u", str(script_path), *(extra_args or [])]

        env = extend_env_with_site_packages(os.environ.copy())
        # The journal always reads the redirected stream as UTF-8.
        env["PYTHONIOENCODING"] = "utf-8"
        # The worker writes only its technical trace and startup errors to stdout.
        # Windows cannot rotate the file once a child inherits this handle.
        if stdout_path is not None:
            stdout_path.parent.mkdir(parents=True, exist_ok=True)
            rotate_if_full(stdout_path)
            env["YARA_WORKER_CAPTURED"] = "1"
        else:
            env.pop("YARA_WORKER_CAPTURED", None)
        env.setdefault("PYTHONUTF8", "1")
        env.setdefault("TG_DISABLE_NOTIFICATIONS", "0")
        env.setdefault("WORK_BROWSER_HEADLESS", "1")
        existing_pythonpath = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = str(self.base_dir) if not existing_pythonpath else f"{self.base_dir}{os.pathsep}{existing_pythonpath}"

        stream = stdout_path.open("a", encoding="utf-8") if stdout_path else nullcontext(subprocess.DEVNULL)
        with stream as stdout_handle:
            kwargs: dict[str, Any] = {
                "cwd": str(self.base_dir),
                "stdin": subprocess.DEVNULL,
                "stdout": stdout_handle,
                "stderr": subprocess.STDOUT,
                "env": env,
            }
            if os.name == "nt":
                kwargs.update(self._windows_subprocess_kwargs(hide_window=hide_window))
            else:
                kwargs["start_new_session"] = True

            process = subprocess.Popen(cmd, **kwargs)
        started_at = time.time()
        self.update_control_state({state_pid_key: process.pid, state_started_key: started_at})
        return WorkerStatus(running=True, pid=process.pid, started_at=started_at, command=cmd)

    def _clear_process_state(self, *, pid_key: str, started_key: str, extra_patch: dict[str, Any] | None = None) -> None:
        patch: dict[str, Any] = {pid_key: None, started_key: None}
        if extra_patch:
            patch.update(extra_patch)
        self.update_control_state(patch)

    def _terminate_process(
        self,
        *,
        pid_key: str,
        started_key: str,
        script_path: Path,
        label: str,
        timeout: float = 8.0,
        extra_clear_patch: dict[str, Any] | None = None,
    ) -> WorkerStatus:
        state = self.get_control_state()
        pid = state.get(pid_key)
        if not isinstance(pid, int) or not self._pid_matches_script(pid, script_path, started_at=state.get(started_key)):
            self._clear_process_state(pid_key=pid_key, started_key=started_key, extra_patch=extra_clear_patch)
            return WorkerStatus(running=False, pid=None)

        deadline = time.time() + timeout
        while time.time() < deadline:
            if not self._pid_matches_script(pid, script_path, started_at=state.get(started_key)):
                self._clear_process_state(pid_key=pid_key, started_key=started_key, extra_patch=extra_clear_patch)
                return WorkerStatus(running=False, pid=None)
            time.sleep(0.4)

        if os.name == "nt":
            result = run_bounded(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, check=False, **self._windows_subprocess_kwargs())
            output = (self._decode_process_output(result.stdout or b"") + "\n" + self._decode_process_output(result.stderr or b"")).strip()
            time.sleep(0.6)
            low = output.lower()
            if (not self._pid_exists(pid)) or ("не удается найти процесс" in low) or ("не найден" in low) or ("not found" in low):
                self._clear_process_state(pid_key=pid_key, started_key=started_key, extra_patch=extra_clear_patch)
                return WorkerStatus(running=False, pid=None)
            raise RuntimeError(f"Не удалось остановить {label} PID {pid} за {timeout:.1f} сек. Детали: {output or 'taskkill failed'}")

        os.kill(pid, signal.SIGTERM)
        time.sleep(0.6)
        if self._pid_exists(pid):
            raise RuntimeError(f"Не удалось остановить {label} PID {pid} за {timeout:.1f} сек.")
        self._clear_process_state(pid_key=pid_key, started_key=started_key, extra_patch=extra_clear_patch)
        return WorkerStatus(running=False, pid=None)

    def get_worker_status(self) -> WorkerStatus:
        return self._get_process_status(pid_key="last_run_pid", started_key="last_run_started_at", script_path=self.main_script_path)

    def wait_for_worker_exit(self, pid: int, started_at: float | None) -> bool:
        """Wait for the displayed worker only. Never hold a launch lock while waiting."""
        from yara_app.worker_queue import WorkerQueue

        status = self.get_worker_status()
        if not status.running or (status.pid, status.started_at) != (pid, started_at):
            return True
        try:
            WorkerQueue.wait_for_process(pid)
        except (psutil.Error, OSError):
            return False
        return True

    def get_telegram_bot_status(self) -> WorkerStatus:
        state = self.get_control_state()
        tracked_pid = state.get("telegram_bot_pid")
        started_at = state.get("telegram_bot_started_at")
        lock_exists = self.telegram_lock_path.exists()
        if not isinstance(tracked_pid, int) and not lock_exists:
            return WorkerStatus(running=False, pid=None, started_at=started_at)
        if isinstance(tracked_pid, int) and self._pid_matches_script(
                tracked_pid, self.telegram_script_path, started_at=started_at):
            return WorkerStatus(running=True, pid=tracked_pid, started_at=started_at,
                                command=[sys.executable, str(self.telegram_script_path)])
        live_pid = self._discover_running_script_pid(self.telegram_script_path, self.telegram_lock_path)
        if live_pid is None:
            if tracked_pid is not None:
                self._clear_process_state(pid_key="telegram_bot_pid", started_key="telegram_bot_started_at")
            return WorkerStatus(running=False, pid=None, started_at=started_at)
        started_at = time.time()
        self.update_control_state({"telegram_bot_pid": live_pid, "telegram_bot_started_at": started_at})
        return WorkerStatus(running=True, pid=live_pid, started_at=started_at, command=[sys.executable, str(self.telegram_script_path)])

    def _active_profile_name(self) -> str:
        state = self.get_control_state()
        active_name = str(state.get("active_profile") or "").strip()
        profiles = self._read_json(self.profiles_path, {})
        if not active_name and isinstance(profiles, dict) and profiles:
            active_name = next(iter(profiles.keys()))
        return active_name

    # start_worker() берёт профиль расписания. Для разовой отправки из окна или Telegram
    # вызывается start_profile_worker(profile_key), без переключения расписания.
    def start_worker(self) -> WorkerStatus:
        with file_lock(self.control_dir / 'worker_launch'):
            return self._start_worker_locked()

    def _start_worker_locked(self) -> WorkerStatus:
        self.recover_interrupted_restore()
        return self._start_profile_worker_locked(self._active_profile_name())

    def worker_queue(self):
        from yara_app.worker_queue import WorkerQueue
        return WorkerQueue(self)

    def resume_worker_queue(self):
        return self.worker_queue().kick()

    def resume_displayed_queue(self, expected_token: str) -> bool:
        """Продолжить только те ожидающие заявки, которые были показаны пользователю."""
        from yara_app.worker_queue import cancellation_token

        with file_lock(self.control_dir / 'worker_launch'):
            state = self.get_control_state()
            if state.get('stop_requested'):
                raise ValueError('Остановка ещё не завершена. Обновите состояние очереди.')
            if state.get('paused'):
                raise ValueError('Сначала снимите общую паузу.')
            waiting = self.worker_queue().read()['waiting']
            if not waiting or cancellation_token(waiting) != expected_token or self.get_worker_status().running:
                raise ValueError('Очередь уже изменилась. Откройте её заново.')
            if not self.resume_worker_queue():
                raise ValueError('Не удалось запустить очередь. Обновите приложение.')
            return True

    def _running_worker_profile(self, status: WorkerStatus) -> str | None:
        if not status.running or not status.pid or psutil is None:
            return None
        try:
            args = psutil.Process(status.pid).cmdline()
            script = self.main_script_path.resolve()
            for index, arg in enumerate(args):
                if Path(arg).resolve() == script:
                    return args[index + 1] if index + 1 < len(args) else self._active_profile_name()
        except (OSError, ValueError, psutil.Error):
            return None
        return None

    def get_profile_worker_status(self, profile_key: str) -> WorkerStatus:
        status = self.get_worker_status()
        return status if self._running_worker_profile(status) == profile_key else WorkerStatus(running=False, pid=None)

    def start_profile_worker(self, profile_key: str, *, ignore_cooldown: bool = False, requester_id: int | None = None) -> WorkerStatus:
        with file_lock(self.control_dir / 'worker_launch'):
            return self._start_profile_worker_locked(profile_key, ignore_cooldown=ignore_cooldown, requester_id=requester_id)

    def _start_profile_worker_locked(self, profile_key: str, *, ignore_cooldown: bool = False, requester_id: int | None = None) -> WorkerStatus:
        self.recover_interrupted_restore()
        profile = next((item for item in self.get_profiles() if item.key == profile_key), None)
        if profile is None:
            raise ValueError('Профиль не найден.')
        if not profile.enabled:
            raise ValueError('Администратор отключил этот профиль.')
        if profile.raw.get('duplicate_targets'):
            raise ValueError(DUPLICATE_RECIPIENTS)
        if self.get_control_state().get('paused'):
            raise ValueError('Администратор включил общую паузу. Запуск сейчас недоступен.')
        queue = self.worker_queue()
        queue.authorize(profile_key, requester_id)
        status = self.get_worker_status()
        if status.running and self._running_worker_profile(status) == profile_key:
            return status
        queue_data = queue.read()
        manual_login_pending = (self._bot_profile_root(profile_key) / 'browser' / LOGIN_PENDING).exists()
        if (status.running or queue_data['waiting'] or queue_data.get('current')
                or any(item['profile'] == profile_key for item in queue_data['awaiting_login'])
                or queue.needs_login(profile_key) and not manual_login_pending):
            position = queue.enqueue_locked(profile, ignore_cooldown=ignore_cooldown, requester=requester_id)
            if not queue.kick():
                raise RuntimeError('Заявка сохранена, но очередь не запустилась. Обновите приложение.')
            return WorkerStatus(running=False, pid=None, queued=True, queue_position=position)
        return self._start_worker_profile(profile_key, ignore_cooldown=ignore_cooldown)

    def stop_profile_worker(self, profile_key: str) -> WorkerStatus:
        with file_lock(self.control_dir / 'worker_launch'):
            return self._stop_profile_worker_locked(profile_key)

    @staticmethod
    def _check_displayed_worker(status, pid, started_at):
        from yara_app.worker_queue import valid_worker_identity

        if not valid_worker_identity(pid, started_at):
            raise StaleWorkerError('Не удалось определить время запуска. Обновите данные текущего задания.')
        if not status.running or (status.pid, status.started_at) != (pid, started_at):
            raise StaleWorkerError('Этот запуск уже завершился. Проверьте текущее задание.')

    def stop_displayed_worker(self, profile_key: str | None, pid: int, started_at: float | None) -> WorkerStatus:
        with file_lock(self.control_dir / 'worker_launch'):
            status = self.get_worker_status() if profile_key is None else self.get_profile_worker_status(profile_key)
            self._check_displayed_worker(status, pid, started_at)
            return self.stop_worker()

    def _stop_profile_worker_locked(self, profile_key: str) -> WorkerStatus:
        removed = self.worker_queue().cancel(profile_key)
        status = self.get_worker_status()
        if not status.running:
            return status
        if self._running_worker_profile(status) != profile_key:
            if removed:
                return WorkerStatus(running=False, pid=None)
            raise RuntimeError('Работает другой профиль. Его запуск не остановлен.')
        return self.stop_worker()

    def _start_worker_profile(self, active_profile: str, *, ignore_cooldown: bool = False,
                              boot_force: bool = False, queue_run_id: str | None = None) -> WorkerStatus:
        if not self.main_script_path.exists():
            raise FileNotFoundError(f"Main script not found: {self.main_script_path}")

        if (self._bot_profile_root(active_profile) / 'browser' / LOGIN_PENDING).exists():
            raise RuntimeError('Завершите ручной вход в TikTok и нажмите запуск ещё раз.')
        profile = next((item for item in self.get_profiles() if item.key == active_profile), None)
        if profile is None or not profile.enabled:
            raise ValueError('Профиль не найден или отключён администратором.')
        if profile.raw.get('duplicate_targets'):
            raise ValueError(DUPLICATE_RECIPIENTS)
        # Разовый запуск должен писать в свой журнал независимо от профиля расписания.
        worker_stdout = self._profile_logs_dir(active_profile) / WORKER_STDOUT_NAME
        self.update_control_state({"stop_requested": False, 'last_run_profile': active_profile})
        extra_args = [active_profile] if active_profile else []
        if ignore_cooldown:
            extra_args.append('--telegram-manual')
        if boot_force:
            extra_args.append('--startup-cooldown')
        if queue_run_id:
            extra_args.append(f'--queue-run-id={queue_run_id}')
        started = self._launch_python_process(
            script_path=self.main_script_path,
            stdout_path=worker_stdout,
            state_pid_key="last_run_pid",
            state_started_key="last_run_started_at",
            extra_args=extra_args or None,
            hide_window=True,
        )
        return started

    def start_telegram_bot(self) -> WorkerStatus:
        with file_lock(self.control_dir / 'telegram_launch'):
            return self._start_telegram_bot_locked()

    def _start_telegram_bot_locked(self) -> WorkerStatus:
        status = self.get_telegram_bot_status()
        if status.running:
            return status
        ready, reason = self.telegram_bot_ready()
        if not ready:
            raise RuntimeError(reason)
        if not self.telegram_script_path.exists():
            raise FileNotFoundError(f"Telegram script not found: {self.telegram_script_path}")

        stray_pid = self._discover_running_script_pid(self.telegram_script_path, self.telegram_lock_path)
        if stray_pid is not None:
            started_at = self.get_control_state().get("telegram_bot_started_at") or time.time()
            self.update_control_state({"telegram_bot_pid": stray_pid, "telegram_bot_started_at": started_at})
            return WorkerStatus(running=True, pid=stray_pid, started_at=started_at, command=[sys.executable, str(self.telegram_script_path)])

        self._refresh_runtime_paths()
        status = self._launch_python_process(
            script_path=self.telegram_script_path,
            # JournalHandler opens the bot log per event. Inheriting another
            # handle here would block rotation for the lifetime of the bot.
            stdout_path=None,
            state_pid_key="telegram_bot_pid",
            state_started_key="telegram_bot_started_at",
            hide_window=True,
        )
        return status

    def stop_worker(self, timeout: float = 8.0) -> WorkerStatus:
        self.update_control_state({"stop_requested": True})
        return self._terminate_process(
            pid_key="last_run_pid",
            started_key="last_run_started_at",
            script_path=self.main_script_path,
            label="worker",
            timeout=timeout,
            extra_clear_patch={"stop_requested": False},
        )

    def stop_telegram_bot(self, timeout: float = 8.0) -> WorkerStatus:
        with file_lock(self.control_dir / 'telegram_launch'):
            return self._stop_telegram_bot_locked(timeout)

    def _stop_telegram_bot_locked(self, timeout: float) -> WorkerStatus:
        if psutil is None:
            raise RuntimeError("Не удалось проверить процесс Telegram. Проверьте компоненты в диагностике.")
        state = self.get_control_state()
        tracked_pid = state.get("telegram_bot_pid") if isinstance(state.get("telegram_bot_pid"), int) else None
        pids = self._discover_running_script_pids(self.telegram_script_path, self.telegram_lock_path)
        if tracked_pid and tracked_pid not in pids and self._pid_matches_script(
                tracked_pid, self.telegram_script_path, started_at=state.get("telegram_bot_started_at")):
            pids.insert(0, tracked_pid)
        errors: list[str] = []
        for pid in sorted(set(pid for pid in pids if isinstance(pid, int) and pid > 0)):
            try:
                self._terminate_pid(pid, label="Telegram bot", timeout=timeout)
            except Exception as exc:  # noqa: BLE001
                errors.append(str(exc))
        if errors:
            raise RuntimeError("; ".join(errors))
        self._clear_pid_file(self.telegram_lock_path)
        self._clear_process_state(pid_key="telegram_bot_pid", started_key="telegram_bot_started_at")
        return WorkerStatus(running=False, pid=None)

    def _check_restart(self, expected, *, all_services, after_stop=False):
        if expected is None:  # Internal callers without a desktop confirmation.
            return
        from yara_app.worker_queue import cancellation_token

        status = self.get_worker_status()
        displayed = None if after_stop else expected.get('worker')
        if displayed is not None:
            if not isinstance(displayed, dict):
                raise StaleWorkerError('Обновите данные запуска перед перезапуском.')
            self._check_displayed_worker(status, displayed.get('pid'), displayed.get('started_at'))
        elif status.running:
            raise StaleWorkerError('Начался другой запуск. Перезапуск отменён.')
        try:
            queue = self.worker_queue().read()
        except (OSError, ValueError) as exc:
            raise QueueControlError('Не удалось проверить очередь. Перезапуск отменён.') from exc
        if all_services:
            jobs = queue['waiting'] + queue['awaiting_login']
            token = '' if after_stop else expected.get('cancel_token', '')
            if (cancellation_token(jobs) if jobs else '') != token:
                raise QueueControlError('Состав очереди изменился. Проверьте заявки перед перезапуском.')
        key = expected.get('profile_key')
        if (not key or key != self._active_profile_name()
                or expected.get('dry_run') is not bool(self.get_control_state().get('dry_run'))):
            raise ValueError('Профиль расписания или режим изменились. Обновите данные и повторите перезапуск.')
        self._check_displayed_launch(key, expected.get('launch_revision'))

    def _restart(self, expected, *, all_services):
        # A stale prompt must not interrupt another run. Check again after
        # stopping, since the schedule or mode can change during shutdown.
        with file_lock(self.control_dir / 'worker_launch'):
            self._check_restart(expected, all_services=all_services)
            if all_services:
                self.stop_all()
            else:
                self.stop_worker()
        time.sleep(0.8)
        with file_lock(self.control_dir / 'worker_launch'):
            self._check_restart(expected, all_services=all_services, after_stop=True)
            worker = self.start_worker()
        return self._start_services_with(worker) if all_services else worker

    def restart_worker(self, *, expected=None) -> WorkerStatus:
        return self._restart(expected, all_services=False)

    def start_all(self) -> dict[str, WorkerStatus | None]:
        return self._start_services_with(self.start_worker())

    def _start_services_with(self, worker: WorkerStatus) -> dict[str, WorkerStatus | None]:
        telegram: WorkerStatus | None = None
        ready, _reason = self.telegram_bot_ready()
        if ready:
            telegram = self.start_telegram_bot()
        return {"worker": worker, "telegram": telegram}

    def stop_all(self) -> dict[str, WorkerStatus]:
        stopped = {}
        failures = []

        def attempt(key, label, action):
            try:
                status = action()
                if key != 'queue':
                    if status.running:
                        raise RuntimeError('Процесс ещё работает.')
                    stopped[key] = status
            except Exception:
                failures.append(label)

        # «Остановить всё» завершает текущую работу. Задачи Windows остаются включёнными,
        # если пользователь отдельно не изменил расписание.
        with file_lock(self.control_dir / 'worker_launch'):
            # Отменяет также уже запущенное ожидание планировщика до окончания паузы.
            try:
                self._cancel_schedule_wait()
            except (OSError, ValueError, TimeoutError):
                failures.append('ожидание расписания')
            attempt('queue', 'очередь', lambda: self.worker_queue().cancel())
            attempt('worker', 'отправку', self.stop_worker)
            attempt('telegram', 'управление Telegram', self.stop_telegram_bot)
        if failures:
            message = f"Не удалось остановить {', '.join(failures)}. Проверьте состояние и повторите остановку."
            append_event(self.launcher_log_path, message, 'ERROR')
            raise PartialStopError(message)
        return stopped

    def restart_all(self, *, expected=None) -> dict[str, WorkerStatus | None]:
        return self._restart(expected, all_services=True)


    def render_status_text(self) -> str:
        """Return a compact human-readable runtime summary.

        Telegram control bot still calls this legacy formatter directly, so the
        adapter keeps it as a compatibility shim over the richer diagnostics API.
        """
        worker = self.get_worker_status()
        telegram = self.get_telegram_bot_status()
        profiles = self.get_profiles()
        state = self.get_control_state()
        message_stats = self.active_message_stats(profiles, state)
        active_profile = state.get("active_profile") or "—"
        worker_line = "🟢 running" if worker.running else "🔴 stopped"
        telegram_line = "🟢 running" if telegram.running else "🔴 stopped"
        paused_line = "⏸ yes" if state.get("paused") else "▶ no"
        return "\n".join(
            [
                "Состояние проекта",
                f"• Worker: {worker_line}",
                f"• Worker PID: {worker.pid or '—'}",
                f"• Telegram: {telegram_line}",
                f"• Telegram PID: {telegram.pid or '—'}",
                f"• Активный профиль: {active_profile}",
                f"• Пауза: {paused_line}",
                f"• Профилей: {len(profiles)}",
                f"• Сообщений профиля: {message_stats['count']}",
            ]
        )

    def render_profiles_page(self, page: int = 0, page_size: int = 6) -> tuple[str, list[ProfileEntry], int]:
        """Render a paginated profile list for Telegram control bot menus."""
        profiles = self.get_profiles()
        total_pages = max(1, (len(profiles) + page_size - 1) // page_size)
        page = max(0, min(page, total_pages - 1))
        start = page * page_size
        chunk = profiles[start : start + page_size]
        lines = [f"Профили · страница {page + 1}/{total_pages}"]
        if not chunk:
            lines.append("Профили не найдены.")
        for idx, profile in enumerate(chunk, start=start):
            icon = "🟢" if profile.active else "⚪"
            target_count = int(profile.raw.get("target_count", 0))
            lines.append(f"{idx + 1}. {icon} {profile.label} · targets: {target_count}")
        return "\n".join(lines), chunk, total_pages

    def render_messages_text(self) -> str:
        """Render legacy Telegram summary for the current message pool."""
        stats = self.get_message_pool_stats()
        lines = [
            "Пул сообщений",
            f"• Файл найден: {'да' if stats['exists'] else 'нет'}",
            f"• Сообщений: {stats['count']}",
        ]
        if stats["sample"]:
            lines.append("• Примеры:")
            lines.extend(f"  - {sample[:70]}" for sample in stats["sample"][:3])
        return "\n".join(lines)

    def render_diagnostics_text(self) -> str:
        """Render a short diagnostics summary for Telegram menus."""
        diag = self.diagnostics()
        lines = [
            "Диагностика",
            f"• База проекта: {diag['base_dir']}",
            f"• Worker: {'запущен' if diag['worker']['running'] else 'остановлен'}",
            f"• Telegram: {'запущен' if diag['telegram_bot']['running'] else 'остановлен'}",
            f"• Основной скрипт: {'ok' if diag['files']['main_script'] else 'missing'}",
            f"• Скрипт Telegram: {'ok' if diag['files']['telegram_script'] else 'missing'}",
            f"• control_state.json: {'ok' if diag['files']['control_state'] else 'missing'}",
            f"• profiles.json: {'ok' if diag['files']['profiles'] else 'missing'}",
            f"• Сообщений профиля: {diag['message_pool']['count']}",
            f"• Ошибок запуска: {len(diag['validation']['critical_errors'])}",
            f"• Предупреждений: {len(diag['validation']['warnings'])}",
            f"• Telegram ready: {'yes' if diag.get('telegram_ready') else 'no'}",
        ]
        return "\n".join(lines)
    def tail_file(self, path: Path, lines: int = 30) -> list[str]:
        return read_log_tail(path, lines)

    def dependency_report(self) -> dict[str, Any]:
        cached_at, cached_report = self._dependency_report_cache
        if cached_report and time.time() - cached_at < 120:
            return dict(cached_report)

        modules = [
            ("playwright", True, "Нужен для браузера TikTok и авторизации."),
            ("psutil", True, "Управляет процессами и очередью без вспышек cmd."),
            ("cryptography", True, "Шифрует профили и восстанавливает прежний ключ."),
            ("certifi", True, "Сертификаты для подключения к Telegram."),
        ]
        items: list[dict[str, Any]] = []
        for module_name, required, hint in modules:
            spec = importlib.util.find_spec(module_name)
            items.append({
                "module": module_name,
                "required": required,
                "installed": spec is not None,
                "hint": hint,
            })
        report = {
            "python": {
                "version": platform.python_version(),
                "executable": sys.executable,
                "platform": platform.platform(),
            },
            "modules": items,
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

    def clear_telegram_lock(self) -> None:
        self._clear_pid_file(self.telegram_lock_path)

    def reset_runtime_flags(self, *, expected_token=None) -> dict[str, Any]:
        with file_lock(self.control_dir / 'worker_launch'):
            return self._resume_locked(self.get_control_state(), reset_stop=True, expected_token=expected_token)

    def app_metadata(self) -> dict[str, Any]:
        build_info = self._read_json(self.base_dir / "BUILD_INFO.json", {})
        package_info = self._read_json(self.base_dir / "package.json", {})
        version = "2.3.0"
        if isinstance(package_info, dict):
            version = str(package_info.get("version") or version)
        # A compatible source update leaves the native shell package untouched.
        if isinstance(build_info, dict) and isinstance(build_info.get("version"), str):
            version = build_info["version"].strip() or version
        return {
            "name": "TikTok Heart",
            "version": version,
            "build": build_info.get("build") if isinstance(build_info, dict) else "",
            "notes": build_info.get("notes", []) if isinstance(build_info, dict) else [],
        }

    def live_status(self, *, defer_schedule: bool = False) -> dict[str, Any]:
        state = self.get_control_state()
        active_profile = str(state.get("active_profile") or "") or None
        worker = self.get_worker_status()
        telegram_status = self.get_telegram_bot_status()
        telegram_ready, telegram_reason = self.telegram_bot_ready()
        profiles = self.get_profiles()
        message_pool = self.active_message_stats(profiles, state)
        run = self.get_current_run_snapshot()
        if run['is_active'] or run.get('reason') == 'queue_interrupted' or not run['run_id']:
            run = display_run(self, run, self._running_worker_profile(worker) == run['profile_name'])
        return {
            "app": self.app_metadata(),
            "mode": "live",
            "worker_queue": self.worker_queue().snapshot(),
            "profile_login_confirmed": {profile.key: self.profile_login_confirmed(profile.key) for profile in profiles},
            "updated_at": time.time(),
            "base_dir": str(self.base_dir),
            "telegram_ready": telegram_ready,
            "telegram_ready_reason": telegram_reason,
            "worker": {
                "running": worker.running,
                "pid": worker.pid,
                "started_at": worker.started_at,
                "command": worker.command,
            },
            "telegram_bot": {
                "issue": polling_issue(self, telegram_status.pid if telegram_status.running else None),
                "running": telegram_status.running,
                "pid": telegram_status.pid,
                "started_at": telegram_status.started_at,
                "command": telegram_status.command,
            },
            "state": state,
            "profiles": {
                "revision": self._profile_list_revision(profiles, state),
                "total": len(profiles),
                "enabled": sum(1 for profile in profiles if profile.enabled),
                "active": sum(1 for profile in profiles if profile.active),
                # Populate the launch picker before the scheduler and detailed
                # recipient states are ready. Later live updates merge into the
                # full list and must not overwrite those details.
                **({"items": [
                    {"key": profile.key, "label": profile.label, "active": profile.active,
                     "enabled": profile.enabled, "target_count": profile.raw.get("target_count", 0)}
                    for profile in profiles
                ]} if defer_schedule else {}),
            },
            "message_pool": message_pool,
            "message_pool_details": message_pool,
            "browser_profile": self.browser_profile_live_status(active_profile),
            # Startup immediately follows this snapshot with full diagnostics.
            "worker_schedule": ({"state": "pending"} if defer_schedule
                                else self.get_worker_schedule_status_cached(max_age_seconds=180.0)),
            "run": run,
            "queue": self.queue_snapshot(active_profile),
        }

    def _remove_dir_inside_project(self, path: Path) -> int:
        if not path.exists() or not path.is_dir():
            return 0
        resolved_path = path.resolve()
        resolved_root = self.base_dir.resolve()
        try:
            resolved_path.relative_to(resolved_root)
        except ValueError as exc:
            raise ValueError(f"Refusing to remove path outside project: {resolved_path}") from exc
        size = self._dir_size_bytes(path)
        shutil.rmtree(path, ignore_errors=True)
        return size if not path.exists() else 0

    def clean_project_caches(self) -> dict[str, Any]:
        roots = [
            self.base_dir / "yara_app",
            self.base_dir / "tests",
            self.base_dir / "app_shell",
            self.base_dir / "scripts",
        ]
        removed: list[dict[str, Any]] = []
        freed_bytes = 0
        for path in (self.base_dir / ".pytest_cache", self.base_dir / "__pycache__"):
            size = self._remove_dir_inside_project(path)
            if size:
                freed_bytes += size
                removed.append({"path": str(path), "bytes": size})
        for root in roots:
            if not root.exists():
                continue
            candidates = [
                path for path in root.rglob("*")
                if path.is_dir() and path.name in {"__pycache__", ".pytest_cache"}
            ]
            candidates.sort(key=lambda item: len(item.parts), reverse=True)
            for path in candidates:
                size = self._remove_dir_inside_project(path)
                if size:
                    freed_bytes += size
                    removed.append({"path": str(path), "bytes": size})
        return {
            "removed_count": len(removed),
            "removed": removed,
            "freed_bytes": freed_bytes,
        }

    def run_maintenance(self, profile_key: str | None = None) -> dict[str, Any]:
        profile_root = self._bot_profile_root(profile_key)
        actions: list[dict[str, Any]] = []
        freed_bytes = 0

        caches = self.clean_project_caches()
        freed_bytes += int(caches.get("freed_bytes") or 0)
        actions.append({"name": "project_caches", "ok": True, **caches})

        try:
            compact = self.compact_browser_profile(profile_root.name, filter_cookies=True)
            freed_bytes += int(compact.get("freed_bytes") or 0)
            actions.append({"name": "browser_compact", "ok": True, **compact})
        except Exception as exc:  # noqa: BLE001
            actions.append({"name": "browser_compact", "ok": False, "error": str(exc)})

        try:
            backups = self.prune_browser_backups(profile_root.name, keep_latest=1)
            freed_bytes += int(backups.get("freed_bytes") or 0)
            actions.append({"name": "browser_backups", "ok": True, **backups})
        except Exception as exc:  # noqa: BLE001
            actions.append({"name": "browser_backups", "ok": False, "error": str(exc)})

        return {
            "profile_key": profile_root.name,
            "ok": all(bool(item.get("ok")) for item in actions),
            "actions": actions,
            "freed_bytes": freed_bytes,
            "browser_profile": self.browser_profile_summary(profile_root.name),
        }

    def worker_starter_self_test(self, *, no_browser: bool = True, diagnostic_only: bool = False,
                                 profile_key: str | None = None) -> dict[str, Any]:
        starter = self.base_dir / "scripts" / "start_worker_once.py"
        if not starter.exists():
            return {"ok": False, "error": f"Starter not found: {starter}", "starter": str(starter)}
        python = self._resolve_python_executable(prefer_windowless=False)
        env = extend_env_with_site_packages(os.environ.copy())
        env.setdefault("PYTHONIOENCODING", "utf-8")
        env.setdefault("PYTHONUTF8", "1")
        existing_pythonpath = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = str(self.base_dir) if not existing_pythonpath else f"{self.base_dir}{os.pathsep}{existing_pythonpath}"
        args = [python, str(starter), "--self-test"]
        if no_browser:
            args.append("--no-browser")
        if diagnostic_only:
            if not no_browser:
                raise ValueError('Диагностический самотест не открывает браузер.')
            args.append('--diagnostic-only')
            if profile_key:
                args.append('--profile=' + profile_key)
            env['PYTHONDONTWRITEBYTECODE'] = '1'
            env['TG_DISABLE_NOTIFICATIONS'] = '1'
        try:
            result = run_bounded(
                args,
                cwd=str(self.base_dir),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=90,
                check=False,
                env=env,
                **self._windows_subprocess_kwargs(hide_window=True),
            )
        except subprocess.TimeoutExpired as exc:
            return {
                "ok": False,
                "exit_code": None,
                "starter": str(starter),
                "error": f"Self-test timed out after {exc.timeout} seconds",
                "stdout": exc.stdout or "",
                "stderr": exc.stderr or "",
            }
        try:
            payload = json.loads(result.stdout or "{}")
        except Exception:
            payload = {}
        payload.update({
            "ok": result.returncode == 0 and bool(payload.get("ok", False)),
            "exit_code": result.returncode,
            "starter": str(starter),
            "stdout": result.stdout,
            "stderr": result.stderr,
        })
        return payload

    def _safe_json_check(self, path: Path) -> dict[str, Any]:
        return safe_json_check(path)

    def diagnostics(self) -> dict[str, Any]:
        return DesktopDiagnostics(self).collect()
