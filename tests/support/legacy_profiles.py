"""Build synthetic files in the old installation format for compatibility tests only."""
import json
import os
import secrets

from yara_app import profile_keys
from yara_app.fileio import atomic_write_text
from yara_app.profile_keys import RECOVERY_FORMAT, KeyStore, ProfileProtection, _b64, key_id, normalize_phrase
from yara_app.profile_vault import seal_idle_profiles


def recovery_package(key: bytes, phrase: str) -> dict:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
    salt, nonce = secrets.token_bytes(16), secrets.token_bytes(12)
    wrapping = Scrypt(salt=salt, length=32, n=profile_keys.SCRYPT_N, r=8, p=1).derive(normalize_phrase(phrase).encode())
    identity = key_id(key)
    data = AESGCM(wrapping).encrypt(nonce, key, (RECOVERY_FORMAT + identity).encode())
    return {'format': RECOVERY_FORMAT, 'key_id': identity, 'salt': _b64(salt),
            'nonce': _b64(nonce), 'data': _b64(data)}


def legacy_key_record():
    assert os.environ.get('HEART_KEYS_DIR')
    key = secrets.token_bytes(32)
    raw = secrets.token_hex(24)
    phrase = ' '.join(raw[i:i + 6] for i in range(0, 48, 6))
    return KeyStore().restore(recovery_package(key, phrase), phrase)


def legacy_installation(adapter):
    manager = ProfileProtection(adapter.base_dir)
    if not manager.path.exists():
        data = adapter._read_json(adapter.profiles_path, {})
        identity = legacy_key_record()
        atomic_write_text(manager.path, json.dumps({'version': 1, 'enabled': True, 'key_id': identity}))
        adapter._write_json(adapter.profiles_path, data)
        seal_idle_profiles(adapter)
    return manager.status()
