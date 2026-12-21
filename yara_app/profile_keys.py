"""Machine-bound browser sessions and compatibility with earlier user-scoped keys."""
from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import os
import secrets
from functools import lru_cache
from pathlib import Path

from yara_app.fileio import atomic_write_text, file_lock

CONFIG_NAME = 'profile_protection.json'
RECOVERY_FORMAT = 'tiktok-heart-recovery-v1'
CONFIG_FORMAT = 'tiktok-heart-profiles-v1'
SCRYPT_N = 2 ** 17


class ProtectionError(ValueError):
    """Safe to display: contains no plaintext, keys or recovery phrases."""


def _b64(value: bytes) -> str:
    return base64.b64encode(value).decode('ascii')


def _unb64(value: str, size: int | None = None) -> bytes:
    result = base64.b64decode(value, validate=True)
    if size is not None and len(result) != size:
        raise ValueError('Invalid encoded length')
    return result


def key_id(key: bytes) -> str:
    return hashlib.sha256(key).hexdigest()[:32]


def normalize_phrase(phrase: str) -> str:
    value = ''.join(phrase.split()).lower()
    if len(value) != 48 or any(c not in '0123456789abcdef' for c in value):
        raise ProtectionError('Введите секретную фразу полностью. Пробелы между группами можно оставить.')
    return value


def dpapi(value: bytes, *, decrypt=False, machine=False, entropy: bytes = b"") -> bytes:
    if os.name != 'nt':
        raise ProtectionError('Хранение ключа поддерживается в Windows.')
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [('size', wintypes.DWORD), ('data', ctypes.POINTER(ctypes.c_ubyte))]

    buffer = ctypes.create_string_buffer(value)
    source = Blob(len(value), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    target = Blob()
    crypt = ctypes.WinDLL('crypt32', use_last_error=True)
    free = ctypes.WinDLL('kernel32', use_last_error=True).LocalFree
    free.argtypes = [ctypes.c_void_p]
    free.restype = ctypes.c_void_p
    operation = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    operation.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p,
                          ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    operation.restype = wintypes.BOOL
    # CRYPTPROTECT_UI_FORBIDDEN and, only for new machine-scoped records, CRYPTPROTECT_LOCAL_MACHINE.
    flags = 1 | (4 if machine and not decrypt else 0)
    extra = ctypes.create_string_buffer(entropy)
    binding = Blob(len(entropy), ctypes.cast(extra, ctypes.POINTER(ctypes.c_ubyte)))
    optional = ctypes.byref(binding) if entropy else None
    if not operation(ctypes.byref(source), None, optional, None, None, flags, ctypes.byref(target)):
        if machine:
            raise ProtectionError('Сеанс не открывается на этом компьютере. Сохраните исходные файлы.')
        raise ProtectionError('Windows не открыла ключ. Восстановите его файлом и секретной фразой.')
    try:
        return ctypes.string_at(target.data, target.size)
    finally:
        free(target.data)


def recover_key(package: dict, phrase: str) -> bytes:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
    try:
        if package['format'] != RECOVERY_FORMAT:
            raise ValueError('format')
        salt, nonce, data = _unb64(package['salt'], 16), _unb64(package['nonce'], 12), _unb64(package['data'], 48)
        wrapping = Scrypt(salt=salt, length=32, n=SCRYPT_N, r=8, p=1).derive(normalize_phrase(phrase).encode())
        key = AESGCM(wrapping).decrypt(nonce, data, (RECOVERY_FORMAT + package['key_id']).encode())
        if key_id(key) != package['key_id']:
            raise ValueError('identity')
        return key
    except Exception:
        raise ProtectionError('Файл или секретная фраза не подходят. Данные профилей не изменены.') from None


def _validate_identity(identity):
    if not isinstance(identity, str) or len(identity) != 32 or any(c not in '0123456789abcdef' for c in identity):
        raise ProtectionError('Идентификатор ключа повреждён. Используйте восстановление.')


class KeyStore:
    def __init__(self):
        custom = os.getenv('HEART_KEYS_DIR')
        local = os.getenv('LOCALAPPDATA')
        # MSIX redirects LocalAppData for packaged parents. A key saved by an
        # editor can therefore be invisible to the same user's scheduled task.
        # Keep the canonical user store outside redirected AppData folders.
        home = Path(os.getenv('USERPROFILE') or Path.home())
        self.folder = Path(custom) if custom else home / '.tiktok-heart' / 'keys'
        self.legacy_folders = [] if custom or not local else [Path(local) / 'TikTokHeart' / 'Keys']

    def _path(self, identity):
        _validate_identity(identity)
        return self.folder / (identity + '.dpapi')

    @staticmethod
    def _read_record(path, identity):
        if path.stat().st_size > 65536:
            raise ValueError('size')
        data = json.loads(dpapi(base64.b64decode(path.read_bytes(), validate=True), decrypt=True))
        key = _unb64(data['key'], 32)
        if key_id(key) != identity:
            raise ValueError('identity')
        return key, data

    def _import_legacy(self, identity):
        path = self._path(identity)
        if path.exists():
            return
        with file_lock(self.folder / 'key_store'):
            if path.exists():
                return
            for folder in self.legacy_folders:
                previous = folder / path.name
                if previous.is_file():
                    # Check the original user-bound blob before copying it.
                    # No new key, recovery phrase or ciphertext is generated.
                    self._read_record(previous, identity)
                    atomic_write_text(path, previous.read_text(encoding='ascii'))
                    if not (self.folder / 'active.json').exists():
                        atomic_write_text(self.folder / 'active.json', json.dumps({'key_id': identity}))
                    return

    def load(self, identity):
        try:
            path = self._path(identity)
            self._import_legacy(identity)
            return self._read_record(path, identity)
        except Exception:
            raise ProtectionError('Ключ недоступен. Он не будет заменён новым. Откройте восстановление профилей.') from None

    def _save(self, key, phrase, package):
        identity = key_id(key)
        payload = json.dumps({'key': _b64(key), 'phrase': phrase, 'recovery': package}).encode()
        protected = _b64(dpapi(payload))
        self.folder.mkdir(parents=True, exist_ok=True)
        atomic_write_text(self._path(identity), protected)
        atomic_write_text(self.folder / 'active.json', json.dumps({'key_id': identity}))
        return identity

    def restore(self, package, phrase):
        key = recover_key(package, phrase)
        with file_lock(self.folder / 'key_store'):
            return self._save(key, ' '.join(normalize_phrase(phrase)[i:i + 6] for i in range(0, 48, 6)), package)


@lru_cache(maxsize=1)
def _device_binding() -> bytes:
    """The public TPM identity supplements DPAPI. It is not a secret or a key."""
    if os.name != 'nt':
        raise ProtectionError('Привязка сеанса доступна только в Windows.')
    provider = ctypes.c_void_p()
    ncrypt = ctypes.WinDLL('ncrypt')
    if ncrypt.NCryptOpenStorageProvider(ctypes.byref(provider), 'Microsoft Platform Crypto Provider', 0):
        raise ProtectionError('Windows не нашла поставщика TPM.')
    try:
        size = ctypes.c_ulong()
        data = ctypes.create_string_buffer(8192)
        # NCRYPT_SILENT_FLAG. Neither identity nor digest leaves this process.
        status = ncrypt.NCryptGetProperty(provider, 'PCP_EKPUB', data, len(data), ctypes.byref(size), 0x40)
        if status or not 1 <= size.value <= len(data):
            raise ProtectionError('Не удалось получить привязку TPM.')
        return hashlib.sha256(b'TikTok Heart session v2\0' + data.raw[:size.value]).digest()
    finally:
        ncrypt.NCryptFreeObject(provider)


def _machine_key(config):
    if config['binding'] not in ('tpm', 'windows'):
        raise ProtectionError('Неизвестный формат привязки сеанса.')
    entropy = _device_binding() if config['binding'] == 'tpm' else b''
    key = dpapi(_unb64(config['wrapped']), decrypt=True, machine=True, entropy=entropy)
    if len(key) != 32 or key_id(key) != config['key_id']:
        raise ProtectionError('Ключ сеанса не соответствует настройкам.')
    return key


def machine_record(key: bytes, *, require_tpm=False) -> dict:
    try:
        entropy = _device_binding()
    except ProtectionError:
        if require_tpm or os.name != 'nt':
            raise
        # A new Windows installation without TPM still has machine-scoped DPAPI.
        # An existing record never falls back to another binding.
        entropy = b''
    config = {'version': 2, 'enabled': True, 'binding': 'tpm' if entropy else 'windows',
              'key_id': key_id(key), 'wrapped': _b64(dpapi(key, machine=True, entropy=entropy))}
    if _machine_key(config) != key:
        raise ProtectionError('Не удалось проверить сохранение ключа сеанса.')
    return config


class ProfileProtection:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.path = self.root / 'control' / CONFIG_NAME

    def config(self):
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding='utf-8'))
            _validate_identity(data['key_id'])
            if data.get('version') not in (1, 2) or data.get('enabled') is not True:
                raise ValueError('format')
            if data['version'] == 2 and (data.get('binding') not in ('tpm', 'windows') or not data.get('wrapped')):
                raise ValueError('binding')
            return data
        except Exception:
            raise ProtectionError('Настройки защиты повреждены. Используйте восстановление профилей.') from None

    def prepare_browser(self):
        if os.name != 'nt':
            return
        with file_lock(self.path):
            if self.path.exists():
                self.key()
                return
            if any((self.root / 'profiles').glob('*/browser.heart-vault')):
                raise ProtectionError('Сохранённые сеансы требуют прежнего ключа. Новый ключ не создан.')
            record = machine_record(secrets.token_bytes(32))
            atomic_write_text(self.path, json.dumps(record))

    def key(self):
        config = self.config()
        if config.get('version') == 2:
            return _machine_key(config)
        identity = config.get('key_id')
        if not identity:
            raise ProtectionError('Нет прежней настройки шифрования.')
        return KeyStore().load(identity)[0]

    def status(self):
        automatic = False
        try:
            config = self.config()
            automatic = config.get('version') == 2
            identity = config.get('key_id')
            available = False
            if identity:
                self.key()
                available = True
            from yara_app.profile_vault import browser_vault_status
            problems = sum(bool(browser_vault_status(p / 'browser').get('protection_error'))
                           for p in (self.root / 'profiles').iterdir() if p.is_dir()) if (self.root / 'profiles').exists() else 0
            return {'enabled': bool(config), 'automatic': automatic, 'key_id': identity, 'key_available': available, 'problem_profiles': problems}
        except ProtectionError as exc:
            return {'enabled': self.path.exists(), 'automatic': automatic, 'key_available': False, 'error': str(exc)}

    def recovery(self):
        config = self.config()
        if config.get('version') == 2:
            raise ProtectionError('Доступ к сеансу привязан к компьютеру.')
        identity = config.get('key_id')
        if not identity:
            raise ProtectionError('Нет прежней настройки шифрования.')
        _key, data = KeyStore().load(identity)
        folder = Path.home() / 'Downloads'
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f'TikTokHeart-Recovery-{identity[:8]}.heart-recovery'
        atomic_write_text(path, json.dumps(data['recovery'], indent=2))
        return {'path': str(path), 'phrase': data['phrase'], 'key_id': identity}

    def restore(self, package, phrase):
        try:
            existing = json.loads(self.path.read_text()) if self.path.exists() else {}
        except (OSError, ValueError):
            existing = {}
        if existing.get('version') == 2:
            raise ProtectionError('Сеанс этого компьютера нельзя заменить прежним ключом.')
        expected = existing.get('key_id')
        profiles = self.root / 'control/profiles.json'
        raw = json.loads(profiles.read_text(encoding='utf-8-sig')) if profiles.exists() else {}
        if raw.get('format') == CONFIG_FORMAT:
            expected = raw.get('key_id')
        if expected and package.get('key_id') != expected:
            raise ProtectionError('Этот файл восстановления относится к другому ключу. Профили не изменены.')
        key = recover_key(package, phrase)
        if raw.get('format') == CONFIG_FORMAT:
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
            try:
                json.loads(AESGCM(key).decrypt(_unb64(raw['nonce'], 12), _unb64(raw['data']), CONFIG_FORMAT.encode()))
            except Exception:
                raise ProtectionError('Файл профилей не прошёл проверку. Исходные данные сохранены.') from None
        identity = KeyStore().restore(package, phrase)
        atomic_write_text(self.path, json.dumps({'version': 1, 'enabled': True, 'key_id': identity}))
        return {'key_id': identity, 'restored': True}


def decode_profile_config(path, data):
    if not isinstance(data, dict) or data.get('format') != CONFIG_FORMAT:
        return data
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    try:
        manager = ProfileProtection(Path(path).parent.parent)
        if manager.config().get('key_id') != data['key_id']:
            raise ValueError('identity')
        plain = AESGCM(manager.key()).decrypt(_unb64(data['nonce'], 12), _unb64(data['data']), CONFIG_FORMAT.encode())
        return json.loads(plain)
    except Exception:
        raise ProtectionError('Не удалось расшифровать список профилей. Восстановите прежний ключ; данные сохранены.') from None


def encode_profile_config(path, text):
    path = Path(path)
    if path.name != 'profiles.json' or path.parent.name != 'control':
        return text
    manager = ProfileProtection(path.parent.parent)
    config = manager.config()
    if not config or config.get("version") == 2:
        return text
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce = secrets.token_bytes(12)
    data = AESGCM(manager.key()).encrypt(nonce, text.encode('utf-8'), CONFIG_FORMAT.encode())
    return json.dumps({'format': CONFIG_FORMAT, 'key_id': config['key_id'], 'nonce': _b64(nonce), 'data': _b64(data)})
