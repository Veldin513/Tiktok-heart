from __future__ import annotations

import hashlib
import json
import re
import shutil
import stat
import time
import zipfile
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from yara_app.project_adapter import ProjectAdapter

from yara_app.fileio import file_lock
from yara_app.profile_vault import (
    MAGIC,
    is_encrypted,
    new_auth_archive,
    protected_zip,
    sealed_browser_archive,
    session_member,
)
from yara_app.restore_transaction import MARKER, restore_staging

_LOGIN_MARKERS = ('session_validation.json', 'session_import_required.json', 'auth_backoff.json')
_DELIVERY_DIRS = {'target_send_guards', 'recipient_holds'}
_RUN_FILES = {'run_state.json', 'run_summary.json', 'run_history.jsonl', 'run_history.jsonl.pending'}


def _delivery_item(name: str) -> bool:
    name = name.casefold()
    return (name in _DELIVERY_DIRS
            or name.startswith(('last_send_', 'stats_')) and name.endswith('.txt'))


def _has_delivery_state(root: Path) -> bool:
    state = root / 'state'
    # A reviewed last guard leaves an empty directory. A missing directory can
    # instead mean the entire delivery state was lost while the journal survived.
    return state.is_dir() and any(_delivery_item(path.name) for path in state.iterdir())


def _log_channel(filename: str) -> str:
    # The pending file and rotations belong to the same journal as the main file.
    return re.sub(r'(?<=\.log)\.(?:pending|[0-9]+)$', '', filename.casefold())


def _local_logs(root: Path) -> set[str]:
    folder = root / 'logs'
    if not folder.is_dir():
        return set()
    return {_log_channel(path.name) for path in folder.iterdir()
            if path.is_file() and path.suffix.casefold() != '.lock' and path.stat().st_size}


def _has_run_records(root: Path) -> bool:
    for name in _RUN_FILES:
        try:
            if (root / 'artifacts' / name).stat().st_size:
                return True
        except FileNotFoundError:
            continue
    return False


def _partition_backups(paths: list[Path], keep_latest: int) -> tuple[list[Path], list[Path]]:
    """Apply the same retention order to browser directories and login archives."""
    backups = sorted(paths, key=lambda path: path.stat().st_mtime if path.exists() else 0, reverse=True)
    return backups[:keep_latest], backups[keep_latest:]


class BackupService:
    """Owns source/auth backup and restore flows for ProjectAdapter."""

    def __init__(self, adapter: ProjectAdapter) -> None:
        self.adapter = adapter

    @staticmethod
    def revision(path: Path) -> str:
        info = path.stat()
        return f'{info.st_mtime_ns}.{info.st_size}'

    def _profile_archives(self):
        folder = self.adapter.base_dir / 'backups' / 'auth'
        if not folder.is_dir() or folder.resolve() != self.adapter.base_dir.resolve() / 'backups' / 'auth':
            return
        pattern = re.compile(r'auth_backup_(.+)_([0-9]{8})_([0-9]{6})(?:_([0-9]+))?[.](?i:zip)')
        for path in folder.iterdir():
            match = pattern.fullmatch(path.name)
            if not match or path.is_symlink() or not path.is_file():
                continue
            info = path.stat()
            if info.st_nlink != 1:
                continue
            identity = (path.name, info.st_size, info.st_mtime_ns, info.st_ino)
            token = hashlib.sha256(repr(identity).encode()).hexdigest()
            yield path, token, match[1], info.st_mtime

    def profile_recovery_choices(self) -> list[dict]:
        try:
            entries = sorted(self._profile_archives(), key=lambda item: item[3], reverse=True)
        except OSError:
            return []
        return [{'id': token, 'profile': key, 'created': stamp} for _, token, key, stamp in entries]

    def read_profile_copy(self, token: str):
        """Read only the list from a locally created archive, without extracting the browser or account files."""
        from yara_app.paths import profile_directory
        from yara_app.profile_keys import ProtectionError, decode_profile_config
        from yara_app.profile_settings import legacy_profile_mapping

        selected = next((item for item in self._profile_archives() if item[1] == token), None)
        if not selected:
            raise ValueError('Копия изменилась или недоступна. Обновите список.')
        path, _, profile, _ = selected

        def unique_fields(pairs):
            # json.loads otherwise silently discards earlier profiles with the same key.
            record = dict(pairs)
            if len(record) != len(pairs):
                raise ValueError
            return record

        try:
            with protected_zip(self.adapter.base_dir, path) as archive:
                def load(name, limit):
                    info, = [entry for entry in archive.infolist() if entry.filename == name]
                    if info.file_size > limit or stat.S_ISLNK(info.external_attr >> 16):
                        raise ValueError
                    return json.loads(archive.read(info).decode('utf-8-sig'), object_pairs_hook=unique_fields)

                manifest = load('BACKUP_MANIFEST.json', 1024**2)
                if not isinstance(manifest, dict) or manifest.get('profile_key') != profile:
                    raise ValueError
                profiles = decode_profile_config(self.adapter.profiles_path, load('control/profiles.json', 16 * 1024**2))
            mapping = legacy_profile_mapping(profiles) if isinstance(profiles, list) else profiles
            if not isinstance(mapping, dict) or profile not in mapping:
                raise ValueError
            if len({key.casefold() for key in mapping}) != len(mapping):
                raise ValueError
            for key, record in mapping.items():
                profile_directory(self.adapter.base_dir, key)
                targets = record.get('targets', []) if isinstance(record, dict) else record
                if not isinstance(targets, list) or any(not isinstance(t, dict) or not t.get('name') for t in targets):
                    raise ValueError
        except ProtectionError:
            raise ValueError('Не удалось открыть зашифрованную копию. Проверьте доступ к прежнему ключу или выберите другую копию.') from None
        except (ValueError, KeyError, TypeError, OSError, RuntimeError, zipfile.BadZipFile, RecursionError):
            raise ValueError('В копии нет доступного списка профилей. Проверьте копию или выберите другую.') from None
        return profiles

    def auth_backup_files(self, profile_key: str) -> list[Path]:
        backup_dir = self.adapter.base_dir / "backups" / "auth"
        if not backup_dir.exists():
            return []
        # Для main нельзя показывать и удалять копии main_work.
        name = re.compile(rf"auth_backup_{re.escape(profile_key)}_[0-9]{{8}}_[0-9]{{6}}(?:_[0-9]+)?[.](?i:zip)")
        return [path for path in backup_dir.iterdir()
                if name.fullmatch(path.name) and not path.is_symlink() and path.is_file()]

    def auth_backup_by_name(self, profile_key: str, name: str) -> Path | None:
        backup_name = Path(str(name or "")).name
        if not backup_name:
            return None
        return {path.name: path for path in self.auth_backup_files(profile_key)}.get(backup_name)

    @staticmethod
    def safe_zip_name(name: str) -> bool:
        if not name or '\\' in name or ':' in name or '\x00' in name:
            return False
        try:
            pure = PurePosixPath(name)
        except Exception:
            return False
        if pure.is_absolute() or ".." in pure.parts:
            return False
        text = pure.as_posix()
        return bool(text and not text.startswith('/') and all(
            part and not part.endswith(('.', ' ')) for part in pure.parts))

    @staticmethod
    def auth_restore_policy(profile_key: str, *, include_global: bool = False) -> dict[str, tuple[str, ...]]:
        profile_prefix = f"profiles/{profile_key}/"
        allowed_profile = (
            f"{profile_prefix}browser/user_data/",
            f"{profile_prefix}state/",
            f"{profile_prefix}artifacts/",
            f"{profile_prefix}logs/",
        )
        allowed_global = (
            "message_pool.txt",
            ".env",
            ".env.local",
            "control/control_state.json",
            "control/profiles.json",
            "control/telegram_bot_v2.json",
            "control/ui_state.json",
        ) if include_global else ()
        return {"profile": allowed_profile, "global": allowed_global}

    def classify_auth_backup_member(
        self,
        member_name: str,
        profile_key: str,
        *,
        include_global: bool = False,
    ) -> str:
        if member_name == "BACKUP_MANIFEST.json":
            return "manifest"
        if not self.safe_zip_name(member_name):
            return "blocked"
        policy = self.auth_restore_policy(profile_key, include_global=include_global)
        if any(member_name.startswith(prefix) for prefix in policy["profile"]):
            return "profile"
        if member_name in policy["global"]:
            return "global"
        return "blocked"

    def validate_auth_backup(
        self,
        profile_key: str | None,
        backup_name: str,
        *,
        include_global: bool = False,
        deep: bool = False,
    ) -> dict[str, Any]:
        adapter = self.adapter
        profile_root = adapter._bot_profile_root(profile_key)
        backup = self.auth_backup_by_name(profile_root.name, backup_name)
        if backup is None:
            return {
                "ok": False,
                "profile_key": profile_root.name,
                "name": Path(str(backup_name or "")).name,
                "error": "Backup not found for selected profile",
            }

        manifest: dict[str, Any] = {}
        if not deep and is_encrypted(backup):
            # Rendering the browser card must not decrypt multi-gigabyte
            # backups. Full authentication/CRC checks happen before restore.
            with backup.open('rb') as stream:
                header = stream.read(len(MAGIC) + 32 + 12)
            return {'ok': len(header) == len(MAGIC) + 44 and backup.stat().st_size >= len(header) + 16,
                    'encrypted': True, 'verification': 'checked_before_restore', 'entry_count': 0,
                    'blocked_count': 0, 'manifest_profile': profile_root.name}
        entries: list[dict[str, Any]] = []
        blocked: list[str] = []
        profile_entries = 0
        has_browser = False
        global_entries = 0
        try:
            with protected_zip(self.adapter.base_dir, backup) as archive:
                infos = archive.infolist()
                if (len(infos) > 50000 or sum(info.file_size for info in infos) > 4 * 1024**3
                        or any(info.file_size > 1024**3 for info in infos)):
                    return {'ok': False, 'error': 'Архив превышает лимиты восстановления (50000 файлов, 4 ГБ).'}
                if any(stat.S_ISLNK(info.external_attr >> 16) for info in infos):
                    return {'ok': False, 'error': 'Архив содержит символические ссылки.'}
                if any(info.filename == 'BACKUP_MANIFEST.json' and info.file_size > 1024**2 for info in infos):
                    return {'ok': False, 'error': 'Манифест архива слишком большой.'}
                if deep:
                    first_bad = archive.testzip()
                    if first_bad:
                        return {
                            "ok": False,
                            "profile_key": profile_root.name,
                            "name": backup.name,
                            "path": str(backup),
                            "error": f"Corrupted zip member: {first_bad}",
                        }
                for info in archive.infolist():
                    name = info.filename
                    kind = self.classify_auth_backup_member(
                        name,
                        profile_root.name,
                        include_global=include_global,
                    )
                    if kind == "manifest":
                        try:
                            manifest = json.loads(archive.read(info).decode("utf-8"))
                            if not isinstance(manifest, dict):
                                manifest = {}
                        except Exception:
                            manifest = {}
                        continue
                    if info.is_dir():
                        continue
                    if kind == "blocked":
                        blocked.append(name)
                        continue
                    if kind == "profile":
                        profile_entries += 1
                        if name.startswith(f'profiles/{profile_root.name}/browser/user_data/'):
                            has_browser = True
                    elif kind == "global":
                        global_entries += 1
                    entries.append({"name": name, "kind": kind, "size": int(info.file_size or 0)})
        except zipfile.BadZipFile as exc:
            return {
                "ok": False,
                "profile_key": profile_root.name,
                "name": backup.name,
                "path": str(backup),
                "error": f"Invalid zip: {exc}",
            }

        manifest_profile = str(manifest.get("profile_key") or "")
        profile_match = not manifest_profile or manifest_profile == profile_root.name
        return {
            "ok": profile_match and bool(entries),
            "profile_key": profile_root.name,
            "name": backup.name,
            "path": str(backup),
            "size_bytes": backup.stat().st_size if backup.exists() else 0,
            "manifest": manifest,
            "manifest_profile": manifest_profile,
            "profile_match": profile_match,
            "entry_count": len(entries),
            "profile_entry_count": profile_entries,
            "has_browser": has_browser,
            "global_entry_count": global_entries,
            "blocked_count": len(blocked),
            "blocked": blocked[:20],
            "entries": entries[:30],
        }

    def restore_auth_backup(
        self,
        profile_key: str | None,
        backup_name: str,
        *,
        include_global: bool = False,
        expected_revision: str | None = None,
    ) -> dict[str, Any]:
        adapter = self.adapter
        profile_root = adapter._bot_profile_root(profile_key)
        worker = adapter.get_worker_status()
        if worker.running:
            raise RuntimeError("Дождитесь завершения отправки перед восстановлением входа.")

        backup = self.auth_backup_by_name(profile_root.name, backup_name)
        if backup is None:
            raise FileNotFoundError('Копия не найдена. Обновите список и выберите её заново.')

        revision = self.revision(backup)
        if expected_revision is not None and revision != expected_revision:
            raise ValueError('Копия изменилась. Обновите список и выберите её заново.')
        validation = self.validate_auth_backup(profile_root.name, backup.name, include_global=include_global, deep=True)
        if not validation.get("ok"):
            raise RuntimeError(str(validation.get("error") or "Backup validation failed"))

        if include_global and adapter.get_telegram_bot_status().running:
            raise RuntimeError('Остановите Telegram-бота перед восстановлением общих настроек.')
        pre_restore = self.create_auth_backup(profile_root.name)
        if pre_restore.get('error_count'):
            raise RuntimeError('Не удалось полностью сохранить текущий профиль. Восстановление отменено.')
        restored: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        preserved_count = 0
        # A missing guard can mean that the user already reviewed it. Never merge
        # an older snapshot into a live set of delivery records, even by filename.
        has_browser = validation['has_browser']
        live_runs = _has_run_records(profile_root)
        live_delivery = _has_delivery_state(profile_root)
        live_logs = _local_logs(profile_root)
        # Fully extract and CRC-check before touching the live profile. Then
        # replace each directory/file, retaining originals for rollback.
        with restore_staging(adapter.base_dir, profile_root.name, include_global) as transaction:
            staging = transaction.stage
            replacements: dict[Path, Path | None] = {}
            with protected_zip(self.adapter.base_dir, backup) as archive:
                for info in archive.infolist():
                    name = info.filename
                    if info.is_dir() or name == 'BACKUP_MANIFEST.json':
                        continue
                    kind = self.classify_auth_backup_member(name, profile_root.name, include_global=include_global)
                    if kind == 'blocked':
                        skipped.append({'name': name, 'reason': 'not_allowed'})
                        continue
                    relative = PurePosixPath(name)
                    destination = adapter.base_dir / relative
                    if destination.resolve() != destination.absolute():
                        raise ValueError('Путь восстановления содержит ссылку или перенаправление.')
                    root_rel = Path(*relative.parts)
                    if kind == 'profile':
                        components = relative.parts
                        area = components[2]
                        item = components[3].casefold()
                        if (area == 'state' and live_delivery and _delivery_item(item)
                                or area == 'state' and not has_browser and item in _LOGIN_MARKERS
                                or area == 'artifacts' and (live_runs if item in _RUN_FILES else destination.exists())
                                or area == 'logs' and _log_channel(item) in live_logs):
                            preserved_count += 1
                            continue
                        # Install missing delivery directories as units. Per-file locks
                        # would create them before commit, leaving an apparently reviewed
                        # guard after rollback. Never replace unrelated state files.
                        if area == 'browser' or (area == 'state' and item in _DELIVERY_DIRS):
                            root_rel = Path(*components[:4])
                    live_root = adapter.base_dir / root_rel
                    replacements[live_root] = staging / 'new' / root_rel
                    target = staging / 'new' / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(info) as src, target.open('wb') as dst:
                        shutil.copyfileobj(src, dst)
                    restored.append({'name': name, 'kind': kind, 'bytes': info.file_size})
            if self.revision(backup) != revision:
                raise ValueError('Копия изменилась во время восстановления.')
            # A restored browser must not inherit a later failed login, or a stale
            # positive login check. Missing markers participate in the same rollback.
            state_dir = profile_root / 'state'
            browser_restored = profile_root / 'browser/user_data' in replacements
            if browser_restored:
                for name in _LOGIN_MARKERS:
                    marker = state_dir / name
                    if marker.is_file() and marker not in replacements:
                        replacements[marker] = None
            transaction.install(replacements)

        return {
            "ok": True,
            "profile_key": profile_root.name,
            "name": backup.name,
            "restored_count": len(restored),
            "preserved_count": preserved_count,
            "browser_restored": browser_restored,
            "skipped_count": len(skipped),
            "restored": restored[:40],
            "skipped": skipped[:40],
            "pre_restore_backup": pre_restore,
            "validation": validation,
            "browser_profile": adapter.browser_profile_summary(profile_root.name),
        }

    def prune_auth_backups(
        self,
        profile_key: str | None = None,
        *,
        keep_latest: int = 1,
    ) -> dict[str, Any]:
        adapter = self.adapter
        profile_root = adapter._bot_profile_root(profile_key)
        keep_latest = max(0, int(keep_latest))
        kept, removable = _partition_backups(self.auth_backup_files(profile_root.name), keep_latest)
        removed: list[dict[str, Any]] = []
        freed_bytes = 0
        for backup in removable:
            try:
                size = backup.stat().st_size
                backup.unlink()
            except OSError as exc:
                removed.append({"name": backup.name, "path": str(backup), "ok": False, "error": str(exc)})
                continue
            freed_bytes += size
            removed.append({"name": backup.name, "path": str(backup), "ok": True, "bytes": size})
        return {
            "profile_key": profile_root.name,
            "keep_latest": keep_latest,
            "kept": [{"name": path.name, "path": str(path)} for path in kept if path.exists()],
            "removed_count": sum(1 for item in removed if item.get("ok")),
            "removed": removed,
            "freed_bytes": freed_bytes,
            "backup_bytes": sum(path.stat().st_size for path in self.auth_backup_files(profile_root.name) if path.exists()),
        }

    def delete_selected_backups(self, profile_key: str | None, selections: list[dict[str, Any]]) -> dict[str, Any]:
        adapter = self.adapter
        profile_root = adapter._bot_profile_root(profile_key)
        browser_dir = profile_root / "browser"
        browser_backups = {path.name: path for path in adapter._browser_backup_dirs(browser_dir)}
        auth_backups = {path.name: path for path in self.auth_backup_files(profile_root.name)}
        removed: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        freed_bytes = 0

        for item in selections:
            kind = str(item.get("kind") or "").strip().lower()
            name = Path(str(item.get("name") or "")).name
            if not name:
                skipped.append({"kind": kind, "name": name, "reason": "empty_name"})
                continue
            if kind == "auth":
                target = auth_backups.get(name)
            elif kind == "browser":
                target = browser_backups.get(name)
            else:
                target = None
            if target is None:
                skipped.append({"kind": kind, "name": name, "reason": "not_found_or_not_allowed"})
                continue

            try:
                if kind == 'auth' and item.get('revision') is not None and item['revision'] != self.revision(target):
                    skipped.append({'kind': kind, 'name': name, 'reason': 'changed'})
                    continue
                size = target.stat().st_size if target.is_file() else adapter._dir_size_bytes(target)
                if target.is_dir():
                    adapter._remove_profile_path_for_compact(target, browser_dir)
                else:
                    target.unlink()
            except OSError as exc:
                skipped.append({"kind": kind, "name": name, "reason": str(exc)})
                continue

            if not target.exists():
                freed_bytes += size
                removed.append({"kind": kind, "name": name, "path": str(target), "bytes": size})
            else:
                skipped.append({"kind": kind, "name": name, "reason": "delete_failed"})

        return {
            "profile_key": profile_root.name,
            "removed_count": len(removed),
            "skipped_count": len(skipped),
            "removed": removed,
            "skipped": skipped,
            "freed_bytes": freed_bytes,
            "browser_profile": adapter.browser_profile_summary(profile_root.name),
        }

    def prune_browser_backups(
        self,
        profile_key: str | None = None,
        *,
        keep_latest: int = 1,
    ) -> dict[str, Any]:
        adapter = self.adapter
        profile_root = adapter._bot_profile_root(profile_key)
        browser_dir = profile_root / "browser"
        keep_latest = max(0, int(keep_latest))
        kept, removable = _partition_backups(adapter._browser_backup_dirs(browser_dir), keep_latest)

        removed: list[dict[str, Any]] = []
        freed_bytes = 0
        for backup in removable:
            size = adapter._dir_size_bytes(backup)
            adapter._remove_profile_path_for_compact(backup, browser_dir)
            if not backup.exists():
                freed_bytes += size
                removed.append({"name": backup.name, "path": str(backup), "bytes": size})

        return {
            "profile_key": profile_root.name,
            "browser_dir": str(browser_dir),
            "keep_latest": keep_latest,
            "kept": [{"name": path.name, "path": str(path)} for path in kept if path.exists()],
            "removed_count": len(removed),
            "removed": removed,
            "freed_bytes": freed_bytes,
            "backup_bytes": sum(adapter._dir_size_bytes(path) for path in adapter._browser_backup_dirs(browser_dir)),
            "size_bytes": adapter._dir_size_bytes(browser_dir / "user_data"),
        }

    def create_public_project_backup(self) -> dict[str, Any]:
        adapter = self.adapter
        backup_dir = adapter.base_dir / "backups" / "project"
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        target = backup_dir / f"tiktok_heart_public_source_{stamp}.zip"
        counter = 1
        while target.exists():
            target = backup_dir / f"tiktok_heart_public_source_{stamp}_{counter}.zip"
            counter += 1

        root_files = {
            ".env.example",
            ".gitattributes",
            ".gitignore",
            "BUILD_INFO.json",
            "UPDATE_MANIFEST.json",
            "LICENSE",
            "README.md",
            "INSTALL.md",
            "Install.bat",
            "SECURITY.md",
            "recover_profiles.vbs",
            "package.json",
            "package-lock.json",
            "pyproject.toml",
            "pytest.ini",
            "requirements.txt",
            "requirements-desktop.txt",
            "requirements-dev.txt",
            "start_app.bat",
            "start_app.vbs",
        }
        included_roots = {"app_shell", "assets", "control", "docs", "scripts", "src-tauri", "tests", "yara_app"}
        blocked_roots = {
            ".git",
            ".pytest_cache",
            ".ruff_cache",
            ".venv",
            ".runtime",
            "backups",
            "logs",
            "node_modules",
            "profiles",
            "release",
            "src-tauri/target",
            "src-tauri/gen",
        }
        blocked_names = {"__pycache__"}
        blocked_suffixes = {
            ".pyc",
            ".pyo",
            ".pyd",
            ".log",
            ".tmp",
            ".bak",
            ".zip",
            ".7z",
            ".rar",
            ".msi",
            ".exe",
            ".db",
            ".sqlite",
            ".ldb",
            ".pma",
        }

        def is_blocked(path: Path) -> bool:
            rel = path.relative_to(adapter.base_dir).as_posix()
            parts = rel.split("/")
            if (path.is_symlink() or path.is_junction() or path.name.casefold() == "message_pool.txt"
                    or path.name.casefold().startswith(".env") and rel != ".env.example"):
                return True
            if any(name in blocked_names for name in parts):
                return True
            return any(rel == root or rel.startswith(f"{root}/") for root in blocked_roots)

        def is_allowed(path: Path) -> bool:
            rel = path.relative_to(adapter.base_dir).as_posix()
            parts = rel.split("/")
            if is_blocked(path):
                return False
            if parts[0] == "control":
                return path.name.endswith(".example.json") or path.name == ".gitkeep"
            if path.name in root_files:
                return True
            if parts[0] not in included_roots:
                return False
            return path.suffix.lower() not in blocked_suffixes

        def iter_source_files() -> list[Path]:
            roots = [adapter.base_dir / name for name in sorted(root_files | included_roots)]
            files: list[Path] = []
            for root in roots:
                if not root.exists() or is_blocked(root):
                    continue
                if root.is_file():
                    if is_allowed(root):
                        files.append(root)
                    continue
                pending = [root]
                while pending:
                    current = pending.pop()
                    try:
                        children = list(current.iterdir())
                    except OSError:
                        continue
                    for child in children:
                        if is_blocked(child):
                            continue
                        try:
                            if child.is_dir():
                                pending.append(child)
                            elif child.is_file() and is_allowed(child):
                                files.append(child)
                        except OSError:
                            continue
            return files

        included_count = 0
        with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
            for path in sorted(iter_source_files()):
                archive.write(path, path.relative_to(adapter.base_dir).as_posix())
                included_count += 1

        return {
            "path": str(target),
            "name": target.name,
            "size_bytes": target.stat().st_size,
            "included_count": included_count,
            "excluded": sorted(blocked_roots),
        }

    def create_auth_backup(self, profile_key: str | None = None) -> dict[str, Any]:
        # Имя до секунды. Одновременные запросы не должны заменить готовую копию.
        with file_lock(self.adapter.control_dir / 'auth_backup'):
            return self._create_auth_backup_locked(profile_key)

    def _create_auth_backup_locked(self, profile_key: str | None) -> dict[str, Any]:
        adapter = self.adapter
        profile_root = adapter._bot_profile_root(profile_key)
        backup_dir = adapter.base_dir / "backups" / "auth"
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        target = backup_dir / f"auth_backup_{profile_root.name}_{stamp}.zip"
        counter = 1
        while target.exists():
            target = backup_dir / f"auth_backup_{profile_root.name}_{stamp}_{counter}.zip"
            counter += 1

        cache_dir_names = {
            "BrowserMetrics",
            "Cache",
            "CacheStorage",
            "Code Cache",
            "Crashpad",
            "DawnGraphiteCache",
            "DawnWebGPUCache",
            "GPUCache",
            "GrShaderCache",
            "Media Cache",
            "OptimizationGuidePredictionModels",
            "Safe Browsing",
            "ScriptCache",
            "ShaderCache",
            "component_crx_cache",
            "pnacl",
        }
        excluded_dirs = {name.casefold() for name in cache_dir_names}
        skip_suffixes = {".log", ".tmp", ".bak", ".pma", ".lock"}
        roots = [
            profile_root / "browser" / "user_data",
            profile_root / "state",
            profile_root / "artifacts",
            profile_root / "logs",
            adapter.control_dir,
        ]
        root_files = [
            adapter.message_pool_path,
            adapter.base_dir / ".env",
            adapter.base_dir / ".env.local",
        ]
        errors: list[dict[str, str]] = []
        included_count = 0

        def should_include(path: Path) -> bool:
            if path == adapter.control_dir / MARKER:
                return False
            try:
                parts = path.relative_to(profile_root / "browser" / "user_data").parts
            except ValueError:
                parts = ()
            if any(part.casefold() in excluded_dirs for part in parts):
                return False
            # LevelDB journals can contain the most recent session changes.
            # A browser debug log is not part of the session.
            if parts and session_member(('user_data', *parts)) and path.suffix.casefold() in {'.log', '.bak'}:
                return True
            # Keep the profile journal with its pending records. Browser and control logs stay excluded.
            if path.parent == profile_root / 'logs' and path.suffix.casefold() == '.log':
                return True
            # Файлы блокировок не содержат данных профиля и заняты при создании копии.
            return path.name.casefold() != 'lock' and path.suffix.lower() not in skip_suffixes

        def source_files(root: Path, *, browser_data: bool):
            if root.is_symlink() or root.is_junction():
                raise ValueError('Вместо папки профиля найдена ссылка. Создание копии отменено.')
            for child in sorted(root.iterdir()):
                if browser_data and child.name.casefold() in excluded_dirs:
                    continue
                if child.is_symlink() or child.is_junction():
                    raise ValueError('В профиле найдена ссылка. Создание копии отменено.')
                if child.is_dir():
                    yield from source_files(child, browser_data=browser_data)
                elif child.is_file():
                    yield child

        def add_file(archive: zipfile.ZipFile, path: Path) -> bool:
            if not path.exists() or not path.is_file() or not should_include(path):
                return False
            if path.is_symlink() or path.stat().st_nlink != 1:
                raise ValueError('Вместо файла профиля найдена ссылка. Создание копии отменено.')
            try:
                archive.write(path, path.relative_to(adapter.base_dir).as_posix())
                return True
            except Exception as exc:  # noqa: BLE001
                errors.append({"path": str(path), "error": str(exc)})
                return False

        worker = adapter.get_worker_status()
        telegram = adapter.get_telegram_bot_status()
        with new_auth_archive(adapter.base_dir, target) as archive:
            manifest = {
                "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "profile_key": profile_root.name,
                "sensitive": True,
                "contains": [
                    "Chromium authorization profile without heavy caches",
                    "profile state/artifacts/logs",
                    "runtime control JSON",
                    "message pool",
                    ".env files when present",
                ],
                "worker_running": bool(worker.running),
                "telegram_running": bool(telegram.running),
                "note": "Keep this archive private. It can contain cookies, Telegram config, and local state.",
                "excluded_cache_dirs": sorted(cache_dir_names),
            }
            archive.writestr("BACKUP_MANIFEST.json", json.dumps(manifest, ensure_ascii=False, indent=2))
            included_count += 1
            browser = profile_root / 'browser'
            # A compact vault leaves the Chrome marker and cache directories
            # in place. The journal, not Default's existence, chooses the source.
            with sealed_browser_archive(browser) as source:
                if source is not None:
                    for info in source.infolist():
                        if info.is_dir() or not info.filename.startswith('user_data/'):
                            continue
                        if any(part.casefold() in excluded_dirs for part in PurePosixPath(info.filename).parts):
                            continue
                        name = f'profiles/{profile_root.name}/browser/{info.filename}'
                        with source.open(info) as inp, archive.open(name, 'w') as out:
                            shutil.copyfileobj(inp, out, 1024 * 1024)
                        included_count += 1
                for root in roots:
                    if not root.exists():
                        continue
                    if root.is_file():
                        if add_file(archive, root):
                            included_count += 1
                        continue
                    for path in source_files(root, browser_data=root == browser / 'user_data'):
                        if add_file(archive, path):
                            included_count += 1
            for path in root_files:
                if add_file(archive, path):
                    included_count += 1

        return {
            "path": str(target),
            "name": target.name,
            "profile_key": profile_root.name,
            "size_bytes": target.stat().st_size,
            "included_count": included_count,
            "error_count": len(errors),
            "errors": errors[:20],
            "worker_running": bool(worker.running),
            "telegram_running": bool(telegram.running),
        }
