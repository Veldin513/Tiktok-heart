"""Authenticated legacy profile archives and machine-bound browser sessions.

An open journal makes working files authoritative after a crash. A sealing or
restoring journal makes the verified archive authoritative. Never replace a
working session with an older archive just because the process was interrupted.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import shutil
import stat
import tempfile
import zipfile
from contextlib import contextmanager, suppress
from pathlib import Path, PurePosixPath

from yara_app.fileio import atomic_write_text, file_lock
from yara_app.profile_keys import ProfileProtection, ProtectionError, key_id

logger = logging.getLogger(__name__)
MAGIC = b'TTHV001\n'
CHUNK = 1024 * 1024
LIMIT = 8 * 1024 ** 3
JOURNAL = '.vault-open.json'
STATUS = '.vault-status.json'
EXCLUDED = {JOURNAL, STATUS, '.vault-error.json', '.browser_session.lock', '.session_import.lock'}


@contextmanager
def private_temp():
    # Do not touch the previous account's key store or create a directory
    # for every spool. Large archives use a temporary delete-on-close file.
    with tempfile.SpooledTemporaryFile(max_size=8 * CHUNK) as handle:
        yield handle


def is_encrypted(path):
    with Path(path).open('rb') as handle:
        return handle.read(len(MAGIC)) == MAGIC


def encrypt_file(plain, destination, key, purpose):
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    destination = Path(destination)
    nonce = secrets.token_bytes(12)
    header = MAGIC + key_id(key).encode() + nonce
    cipher = Cipher(algorithms.AES(key), modes.GCM(nonce)).encryptor()
    cipher.authenticate_additional_data(header + purpose.encode())
    fd, name = tempfile.mkstemp(dir=destination.parent, prefix='.vault_', suffix='.tmp')
    temporary = Path(name)
    try:
        plain.seek(0)
        with os.fdopen(fd, 'wb') as output:
            output.write(header)
            while block := plain.read(CHUNK):
                output.write(cipher.update(block))
            output.write(cipher.finalize())
            output.write(cipher.tag)
            output.flush()
            os.fsync(output.fileno())
        # Verify the saved ciphertext and tag before publishing it. Compare
        # hashes so a write error cannot lead to deleting the original files.
        with private_temp() as verified:
            decrypt_file(temporary, verified, key, purpose)
            plain.seek(0)
            if hashlib.file_digest(plain, 'sha256').digest() != hashlib.file_digest(verified, 'sha256').digest():
                raise ProtectionError('Проверка зашифрованного файла не пройдена. Исходные файлы сохранены.')
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def decrypt_file(source, output, key, purpose):
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    try:
        with Path(source).open('rb') as handle:
            size = os.fstat(handle.fileno()).st_size
            header = handle.read(len(MAGIC) + 32 + 12)
            if (not header.startswith(MAGIC) or header[len(MAGIC):len(MAGIC) + 32] != key_id(key).encode()
                    or not len(header) + 16 <= size <= LIMIT):
                raise ValueError('header')
            handle.seek(-16, os.SEEK_END)
            tag = handle.read(16)
            cipher = Cipher(algorithms.AES(key), modes.GCM(header[-12:], tag)).decryptor()
            cipher.authenticate_additional_data(header + purpose.encode())
            handle.seek(len(header))
            remaining = size - len(header) - 16
            while remaining:
                block = handle.read(min(CHUNK, remaining))
                if not block:
                    raise ValueError('truncated')
                output.write(cipher.update(block))
                remaining -= len(block)
            output.write(cipher.finalize())
        output.seek(0)  # No caller sees or extracts data until tag validation.
    except Exception:
        output.seek(0)
        output.truncate()
        raise ProtectionError('Профиль или ключ не прошёл проверку. Зашифрованные данные сохранены.') from None


@contextmanager
def protected_zip(root, path, purpose='auth-backup'):
    if not is_encrypted(path):
        with zipfile.ZipFile(path) as archive:
            yield archive
    else:
        with private_temp() as plain:
            decrypt_file(path, plain, ProfileProtection(root).key(), purpose)
            with zipfile.ZipFile(plain) as archive:
                yield archive


@contextmanager
def new_auth_archive(root, destination):
    """Публикуем копию только после закрытия ZIP и проверки шифрования."""
    manager = ProfileProtection(root)
    with file_lock(manager.path):
        key = manager.key() if manager.config() else None
        if key is not None:
            # При сбое даже незавершённый ZIP не попадает в каталог резервных копий.
            with private_temp() as plain:
                with zipfile.ZipFile(plain, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
                    yield archive
                encrypt_file(plain, destination, key, 'auth-backup')
        else:
            with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False, suffix='.tmp') as tmp:
                staged = Path(tmp.name)
            try:
                with zipfile.ZipFile(staged, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
                    yield archive
                os.replace(staged, destination)
            finally:
                staged.unlink(missing_ok=True)


def manager_for_browser(browser):
    browser = Path(browser).resolve()
    if browser.name != 'browser' or browser.parent.parent.name != 'profiles':
        return None
    manager = ProfileProtection(browser.parents[2])
    if manager.config():
        return manager
    if vault_path(browser).exists():
        raise ProtectionError('Настройки защиты сеанса не найдены. Восстановите прежние настройки для этого профиля.')
    return None


def vault_path(browser):
    return Path(browser).parent / 'browser.heart-vault'


def _journal(browser):
    path = browser / JOURNAL
    try:
        data = json.loads(path.read_text()) if path.exists() else {}
        if data and data.get('phase') not in {'open', 'sealing', 'restoring'}:
            raise ValueError('phase')
        return data
    except Exception:
        raise ProtectionError('Запись защиты повреждена. Файлы сохранены; используйте восстановление.') from None


def _payload(browser):
    return [p for p in browser.iterdir() if p.name not in EXCLUDED]


def _reject_link(path):
    attributes = getattr(path.lstat(), 'st_file_attributes', 0)
    if path.is_symlink() or attributes & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400):
        raise ProtectionError('Профиль содержит ссылку на другую папку. Файлы оставлены без изменений.')


def _remove_payload(browser):
    base = browser.resolve()
    for child in _payload(browser):
        _reject_link(child)
        target = child.resolve()
        if not target.is_relative_to(base) or target == base:
            raise ProtectionError('Небезопасный путь. Исходные файлы сохранены.')
        for nested in child.rglob('*') if child.is_dir() else []:
            _reject_link(nested)
        if child.is_dir():
            shutil.rmtree(child)
        else:
            child.unlink()


def _archive_entries(archive):
    from yara_app.backups import BackupService
    infos = archive.infolist()
    if len(infos) > 100000 or sum(i.file_size for i in infos) > LIMIT:
        raise ProtectionError('Архив профиля превышает допустимый размер.')
    seen = set()
    reserved = {'CON', 'PRN', 'AUX', 'NUL', *(f'COM{i}' for i in range(1, 10)), *(f'LPT{i}' for i in range(1, 10))}
    for info in infos:
        parts = PurePosixPath(info.filename).parts
        if (not BackupService.safe_zip_name(info.filename) or not parts or parts[0] in EXCLUDED
                or any(part.split('.')[0].upper() in reserved for part in parts)
                or stat.S_ISLNK(info.external_attr >> 16) or info.filename.casefold() in seen):
            raise ProtectionError('Небезопасный архив. Исходный профиль не изменён.')
        if archive.comment == _SESSION_SCOPE and (info.is_dir() or not session_member(parts)):
            raise ProtectionError('Недопустимый файл в архиве сеанса.')
        seen.add(info.filename.casefold())
    return infos


# The ZIP comment is covered by the existing authenticated envelope. Old full
# archives deliberately have no scope marker and are read in full on migration.
_SESSION_SCOPE = b'tiktok-heart/browser/session-v2'
_SESSION_DIRS = {
    'network', 'local storage', 'session storage', 'indexeddb', 'sessions',
    'webstorage', 'file system', 'databases', 'shared_proto_db', 'blob_storage',
    'storage', 'extension state', 'local extension settings', 'sync extension settings',
}
_SESSION_FILES = {
    'cookies', 'extension cookies', 'login data', 'login data for account', 'web data',
    'account web data', 'preferences', 'secure preferences', 'transportsecurity',
    'current session', 'current tabs', 'last session', 'last tabs', 'trust tokens',
    'network persistent state', 'sharedstorage',
    'reporting and nel', 'origin bound certs', 'token service', 'account preferences',
}
_CACHES = {'cache', 'code cache', 'gpucache', 'cachestorage', 'scriptcache', 'media cache'}


def _session_root(name):
    return name == 'user_data' or name.startswith('user_data_before_chrome_import_')


def session_member(parts):
    """Classify a session member without ever walking Chromium's cache directories."""
    root, *rest = (part.casefold() for part in parts)
    if not _session_root(root) or not rest:
        return False
    if len(rest) == 1:
        return rest[0] in {'local state', 'local state.bak'}
    directory, name, *subpath = rest
    if directory != 'default' or any(part in _CACHES for part in subpath):
        return False
    if name == 'service worker':
        return len(subpath) > 1 and subpath[0] == 'database'
    if subpath:
        return name in _SESSION_DIRS
    return name in _SESSION_FILES or any(
        name.removesuffix(ext) in _SESSION_FILES for ext in ('-wal', '-shm', '-journal', '.bak')
    )


def _session_files(browser):
    """Enumerate allowlisted files, checking each parent before descending into it."""
    files = {}

    def visit(folder, parts):
        for path in folder.iterdir():
            member = (*parts, path.name)
            lower = tuple(part.casefold() for part in member)
            if not parts:
                descend = _session_root(lower[0])
            elif len(parts) == 1:
                descend = lower[1] == 'default'
            elif len(parts) == 2:
                descend = lower[2] in _SESSION_DIRS or lower[2] == 'service worker'
            elif lower[2] == 'service worker' and len(parts) == 3:
                descend = lower[3] == 'database'
            else:
                descend = lower[-1] not in _CACHES
            selected = session_member(member)
            if not descend and not selected:
                continue
            _reject_link(path)
            if descend and path.is_dir():
                visit(path, member)
            elif selected and path.is_file() and path.stat().st_nlink == 1:
                files['/'.join(member)] = path
            else:
                raise ProtectionError('Неожиданный файл или ссылка в сеансе. Файлы сохранены.')

    visit(browser, ())
    return files


def _checked_member(browser, name):
    """Do not resolve a path through an existing symlink or Windows junction."""
    path = browser
    for part in PurePosixPath(name).parts:
        path /= part
        try:
            _reject_link(path)
        except FileNotFoundError:
            continue
        if path.is_file() and path.stat().st_nlink != 1:
            raise ProtectionError('В сеансе есть ссылка на файл. Исходные данные сохранены.')
    return path


def _restore_session(browser, archive, infos, phase, *, compact):
    # A previous interruption may have left complete files, or a prefix of
    # the file being copied. Validate all conflicts before writing anything.
    existing = _session_files(browser) if compact else {}
    names = {info.filename for info in infos}
    if existing.keys() - names:
        raise ProtectionError('Найдены другие файлы сеанса. Автоматическая замена отменена.')
    todo = []
    for info in infos:
        path = _checked_member(browser, info.filename)
        if not path.exists():
            todo.append((info, None))
            continue
        if info.is_dir() and path.is_dir():
            continue
        if phase not in {'sealing', 'restoring'} or not path.is_file():
            raise ProtectionError('Рядом с архивом появился другой файл. Исходные данные сохранены.')
        size = path.stat().st_size
        if size > info.file_size or (size < info.file_size and phase != 'restoring'):
            raise ProtectionError('Файл сеанса изменился. Автоматическая замена отменена.')
        with path.open('rb') as current, archive.open(info) as saved:
            while block := current.read(CHUNK):
                if saved.read(len(block)) != block:
                    raise ProtectionError('Файл сеанса изменился. Автоматическая замена отменена.')
        if size != info.file_size:
            todo.append((info, size))

    atomic_write_text(browser / JOURNAL, json.dumps({'phase': 'restoring'}))
    for info, offset in todo:
        path = _checked_member(browser, info.filename)
        if info.is_dir():
            path.mkdir(parents=True, exist_ok=True)
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        with archive.open(info) as source, path.open('xb' if offset is None else 'r+b') as output:
            if offset is not None:
                if output.seek(0, os.SEEK_END) != offset:
                    raise ProtectionError('Файл сеанса изменился во время восстановления.')
                source.seek(offset)
            shutil.copyfileobj(source, output, CHUNK)
    atomic_write_text(browser / JOURNAL, json.dumps({'phase': 'open'}))


def _digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').digest()


# Only in-process, for a browser whose archive authenticated during this lease.
# Store file hashes, never a key, plaintext, or an untrusted on-disk manifest.
_OPENED: dict[Path, tuple[str, bytes, dict[str, bytes] | None]] = {}


def _archive_hashes(archive, infos):
    result = {}
    for info in infos:
        with archive.open(info) as source:
            result[info.filename] = hashlib.file_digest(source, 'sha256').digest()
    return result


def _same_session(vault, key, purpose, files):
    opened = _OPENED.pop(vault, None)
    if opened is not None:
        identity, digest, manifest = opened
        if key_id(key) != identity or not vault.exists() or _digest(vault) != digest:
            raise ProtectionError('Архив или ключ сменился во время работы. Исходные данные сохранены.')
        # Legacy archives have no manifest. Repack once, without a second
        # decryption of the full browser cache into a temporary file.
        return manifest == files
    if not vault.exists():
        return False
    # Another process may have opened this session, or the previous owner
    # crashed. Authenticate the archive before trusting the file contents.
    with private_temp() as plain:
        decrypt_file(vault, plain, key, purpose)
        with zipfile.ZipFile(plain) as archive:
            if archive.comment != _SESSION_SCOPE:
                return False
            return _archive_hashes(archive, _archive_entries(archive)) == files


def _seal_session(browser, manager, phase, metadata):
    paths = _session_files(browser)
    vault = vault_path(browser)
    if not phase and vault.exists():
        if paths:
            raise ProtectionError('Рядом с архивом появились новые файлы сеанса. Оба варианта сохранены.')
        return True
    if not paths and not vault.exists():
        return False
    if len(paths) > 100000 or sum(p.stat().st_size for p in paths.values()) > LIMIT - CHUNK:
        raise ProtectionError('Сеанс слишком большой для защиты. Исходные файлы сохранены.')
    key = manager.key()
    purpose = 'browser:' + browser.parent.name
    hashes = {name: _digest(path) for name, path in paths.items()}
    if not phase:
        atomic_write_text(browser / JOURNAL, json.dumps({'phase': 'open'}))
    if not _same_session(vault, key, purpose, hashes):
        with private_temp() as plain:
            with zipfile.ZipFile(plain, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=1) as archive:
                archive.comment = _SESSION_SCOPE
                for name, path in paths.items():
                    archive.write(path, name)
            with zipfile.ZipFile(plain) as archive:
                if _archive_hashes(archive, _archive_entries(archive)) != hashes:
                    raise ProtectionError('Сеанс изменился при упаковке. Исходные файлы сохранены.')
            encrypt_file(plain, vault, key, purpose)
    metadata['scope'] = 'session'
    status = browser / STATUS
    content = json.dumps(metadata)
    if not status.exists() or status.read_bytes() != content.encode():
        atomic_write_text(status, content)
    atomic_write_text(browser / JOURNAL, json.dumps({'phase': 'sealing'}))
    # Never recursively remove a data directory in compact mode. New files
    # created after the snapshot remain in place and trigger a conflict.
    for name in paths:
        path = _checked_member(browser, name)
        if _digest(path) != hashes[name]:
            raise ProtectionError('Файл сеанса изменился после упаковки. Обе версии сохранены.')
        path.unlink()
    (browser / JOURNAL).unlink()
    (browser / '.vault-error.json').unlink(missing_ok=True)
    return True


def _browser_path(browser):
    browser = Path(browser)
    for path in (browser.parent.parent, browser.parent, browser, vault_path(browser), browser / JOURNAL, browser / STATUS):
        with suppress(FileNotFoundError):
            _reject_link(path)
    return browser.resolve()


@contextmanager
def sealed_browser_archive(browser):
    """Private backups use the authoritative copy, without opening the working session."""
    browser = _browser_path(browser)
    path = vault_path(browser)
    manager = manager_for_browser(browser)

    def snapshot():
        try:
            state = path.stat()
        except FileNotFoundError:
            state = None
        return _journal(browser).get('phase'), state and (state.st_ino, state.st_mtime_ns, state.st_size)

    before = snapshot()
    phase, archive_state = before
    if phase in {'sealing', 'restoring'}:
        raise ProtectionError('Завершите восстановление сеанса перед созданием копии.')
    if archive_state is None or phase == 'open':
        yield None
    else:
        with private_temp() as plain:
            decrypt_file(path, plain, manager.key(), 'browser:' + browser.parent.name)
            with zipfile.ZipFile(plain) as archive:
                infos = _archive_entries(archive)
                active = browser / 'user_data'
                if archive.comment != _SESSION_SCOPE and active.exists() and any(
                    _checked_member(browser, i.filename).exists()
                    for i in infos if not i.is_dir() and i.filename.startswith('user_data/')
                ):
                    raise ProtectionError('Найдены разные копии файлов браузера. Создание копии отменено.')
                if browser.exists() and _session_files(browser):
                    raise ProtectionError('Обнаружены две версии сеанса. Автоматическая замена отменена.')
                yield archive
    if snapshot() != before:
        raise ProtectionError('Состояние сеанса изменилось во время копирования. Повторите создание копии.')


def unseal_browser(browser):
    browser = _browser_path(browser)
    manager = manager_for_browser(browser)
    vault = vault_path(browser)
    if not manager or not vault.exists():
        return
    key = manager.key()
    phase = _journal(browser).get('phase')
    if phase == 'open':
        return  # Preserve the latest working session after an interrupted run.
    legacy = manager.config()['version'] == 1
    if legacy and phase is None and any(
        p.is_file() for child in _payload(browser) for p in (child.rglob('*') if child.is_dir() else [child])
    ):
        raise ProtectionError('Рядом с архивом появились новые файлы профиля. Они сохранены; автоматическая замена отменена.')
    original_digest = None if legacy else _digest(vault)
    with private_temp() as plain:
        decrypt_file(vault, plain, key, 'browser:' + browser.parent.name)
        with zipfile.ZipFile(plain) as archive:
            infos = _archive_entries(archive)
            compact = archive.comment == _SESSION_SCOPE
            # Streaming the entire file verifies its CRC in addition to the
            # envelope authentication already completed by decrypt_file.
            manifest = _archive_hashes(archive, infos) if compact else None
            if not compact and archive.testzip() is not None:
                raise ProtectionError('Архив профиля повреждён. Исходные файлы сохранены.')
            if not legacy:
                if _digest(vault) != original_digest:
                    raise ProtectionError('Архив изменился во время открытия. Файлы сохранены.')
                _restore_session(browser, archive, infos, phase, compact=compact)
                _OPENED[vault] = (key_id(key), original_digest, manifest)
                return
            atomic_write_text(browser / JOURNAL, json.dumps({'phase': 'restoring'}))
            for previous in browser.parent.glob('.vault_restore_*'):
                _reject_link(previous)
                resolved = previous.resolve()
                if resolved.parent != browser.parent or not resolved.name.startswith('.vault_restore_'):
                    raise ProtectionError('Небезопасная папка восстановления. Файлы сохранены.')
                for nested in previous.rglob('*'):
                    _reject_link(nested)
                shutil.rmtree(resolved)
            staging = Path(tempfile.mkdtemp(prefix='.vault_restore_', dir=browser.parent))
            try:
                for info in infos:
                    destination = staging.joinpath(*PurePosixPath(info.filename).parts)
                    if info.is_dir():
                        destination.mkdir(parents=True, exist_ok=True)
                    else:
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        with archive.open(info) as source, destination.open('wb') as output:
                            shutil.copyfileobj(source, output, CHUNK)
                _remove_payload(browser)
                for child in staging.iterdir():
                    os.replace(child, browser / child.name)
                atomic_write_text(browser / JOURNAL, json.dumps({'phase': 'open'}))
            finally:
                resolved = staging.resolve()
                if resolved.parent == browser.parent and resolved.name.startswith('.vault_restore_'):
                    shutil.rmtree(resolved)


def seal_browser(browser):
    browser = _browser_path(browser)
    manager = manager_for_browser(browser)
    if not manager:
        return False
    from yara_app.native_login import chrome_profile_running, uses_google_chrome
    if (browser / '.manual_login.json').exists() or chrome_profile_running(browser / 'user_data'):
        return False
    phase = _journal(browser).get('phase')
    if phase in {'sealing', 'restoring'}:
        unseal_browser(browser)
        phase = _journal(browser).get('phase')
    compact = manager.config()['version'] == 2
    if compact:
        _checked_member(browser, 'user_data/.heart-browser.json')
        _checked_member(browser, 'user_data/Default/Network/Cookies')
    data = browser / 'user_data'
    metadata = {'exists': data.exists(), 'default_profile_exists': (data / 'Default').exists(),
                'local_state_exists': (data / 'Local State').exists(),
                'preferences_exists': (data / 'Default/Preferences').exists(),
                'cookies_exists': any((data / 'Default' / f).exists() for f in ('Network/Cookies', 'Cookies')),
                'browser_channel': 'chrome' if uses_google_chrome(data) else 'chromium'}
    if compact:
        return _seal_session(browser, manager, phase, metadata)
    payload = _payload(browser)
    files = []
    for child in payload:
        _reject_link(child)
        for path in child.rglob('*') if child.is_dir() else [child]:
            _reject_link(path)
            if path.is_file():
                files.append(path)
    if not files:
        return vault_path(browser).exists()
    if sum(p.stat().st_size for p in files) > LIMIT - CHUNK:
        raise ProtectionError('Профиль слишком большой для защиты. Исходные файлы сохранены.')
    with private_temp() as plain:
        with zipfile.ZipFile(plain, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=1) as archive:
            for path in files:
                archive.write(path, path.relative_to(browser).as_posix())
        # При сбое в фазе sealing восстановление опирается на новый архив.
        # Записываем эту фазу только после завершения шифрования и до удаления рабочих файлов.
        encrypt_file(plain, vault_path(browser), manager.key(), 'browser:' + browser.parent.name)
    atomic_write_text(browser / STATUS, json.dumps(metadata))
    atomic_write_text(browser / JOURNAL, json.dumps({'phase': 'sealing'}))
    _remove_payload(browser)
    (browser / JOURNAL).unlink()
    (browser / '.vault-error.json').unlink(missing_ok=True)
    return True


def browser_vault_status(browser):
    browser = Path(browser)
    if (browser / '.vault-error.json').exists():
        return {'protected': vault_path(browser).exists(), 'sealed': False,
                'protection_error': 'Не удалось завершить защиту. Исходные файлы сохранены.'}
    if not vault_path(browser).exists():
        return {}
    try:
        metadata = json.loads((browser / STATUS).read_text())
        sealed = not _journal(browser) and (
            metadata.get('scope') == 'session' or not (browser / 'user_data/Default').exists()
        )
        return {'protected': True, 'sealed': sealed, 'vault_bytes': vault_path(browser).stat().st_size,
                **({k: metadata[k] for k in ('exists', 'default_profile_exists', 'local_state_exists',
                   'preferences_exists', 'cookies_exists', 'browser_channel') if k in metadata} if sealed else {})}
    except (OSError, ValueError):
        return {'protected': True, 'sealed': False, 'protection_error': 'Проверьте состояние защиты профиля.'}


def seal_idle_profiles(adapter, profile=None):
    from yara_app.native_login import browser_lease
    try:
        enabled = bool(ProfileProtection(adapter.base_dir).config())
    except Exception:
        logger.warning('Не удалось проверить защиту профилей; файлы сохранены.')
        return
    if not enabled:
        return
    keys = [profile] if profile else [p.key for p in adapter.get_profiles()]
    for key in keys:
        browser = adapter._bot_profile_root(key) / 'browser'
        if not browser.exists() or (vault_path(browser).exists() and not (browser / JOURNAL).exists()
                                    and not any(browser.parent.glob('.vault_restore_*'))):
            continue
        try:
            with browser_lease(browser):
                pass
        except Exception:
            logger.warning('Не удалось закрыть защиту профиля %s; файлы сохранены.', key)
