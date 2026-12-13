"""Opt-in source updates from one GitHub project. No shell, extraction or dependency installs."""
from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import re
import stat
import tempfile
import time
from contextlib import contextmanager, nullcontext, suppress
from pathlib import Path

from yara_app.fileio import file_lock

MANIFEST = "UPDATE_MANIFEST.json"
_BUILD = "BUILD_INFO.json"
_RESTORE = "release/source_updates/restore.json"
_RAW_ROOT = "/Veldin513/Tiktok-heart/main/"
_FILE_LIMIT = 2 * 1024 * 1024
_TOTAL_LIMIT = 12 * 1024 * 1024
_INDEX_LIMIT = 64 * 1024
_ANCHORS = {_BUILD, "app_shell/server.py", "app_shell/web/index.html", "yara_app/__init__.py"}
_SOURCE = re.compile(
    r"(?:(?:yara_app(?:/ttbot)?|scripts)/[a-z_][a-z0-9_]{0,80}\.py"
    r"|app_shell/web/[a-z_][a-z0-9_-]{0,80}\.(?:css|html|js))"
)
_DIGEST = re.compile(r"[a-f0-9]{64}")
_VERSION = re.compile(r"(?:0|[1-9]\d{0,5})(?:\.(?:0|[1-9]\d{0,5})){2}", re.ASCII)
_restart: set[Path] = set()


class UpdateError(ValueError):
    """User-facing text only. Never return local paths, file contents or network responses."""


class _MissingUpdate(UpdateError):
    pass


@contextmanager
def _safe_errors():
    try:
        yield
    except UpdateError:
        raise
    except (ValueError, RecursionError, TypeError, KeyError):
        raise UpdateError("Не удалось проверить формат обновления или резервной копии.") from None
    except OSError:
        raise UpdateError("Не удалось прочитать или записать исходники. Проверьте доступ к папке приложения.") from None


def _download(name: str, limit: int) -> bytes:
    # HTTPSConnection uses system trust roots and never follows redirects or sends browser credentials.
    conn = http.client.HTTPSConnection("raw.githubusercontent.com", timeout=10)
    try:
        conn.request("GET", _RAW_ROOT + name, headers={"User-Agent": "TikTok-Heart-Updater"})
        with conn.getresponse() as response:
            if response.status == 404 and name == MANIFEST:
                raise _MissingUpdate("На GitHub ещё нет манифеста обновления.")
            if response.status != 200:
                raise UpdateError("GitHub не предоставил файл обновления. Попробуйте позже.")
            data = response.read(limit + 1)
            if len(data) > limit:
                raise UpdateError("Размер обновления превышает допустимый.")
            return data
    except (OSError, http.client.HTTPException):
        raise UpdateError("Нет связи с GitHub. Проверьте подключение и повторите попытку.") from None
    finally:
        conn.close()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _normalized(data: bytes) -> bytes:
    # Source ZIPs and Windows checkouts can differ only in line endings.
    return data.replace(b"\r\n", b"\n")


def _version(data: bytes) -> str:
    build = json.loads(data)
    if not isinstance(build, dict) or not _VERSION.fullmatch(str(build.get("version"))):
        raise UpdateError("Не удалось определить версию приложения.")
    return build["version"]


def _order(version: str) -> tuple[int, ...]:
    return tuple(map(int, version.split(".")))


def _path(root: Path, name: str) -> Path:
    path = root
    for part in name.split("/"):
        path /= part
        try:
            meta = path.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(meta.st_mode) or getattr(meta, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise UpdateError("Ссылки и перенаправленные папки нельзя обновлять автоматически.")
        if not stat.S_ISDIR(meta.st_mode) and (not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1):
            raise UpdateError("Неподдерживаемый тип файла в папке приложения.")
    return path


def _read(path: Path, limit: int = _FILE_LIMIT) -> bytes:
    with path.open("rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise UpdateError("Слишком большой файл приложения.")
    return data


def _pairs(items: list) -> dict:
    obj = dict(items)
    if len(obj) != len(items):
        raise UpdateError("Манифест содержит повторяющиеся поля.")
    return obj


def _parse(raw: bytes) -> dict:
    doc = json.loads(raw, object_pairs_hook=_pairs)
    if (
        not isinstance(doc, dict)
        or set(doc) != {"schema", "version", "platform", "files"}
        or doc["schema"] != 1
        or not _VERSION.fullmatch(str(doc["version"]))
        or not _DIGEST.fullmatch(str(doc["platform"]))
        or not isinstance(doc["files"], dict)
        or not _ANCHORS.issubset(doc["files"])
        or len(doc["files"]) > 256
    ):
        raise UpdateError("Неподдерживаемый формат обновления.")
    for name, digest in doc["files"].items():
        if (
            (name not in _ANCHORS and not _SOURCE.fullmatch(name))
            or re.fullmatch(r"con|aux|nul|prn|com[0-9]|lpt[0-9]", Path(name).stem)
            or not isinstance(digest, str)
            or not _DIGEST.fullmatch(digest)
        ):
            raise UpdateError("Манифест содержит недопустимый путь или контрольную сумму.")
    return doc


def _serialize(doc: dict) -> bytes:
    return (json.dumps(doc, sort_keys=True, indent=2) + "\n").encode()


def _read_sources(root: Path, doc: dict) -> dict[str, bytes]:
    result = {}
    size = 0
    for name, expected in doc["files"].items():
        path = _path(root, name)
        if not path.is_file():
            raise UpdateError("Исходники неполны. Обновите приложение вручную.")
        data = _read(path)
        size += len(data)
        if size > _TOTAL_LIMIT or _sha(_normalized(data)) != expected:
            raise UpdateError("В исходниках есть локальные изменения. Автоматическая замена отменена.")
        result[name] = data
    if _version(result[_BUILD]) != doc["version"]:
        raise UpdateError("Версия исходников не совпадает с манифестом.")
    return result


def _write(path: Path, data: bytes) -> None:
    fd, name = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        with suppress(OSError):
            Path(name).unlink()


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _unpack(data: str) -> bytes:
    return base64.b64decode(data, validate=True)


def _backup(root: Path) -> tuple[dict, dict, dict, str] | None:
    path = _path(root, _RESTORE)
    if not path.exists():
        return None
    raw = _read(path, 2 * _TOTAL_LIMIT)
    backup = json.loads(raw, object_pairs_hook=_pairs)
    if not isinstance(backup, dict):
        raise UpdateError("Некорректная копия исходников.")
    old = _parse(_unpack(backup["from"]))
    new = _parse(_unpack(backup["to"]))
    saved = backup["sources"]
    if (
        not isinstance(saved, dict)
        or saved.keys() != old["files"].keys()
        or not old["files"].keys() <= new["files"].keys()
        or _order(old["version"]) >= _order(new["version"])
        or old["platform"] != new["platform"]
    ):
        raise UpdateError("Некорректный состав резервной копии.")
    return backup, old, new, _sha(raw)


def _status(root: Path, message: str = "") -> dict:
    result = {
        "current_version": _version(_read(_path(root, _BUILD))),
        "available_version": "",
        "install_token": "",
        "rollback_version": "",
        "rollback_token": "",
        "message": message,
        "restart_required": root in _restart,
    }
    backup = _backup(root)
    if backup and not result["restart_required"] and not (root / ".git").exists():
        _, old, new, token = backup
        result.update(rollback_version=old["version"], rollback_token=token)
        path = _path(root, MANIFEST)
        # A manual rollback replaces BUILD_INFO first but commits the manifest last.
        # Older updaters could already have deleted new modules before restoring the build.
        if (
            result["current_version"] != new["version"]
            or not path.exists()
            or _parse(_read(path, _INDEX_LIMIT)) != new
            or any(not _path(root, name).exists() for name in new["files"].keys() - old["files"].keys())
        ):
            result["message"] = "Предыдущая операция прервана. Восстановите исходники из копии."
    if result["restart_required"] and not message:
        result["message"] = "Перезапустите приложение, чтобы применить изменения."
    return result


def update_status(root: Path) -> dict:
    """Local only. No startup or background network checks."""
    with _safe_errors():
        return _status(Path(root).resolve())


def _plan(root: Path, old: dict, new: dict) -> dict:
    if (root / ".git").exists():
        raise UpdateError("Для этой папки используйте обновление через Git.")
    if old["platform"] != new["platform"] or not old["files"].keys() <= new["files"].keys():
        raise UpdateError("Для этой версии нужна ручная установка по инструкции в INSTALL.md.")
    if _order(new["version"]) <= _order(old["version"]):
        raise UpdateError("Более новой версии нет.")
    sources = _read_sources(root, old)
    for name in new["files"].keys() - old["files"].keys():
        path = _path(root, name)
        if path.exists() or not path.parent.is_dir():
            raise UpdateError("Новые файлы конфликтуют с локальными. Обновите вручную.")
    return sources


def _token(old: bytes, new: bytes) -> str:
    return _sha(old + b"\x00" + new)


def check_update(root: Path) -> dict:
    with _safe_errors():
        root = Path(root).resolve()
        status = _status(root)
        if status["restart_required"] or status["message"]:
            return status
        try:
            latest = _download(MANIFEST, _INDEX_LIMIT)
        except _MissingUpdate as exc:
            return {**status, "message": str(exc)}
        new = _parse(latest)
        current = status["current_version"]
        if _order(new["version"]) <= _order(current):
            status["message"] = "На GitHub нет более новой версии."
            return status
        status["available_version"] = new["version"]
        path = _path(root, MANIFEST)
        if not path.is_file():
            status["message"] = "Нет локального манифеста. Обновите вручную по инструкции в INSTALL.md."
            return status
        local = _read(path, _INDEX_LIMIT)
        try:
            _plan(root, _parse(local), new)
        except UpdateError as exc:
            status["message"] = str(exc)
            return status
        status.update(install_token=_token(local, latest), message="Перед установкой будет сохранена копия исходников.")
        return status


def _fetch_files(new: dict, sources: dict) -> dict[str, bytes]:
    deadline = time.monotonic() + 60
    changes = {}
    total = 0
    for name, expected in new["files"].items():
        data = sources.get(name)
        if data is None or _sha(_normalized(data)) != expected:
            if time.monotonic() > deadline:
                raise UpdateError("Загрузка занимает слишком много времени. Повторите позже.")
            data = _normalized(_download(name, _FILE_LIMIT))
            if _sha(data) != expected or (name == _BUILD and _version(data) != new["version"]):
                raise UpdateError("Загруженные файлы не совпадают с манифестом. Повторите проверку.")
            changes[name] = data
        total += len(data)
        if total > _TOTAL_LIMIT:
            raise UpdateError("Слишком большое обновление. Установите его вручную.")
    return changes


def _restore(root: Path, token: str) -> None:
    saved = _backup(root)
    if not saved or token != saved[3]:
        raise UpdateError("Копия изменилась. Повторите проверку.")
    backup, old, new, _ = saved
    # A previous process may have crashed at any point in the replacement loop.
    manifest = _path(root, MANIFEST)
    if _parse(_read(manifest, _INDEX_LIMIT)) not in (old, new):
        raise UpdateError("Текущая установка не соответствует резервной копии.")
    previous = {}
    for name, expected in old["files"].items():
        data = _unpack(backup["sources"][name])
        if len(data) > _FILE_LIMIT or _sha(_normalized(data)) != expected:
            raise UpdateError("Контрольная сумма резервной копии неверна.")
        previous[name] = data
    if _version(previous[_BUILD]) != old["version"]:
        raise UpdateError("Версия резервной копии не совпадает с манифестом.")
    actions = {}
    for name, expected in new["files"].items():
        path = _path(root, name)
        if name not in previous and not path.exists():
            continue
        digest = _sha(_normalized(_read(path)))
        if digest == old["files"].get(name):
            continue
        if digest != expected:
            raise UpdateError("После обновления исходники изменились. Автоматический откат отменён.")
        actions[name] = expected
    # Restore importers before deleting added modules. BUILD_INFO is the on-disk
    # signal that manual rollback began, independent of manifest key ordering.
    for name in sorted(actions, key=lambda item: (item != _BUILD, item not in previous)):
        expected = actions[name]
        path = _path(root, name)
        if _sha(_normalized(_read(path))) != expected:
            raise UpdateError("Исходники изменились во время восстановления.")
        if name in previous:
            _write(path, previous[name])
        else:
            path.unlink()
    _read_sources(root, old)
    _write(manifest, _unpack(backup["from"]))
    _path(root, _RESTORE).unlink()


def _guard(root: Path, token: str) -> None:
    if root in _restart:
        raise UpdateError("Сначала перезапустите приложение.")
    if not isinstance(token, str) or not _DIGEST.fullmatch(token):
        raise UpdateError("Сначала проверьте обновления.")
    if (root / ".git").exists():
        raise UpdateError("Папка Git. Используйте Git для управления версиями.")


def install_update(root: Path, token: str, *, before_write=nullcontext) -> dict:
    with _safe_errors():
        root = Path(root).resolve()
        _guard(root, token)
        restore = _path(root, _RESTORE)
        _path(root, _RESTORE + ".lock")
        with file_lock(restore, timeout=1):
            _guard(root, token)
            if _status(root)["message"]:
                raise UpdateError("Сначала завершите восстановление.")
            manifest = _path(root, MANIFEST)
            local = _read(manifest, _INDEX_LIMIT)
            latest = _download(MANIFEST, _INDEX_LIMIT)
            if token != _token(local, latest):
                raise UpdateError("Версия изменилась. Повторите проверку.")
            old, new = _parse(local), _parse(latest)
            changes = _fetch_files(new, _plan(root, old, new))
            # The scheduler lock belongs only around disk changes, never the download.
            with before_write():
                sources = _plan(root, old, new)
                if _read(manifest, _INDEX_LIMIT) != local:
                    raise UpdateError("Установка изменилась. Проверьте обновления снова.")
                backup = _serialize({
                    "from": _b64(local), "to": _b64(latest),
                    "sources": {name: _b64(data) for name, data in sources.items()},
                })
                _write(restore, backup)
                try:
                    for name, data in changes.items():
                        path = _path(root, name)
                        if (name in sources and _read(path) != sources[name]) or (name not in sources and path.exists()):
                            raise UpdateError("Папка приложения изменилась во время установки.")
                        _write(path, data)
                    _read_sources(root, new)
                    _write(manifest, latest)
                except (OSError, ValueError):
                    try:
                        _restore(root, _sha(backup))
                    except (OSError, ValueError):
                        raise UpdateError("Установка прервана. Проверьте доступ к папке и выполните откат.") from None
                    raise UpdateError("Установка не удалась. Прежняя версия восстановлена.") from None
                _restart.add(root)
                return _status(root, "Обновление установлено. Перезапустите приложение.")


def rollback_update(root: Path, token: str) -> dict:
    with _safe_errors():
        root = Path(root).resolve()
        _guard(root, token)
        restore = _path(root, _RESTORE)
        _path(root, _RESTORE + ".lock")
        with file_lock(restore, timeout=1):
            _guard(root, token)
            _restore(root, token)
            _restart.add(root)
            return _status(root, "Прежняя версия восстановлена. Перезапустите приложение.")
