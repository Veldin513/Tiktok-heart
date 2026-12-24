"""Local Chrome profile discovery, staged data import and cache management."""
from __future__ import annotations

import os
import shutil
import sqlite3
import time
from contextlib import closing, suppress
from pathlib import Path
from typing import Any

import psutil

from yara_app.native_login import LOGIN_PENDING, browser_lease, uses_google_chrome
from yara_app.processes import run_bounded
from yara_app.project_types import WorkerBusyError
from yara_app.runtime_paths import browser_profile_needs_recovery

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


class ChromeStorage:
    """Local filesystem operations. Sign-in, locking and recovery stay in ProjectAdapter."""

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

        def remove(path: Path, kind: str) -> None:
            size = self._remove_profile_path_for_compact(path, user_data_dir)
            if size:
                removed.append({"path": str(path), "bytes": size, "type": kind})

        for base_dir in (default_dir, user_data_dir):
            for name in CHROMIUM_COMPACT_DIRS:
                # Site/service-worker storage may hold device and session state.
                if name != "Service Worker":
                    remove(base_dir / name, "dir")
            for name in CHROMIUM_COMPACT_FILES:
                remove(base_dir / name, "file")

        indexeddb_dir = default_dir / "IndexedDB"
        dedicated = uses_google_chrome(user_data_dir)
        if indexeddb_dir.exists() and not dedicated:
            for item in indexeddb_dir.iterdir():
                if not self._is_tiktok_storage_name(item.name):
                    remove(item, "indexeddb")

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
            **self._cleanup_summary(removed),
            "size_bytes": self._dir_size_bytes(user_data_dir),
            "cookies": cookie_results,
        }
