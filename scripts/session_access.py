"""Local migration and temporary access to an existing browser profile."""
from __future__ import annotations

import json
import sys
import uuid
from contextlib import suppress
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from yara_app.fileio import atomic_write_text, file_lock, read_json  # noqa: E402
from yara_app.journal_writer import append_event  # noqa: E402
from yara_app.native_login import LOGIN_PENDING, browser_lease, chrome_profile_running  # noqa: E402
from yara_app.profile_keys import (  # noqa: E402
    CONFIG_FORMAT,
    ProfileProtection,
    ProtectionError,
    decode_profile_config,
    machine_record,
)
from yara_app.profile_vault import browser_vault_status  # noqa: E402
from yara_app.restore_transaction import MARKER  # noqa: E402


def _check_path(root, path):
    if path.resolve() != path or not path.is_relative_to(root):
        raise ProtectionError('Обнаружена ссылка на другую папку. Изменения отменены.')


def _encrypted_profiles(data):
    return isinstance(data, dict) and data.get('format') == CONFIG_FORMAT


def _migration_pending(root):
    version = ProfileProtection(root).config().get('version')
    if version != 2:
        return version == 1
    # A previous invocation may have committed the binding but not the settings.
    # Check only the file format. Re-read and validate under lock after consent.
    profiles = root / 'control' / 'profiles.json'
    _check_path(root, profiles)
    try:
        return _encrypted_profiles(json.loads(profiles.read_text(encoding='utf-8-sig')))
    except (OSError, ValueError, RecursionError):
        # A missing or unreadable profile list must not block local maintenance.
        return False


def migrate_settings(root: Path, *, require_tpm=False):
    """Reuse the verified legacy key. Never open or rewrite the session archives."""
    root = root.resolve()
    manager = ProfileProtection(root)
    control = root / 'control'
    profiles = control / 'profiles.json'
    for path in (control, profiles, manager.path, root / 'backups'):
        _check_path(root, path)
    with (file_lock(control / 'worker_launch'), file_lock(control / 'auth_backup'),
          file_lock(manager.path), file_lock(profiles)):
        if (control / MARKER).exists():
            raise ProtectionError('Сначала завершите восстановление профиля.')
        old = manager.config()
        if not old:
            return 'Настройки уже доступны без шифрования.'
        raw = profiles.read_text(encoding='utf-8-sig')
        data = json.loads(raw)
        encrypted = _encrypted_profiles(data)
        key = manager.key()
        if old.get('version') == 2 and not encrypted:
            return 'Настройки уже перенесены.'
        decoded = decode_profile_config(profiles, data)
        if not isinstance(decoded, (dict, list)):
            raise ProtectionError('Список профилей повреждён. Исходные данные сохранены.')
        updated = old if old.get('version') == 2 else machine_record(key, require_tpm=require_tpm)
        backup = root / 'backups' / ('session-migration-' + uuid.uuid4().hex)
        backup.mkdir(parents=True, exist_ok=False)
        previous = manager.path.read_text(encoding='utf-8')
        atomic_write_text(backup / manager.path.name, previous)
        if encrypted:
            atomic_write_text(backup / 'profiles.encrypted', raw)
        # Both bindings open the same authenticated ciphertext. If Windows
        # stops between replacements the next invocation can finish safely.
        try:
            atomic_write_text(manager.path, json.dumps(updated))
            if manager.key() != key:
                raise ProtectionError('Новый ключ не прошёл проверку.')
            if encrypted:
                atomic_write_text(profiles, json.dumps(decoded, ensure_ascii=False, indent=2))
            if read_json(profiles, None) != decoded:
                raise ProtectionError('Список профилей изменился при переносе.')
        except Exception:
            if encrypted and profiles.read_text(encoding='utf-8-sig') != raw:
                atomic_write_text(profiles, raw)
            atomic_write_text(manager.path, previous)
            raise
        append_event(root / 'logs/launcher.log', 'Настройки профилей перенесены. Сеансы привязаны к компьютеру.')
        return 'Настройки расшифрованы. Сеансы сохранены. Привязка — ' + updated['binding'].upper() + '.'


def access_session(root, ask=input):
    root = root.resolve()
    manager = ProfileProtection(root)
    if manager.config().get('version') != 2:
        raise ProtectionError('Сначала перенесите прежние настройки.')
    paths = sorted((root / 'profiles').glob('*/browser.heart-vault'))
    if not paths:
        raise ProtectionError('В этой папке нет сохранённых сеансов.')
    for index, path in enumerate(paths, 1):
        print(f'{index}. {path.parent.name}')
    choice = ask('Номер профиля (Enter для отмены) ').strip()
    if not choice:
        return
    if not choice.isdecimal() or not 1 <= int(choice) <= len(paths):
        raise ProtectionError('Выберите номер из списка.')
    vault = paths[int(choice) - 1]
    browser = vault.parent / 'browser'
    _check_path(root, vault)
    _check_path(root, browser)
    if ask('Слово подтверждения ').strip() != 'veldin':
        raise ProtectionError('Не подтверждено. Профиль не открыт.')
    # The confirmation word is not a key. The regular lease must still
    # authenticate the archive with this machine and respect other users.
    if (browser / LOGIN_PENDING).exists() or chrome_profile_running(browser / 'user_data'):
        raise ProtectionError('Сначала завершите вход и закройте отдельный Chrome.')
    if not browser_vault_status(browser).get('sealed'):
        raise ProtectionError('Сеанс уже открыт или требует восстановления.')
    manager.key()
    journal = vault.parent / 'logs/auth_debug.log'
    with browser_lease(browser):
        append_event(journal, 'Сеанс временно открыт для обслуживания.')
        print('Данные доступны в папке выбранного профиля · browser')
        with suppress(EOFError, KeyboardInterrupt):
            ask('Для повторного шифрования нажмите Enter. ')
    if not browser_vault_status(browser).get('sealed'):
        append_event(journal, 'Сеанс остался открытым. Закройте отдельный Chrome и перезапустите приложение.', 'ERROR')
        raise ProtectionError('Закройте отдельный Chrome и перезапустите приложение. Данные не удалены.')
    append_event(journal, 'Обслуживание завершено. Сеанс снова зашифрован.')
    print('Сеанс снова зашифрован.')


def main():
    try:
        if sys.argv[1:] == ['--migrate']:
            print(migrate_settings(ROOT, require_tpm=True))
        elif len(sys.argv) == 1:
            if _migration_pending(ROOT):
                if input('Перенести настройки на этот компьютер? Введите ДА для подтверждения. ').strip() != 'ДА':
                    return 0
                print(migrate_settings(ROOT))
            else:
                access_session(ROOT)
        else:
            return 2
    except ProtectionError as exc:
        print(str(exc))
        return 1
    except (OSError, ValueError, RuntimeError, EOFError, KeyboardInterrupt):
        print('Операция прервана. Проверьте доступ к файлам и закройте приложение.')
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
