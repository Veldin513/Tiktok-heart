from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import nullcontext, suppress
from pathlib import Path
from typing import Any

import psutil

from yara_app.backups import BackupService
from yara_app.chrome_storage import ChromeStorage
from yara_app.desktop_diagnostics import ProjectDiagnostics
from yara_app.fileio import atomic_write_text, file_lock, missing_file, read_json
from yara_app.journal_writer import AUTH_DEBUG_LOG_NAME, LOG_NAME, WORKER_STDOUT_NAME, append_event, login_action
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
from yara_app.processes import RuntimeProcesses, run_bounded
from yara_app.profile_management import ProfileManagement
from yara_app.profile_settings import (
    first_profile_key,
    is_archived,
    legacy_profile_mapping,
    profile_record,
    recovery_defaults,
)
from yara_app.project_types import (
    DamagedSettings,
    PartialStopError,
    ProfileEntry,
    QueueControlError,
    StaleWorkerError,
    WorkerBusyError,
    WorkerStatus,
)
from yara_app.restore_transaction import MARKER as RESTORE_MARKER
from yara_app.restore_transaction import RestorePending, RestoreTransaction
from yara_app.run_overview import RunOverview
from yara_app.runtime_paths import browser_profile_needs_recovery, extend_env_with_site_packages
from yara_app.scheduler import WorkerScheduleService
from yara_app.ttbot.models import DUPLICATE_RECIPIENTS

CONTROL_DIR_NAME = "control"
CONTROL_STATE_NAME = "control_state.json"
PROFILES_NAME = "profiles.json"
MESSAGE_POOL_NAME = "message_pool.txt"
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
WORKER_SCHEDULE_TASK_NAME = "Yara TikTok Worker"


class ProjectAdapter(ProfileManagement, ChromeStorage, RuntimeProcesses, RunOverview, ProjectDiagnostics):
    """Project runtime adapter for the web shell, worker and Telegram control.

    Each domain shares one instance with the same project paths, caches and locks.
    Startup, recovery and cross-service operations are coordinated here.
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
        return first_profile_key(self._read_json(self.profiles_path, {}), "default")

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
                    state = self._default_state(first_profile_key(profiles, 'default'))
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
                    active = state.get('active_profile')
                    if active not in profiles or is_archived(profiles[active]):
                        state['active_profile'] = first_profile_key(profiles, 'default')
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
        with file_lock(self.control_state_path):
            state = self._read_json(self.control_state_path, None)
            if not isinstance(state, dict):
                if not missing_file(self.control_state_path):
                    raise DamagedSettings(self.control_state_path)
                state = {}
            defaults = self._default_state(state.get('active_profile') or first_profile_key(profiles, 'default'))
            if not state.get('active_profile') or any(key not in state for key in defaults):
                merged = {**defaults, **state}
                if not state.get('active_profile'):
                    merged['active_profile'] = defaults['active_profile']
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
        first_profile = state.get("active_profile") or first_profile_key(self._read_json(self.profiles_path, {}), "default")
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

    def _bot_profile_root(self, profile_key: str | None = None) -> Path:
        key = str(profile_key or self._active_profile_name() or "default").strip() or "default"
        from yara_app.paths import profile_directory
        return profile_directory(self.base_dir, key)

    def begin_dedicated_login(self, bot_profile_key: str | None = None) -> dict[str, Any]:
        profile_root = self._bot_profile_root(bot_profile_key)
        browser_dir = profile_root / 'browser'
        with login_action(profile_root, 'открыть Chrome для входа', 'Начат вход через отдельный Chrome.'), browser_lease(browser_dir):
            # Archive and login serialize on the browser lease. Recheck the selection under it.
            profile_record(self._read_json(self.profiles_path, {}), profile_root.name)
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
            if not missing_file(self.profiles_path):  # Standalone import can precede initial setup.
                profile_record(self._read_json(self.profiles_path, {}), root.name)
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

    def create_public_project_backup(self) -> dict[str, Any]:
        return self.backups.create_public_project_backup()

    def create_auth_backup(self, profile_key: str | None = None) -> dict[str, Any]:
        return self.backups.create_auth_backup(profile_key)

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

    def _active_profile_name(self) -> str:
        state = self.get_control_state()
        active_name = str(state.get("active_profile") or "").strip()
        if active_name:
            return active_name
        return first_profile_key(self._read_json(self.profiles_path, {}))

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
        if not status.running or not status.pid:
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
        """Return the compact runtime summary for legacy callers."""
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

    def clear_telegram_lock(self) -> None:
        self._clear_pid_file(self.telegram_lock_path)

    def reset_runtime_flags(self, *, expected_token=None) -> dict[str, Any]:
        with file_lock(self.control_dir / 'worker_launch'):
            return self._resume_locked(self.get_control_state(), reset_stop=True, expected_token=expected_token)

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

    def _project_cache_dirs(self) -> Iterator[Path]:
        yield self.base_dir / ".pytest_cache"
        yield self.base_dir / "__pycache__"
        for name in ("yara_app", "tests", "app_shell", "scripts"):
            root = self.base_dir / name
            if root.exists():
                candidates = (
                    path for path in root.rglob("*")
                    if path.name in {"__pycache__", ".pytest_cache"} and path.is_dir()
                )
                yield from sorted(candidates, key=lambda path: len(path.parts), reverse=True)

    def clean_project_caches(self) -> dict[str, Any]:
        removed: list[dict[str, Any]] = []
        for path in self._project_cache_dirs():
            size = self._remove_dir_inside_project(path)
            if size:
                removed.append({"path": str(path), "bytes": size})
        return self._cleanup_summary(removed)

    @staticmethod
    def _cleanup_summary(removed: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "removed_count": len(removed),
            "removed": removed,
            "freed_bytes": sum(item["bytes"] for item in removed),
        }

    def run_maintenance(self, profile_key: str | None = None) -> dict[str, Any]:
        profile = self._bot_profile_root(profile_key).name
        caches = self.clean_project_caches()
        actions = [{"name": "project_caches", "ok": True, **caches}]
        freed_bytes = int(caches.get("freed_bytes") or 0)
        for name, operation, options in (
            ("browser_compact", self.compact_browser_profile, {"filter_cookies": True}),
            ("browser_backups", self.prune_browser_backups, {"keep_latest": 1}),
        ):
            try:
                result = operation(profile, **options)
                freed_bytes += int(result.get("freed_bytes") or 0)
                actions.append({"name": name, "ok": True, **result})
            except Exception as exc:  # noqa: BLE001
                actions.append({"name": name, "ok": False, "error": str(exc)})

        return {
            "profile_key": profile,
            "ok": all(bool(item.get("ok")) for item in actions),
            "actions": actions,
            "freed_bytes": freed_bytes,
            "browser_profile": self.browser_profile_summary(profile),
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
