"""Synthetic session files only. No browsers or machine keys are required."""
from __future__ import annotations

import io
import json
import os
import zipfile
from pathlib import Path

import pytest

from yara_app import profile_vault as vault
from yara_app.native_login import mark_google_chrome, uses_google_chrome
from yara_app.profile_keys import ProfileProtection, ProtectionError


def put(root, name, data=b'example'):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


@pytest.fixture
def session(tmp_path, monkeypatch):
    monkeypatch.setenv('HEART_KEYS_DIR', str(tmp_path / 'keys'))
    monkeypatch.setattr('yara_app.native_login.chrome_profile_running', lambda *_: False)
    config = {'version': 2}
    monkeypatch.setattr(ProfileProtection, 'config', lambda self: config)
    monkeypatch.setattr(ProfileProtection, 'key', lambda self: bytes(range(32)))
    browser = tmp_path / 'app/profiles/test/browser'
    mark_google_chrome(browser / 'user_data')
    put(browser, 'user_data/Local State')
    put(browser, 'user_data/Default/Network/Cookies')
    return browser, config


def members(browser):
    with vault.private_temp() as plain:
        vault.decrypt_file(vault.vault_path(browser), plain, bytes(range(32)), 'browser:test')
        with zipfile.ZipFile(plain) as archive:
            return set(archive.namelist()), archive.comment


def test_compact_session_skips_caches_and_keeps_browser_identity(session, monkeypatch):
    browser, _ = session
    active = browser / 'user_data'
    targets = [
        'Local State', 'Default/Network/Cookies', 'Default/Network/Cookies-wal', 'Default/Cookies',
        'Default/Local Storage/leveldb/MANIFEST', 'Default/Session Storage/abc', 'Default/IndexedDB/db/001.ldb',
        'Default/Preferences', 'Default/Secure Preferences', 'Default/Login Data For Account-journal',
        'Default/Service Worker/Database/key', 'Default/Storage/Partitions/app/data',
    ]
    ordinary = [put(active, name) for name in [
        'old-session', 'Default/my-file', 'Default/History', 'Default/History-journal', 'Default/History Provider',
        'Default/Code Cache/a', 'Default/GPUCache/b',
        'Default/Service Worker/CacheStorage/large', 'Default/Storage/Partitions/app/Cache/b',
    ]]
    ordinary.append(put(browser, 'not-a-profile/Default/Preferences'))
    ordinary.append(put(active, 'Default/Cache/Cache_Data/large', b'cache' * 2_000_000))
    backup = browser / 'user_data_before_chrome_import_2026'
    ordinary.append(put(backup, 'old-session'))
    sensitive = [put(root, name) for root in (active, backup) for name in targets]
    originals = {p: p.stat().st_mtime_ns for p in ordinary}
    iterdir = Path.iterdir

    def checked(path):
        assert 'cache' not in path.name.casefold(), path
        return iterdir(path)

    monkeypatch.setattr(Path, 'iterdir', checked)
    assert vault.seal_browser(browser)
    assert vault.browser_vault_status(browser)['sealed'] and uses_google_chrome(active)
    assert all(not path.exists() for path in sensitive)
    assert members(browser) == ({p.relative_to(browser).as_posix() for p in sensitive}, vault._SESSION_SCOPE)
    assert vault.vault_path(browser).stat().st_size < 20000
    vault.unseal_browser(browser)
    assert all(path.read_bytes() == b'example' for path in sensitive)
    assert all(path.stat().st_mtime_ns == stamp for path, stamp in originals.items())


def test_existing_full_archive_migrates_on_first_close_and_preserves_ordinary_data(session):
    browser, config = session
    config['version'] = 1
    old = put(browser, 'user_data/old-session')
    cache = put(browser, 'user_data/Default/Cache/entry')
    assert vault.seal_browser(browser)
    assert not old.exists() and not cache.exists()
    assert members(browser)[1] == b''
    config['version'] = 2
    vault.unseal_browser(browser)
    assert old.read_bytes() == cache.read_bytes() == b'example'
    assert vault.seal_browser(browser)
    assert old.read_bytes() == cache.read_bytes() == b'example'
    assert uses_google_chrome(browser / 'user_data')
    assert members(browser) == ({'user_data/Local State', 'user_data/Default/Network/Cookies'}, vault._SESSION_SCOPE)


def test_same_content_reuses_verified_vault_but_equal_length_change_is_saved(session, monkeypatch):
    browser, _ = session
    cookie = browser / 'user_data/Default/Network/Cookies'
    assert vault.seal_browser(browser)
    saved = vault.vault_path(browser).read_bytes()
    vault.unseal_browser(browser)
    with monkeypatch.context() as local:
        local.setattr(vault, 'encrypt_file', lambda *_: pytest.fail('unchanged archive rewritten'))
        assert vault.seal_browser(browser)
    assert not cookie.exists() and vault.vault_path(browser).read_bytes() == saved
    vault.unseal_browser(browser)
    stamp = cookie.stat()
    cookie.write_bytes(b'changed')
    os.utime(cookie, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert vault.seal_browser(browser)
    assert vault.vault_path(browser).read_bytes() != saved
    vault.unseal_browser(browser)
    assert cookie.read_bytes() == b'changed'


def test_reuse_rejects_replaced_archive_without_deleting_working_session(session):
    browser, _ = session
    vault.seal_browser(browser)
    vault.unseal_browser(browser)
    vault.vault_path(browser).write_bytes(b'invalid')
    with pytest.raises(ProtectionError):
        vault.seal_browser(browser)
    assert (browser / 'user_data/Local State').read_bytes() == b'example'


def test_partial_restore_resumes_without_overwriting_other_files(session, monkeypatch):
    browser, _ = session
    unrelated = put(browser, 'user_data/report.txt', b'keep')
    vault.seal_browser(browser)

    def interrupted(source, dest, length):
        dest.write(source.read(2))
        raise OSError('interrupted')

    with monkeypatch.context() as local:
        local.setattr(vault.shutil, 'copyfileobj', interrupted)
        with pytest.raises(OSError):
            vault.unseal_browser(browser)
    assert vault._journal(browser)['phase'] == 'restoring'
    vault.unseal_browser(browser)
    assert (browser / 'user_data/Local State').read_bytes() == b'example'
    assert (browser / 'user_data/Default/Network/Cookies').read_bytes() == b'example'
    assert unrelated.read_bytes() == b'keep'


def test_partial_seal_can_restore_without_discarding_working_files(session, monkeypatch):
    browser, _ = session
    state = browser / 'user_data/Local State'
    cookie = browser / 'user_data/Default/Network/Cookies'
    unlink = Path.unlink
    removed = []

    def interrupted(path, *args, **kwargs):
        if path in (cookie, state):
            if removed:
                raise OSError('interrupted')
            removed.append(path)
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as local:
        local.setattr(Path, 'unlink', interrupted)
        with pytest.raises(OSError):
            vault.seal_browser(browser)
    assert vault._journal(browser)['phase'] == 'sealing'
    assert len(removed) == 1 and not removed[0].exists()
    vault.unseal_browser(browser)
    assert cookie.read_bytes() == state.read_bytes() == b'example'


@pytest.mark.parametrize('phase', [None, 'sealing', 'restoring'])
def test_manual_change_blocks_restore_before_any_write(session, phase):
    browser, _ = session
    vault.seal_browser(browser)
    saved = vault.vault_path(browser).read_bytes()
    other = put(browser, 'user_data/Default/Network/Cookies', b'manual')
    if phase:
        (browser / vault.JOURNAL).write_text(json.dumps({'phase': phase}))
    with pytest.raises(ProtectionError):
        vault.unseal_browser(browser)
    assert other.read_bytes() == b'manual'
    assert not (browser / 'user_data/Local State').exists()
    assert vault.vault_path(browser).read_bytes() == saved


def test_hard_link_never_sealed_or_overwritten(session):
    browser, _ = session
    outside = put(browser.parent, 'outside', b'other')
    path = browser / 'user_data/Default/Preferences'
    path.hardlink_to(outside)
    with pytest.raises(ProtectionError):
        vault.seal_browser(browser)
    assert outside.read_bytes() == path.read_bytes() == b'other'
    path.unlink()
    vault.seal_browser(browser)
    path.hardlink_to(outside)
    with pytest.raises(ProtectionError):
        vault.unseal_browser(browser)
    assert outside.read_bytes() == path.read_bytes() == b'other'


def test_authenticated_partial_archive_cannot_replace_ordinary_files(session):
    browser, _ = session
    other = put(browser, 'user_data/old-session', b'keep')
    content = io.BytesIO()
    with zipfile.ZipFile(content, 'w') as archive:
        archive.comment = vault._SESSION_SCOPE
        archive.writestr('user_data/arbitrary-file', 'bad')
    vault.encrypt_file(content, vault.vault_path(browser), bytes(range(32)), 'browser:test')
    with pytest.raises(ProtectionError):
        vault.unseal_browser(browser)
    assert other.read_bytes() == b'keep'
    assert not (browser / 'user_data/arbitrary-file').exists()


def test_small_private_files_remain_in_memory(session):
    with vault.private_temp() as handle:
        handle.write(b'a' * 1024 * 1024)
        assert not handle._rolled
        handle.write(b'b' * 8 * 1024 * 1024)
        assert handle._rolled


def test_first_close_after_migration_never_decrypts_the_legacy_cache_twice(session, monkeypatch):
    browser, config = session
    config['version'] = 1
    cache = put(browser, 'user_data/Default/Cache/old', os.urandom(256 * 1024))
    vault.seal_browser(browser)
    config['version'] = 2
    calls = []
    decrypt = vault.decrypt_file

    def counted(source, *args):
        if source == vault.vault_path(browser):
            calls.append(source)
        return decrypt(source, *args)

    monkeypatch.setattr(vault, 'decrypt_file', counted)
    vault.unseal_browser(browser)
    assert vault.seal_browser(browser)
    assert len(calls) == 1
    assert cache.stat().st_size == 256 * 1024


def test_separate_owner_checks_file_content_if_the_opener_exited(session):
    browser, _ = session
    vault.seal_browser(browser)
    saved = vault.vault_path(browser).read_bytes()
    vault.unseal_browser(browser)
    vault._OPENED.pop(vault.vault_path(browser))
    assert vault.seal_browser(browser)
    assert vault.vault_path(browser).read_bytes() == saved


def test_late_change_before_plaintext_cleanup_is_preserved(session, monkeypatch):
    browser, _ = session
    cookie = browser / 'user_data/Default/Network/Cookies'
    write = vault.encrypt_file

    def late_change(*args):
        write(*args)
        cookie.write_bytes(b'changed elsewhere')

    monkeypatch.setattr(vault, 'encrypt_file', late_change)
    with pytest.raises(ProtectionError):
        vault.seal_browser(browser)
    assert cookie.read_bytes() == b'changed elsewhere'
    with pytest.raises(ProtectionError):
        vault.unseal_browser(browser)
    assert cookie.read_bytes() == b'changed elsewhere'


def test_linked_session_directory_is_never_followed(session, monkeypatch):
    browser, _ = session
    vault.seal_browser(browser)
    network = browser / 'user_data/Default/Network'
    original = Path.is_symlink
    monkeypatch.setattr(Path, 'is_symlink', lambda path: path == network or original(path))
    with pytest.raises(ProtectionError):
        vault.unseal_browser(browser)
    assert not (network / 'Cookies').exists()


def test_v2_scope_disallows_non_session_members_even_when_profile_is_empty(session):
    browser, _ = session
    vault.seal_browser(browser)
    content = io.BytesIO()
    with zipfile.ZipFile(content, 'w') as archive:
        archive.comment = vault._SESSION_SCOPE
        archive.writestr('user_data/Default/Cache/extra', 'cache')
    vault.encrypt_file(content, vault.vault_path(browser), bytes(range(32)), 'browser:test')
    with pytest.raises(ProtectionError):
        vault.unseal_browser(browser)
    assert not (browser / 'user_data/Default/Cache/extra').exists()


def test_missing_settings_block_open_and_replacement_of_sealed_session(session):
    browser, config = session
    vault.seal_browser(browser)
    saved = vault.vault_path(browser).read_bytes()
    config.clear()
    for operation in (vault.unseal_browser, vault.seal_browser):
        with pytest.raises(ProtectionError, match='Настройки защиты'):
            operation(browser)
    assert not (browser / 'user_data/Local State').exists()
    assert vault.vault_path(browser).read_bytes() == saved


@pytest.fixture
def backup_app(session, monkeypatch):
    from yara_app.project_adapter import ProjectAdapter, WorkerStatus

    browser, _ = session
    adapter = ProjectAdapter(browser.parents[2])
    monkeypatch.setattr(ProjectAdapter, 'get_worker_status', lambda _: WorkerStatus(running=False, pid=None))
    monkeypatch.setattr(ProjectAdapter, 'get_telegram_bot_status', lambda _: WorkerStatus(running=False, pid=None))
    monkeypatch.setattr('yara_app.project_adapter.chrome_profile_running', lambda _: False)
    adapter.ensure_runtime_files()
    adapter.profiles_path.write_text(json.dumps({'test': []}), encoding='utf-8')
    adapter.update_control_state({'active_profile': 'test'})
    return adapter


@pytest.mark.parametrize('sealed', [True, False])
def test_session_backups_restore_chrome_identity_and_current_state(session, backup_app, sealed):
    from yara_app.native_login import browser_lease

    app = backup_app
    browser, _ = session
    active = browser / 'user_data'
    cookie = active / 'Default/Network/Cookies'
    journal = put(active, 'Default/Local Storage/leveldb/000003.log', b'latest-storage')
    put(active, 'Default/Cache/Cache_Data/large', b'cache')
    vault.seal_browser(browser)
    if not sealed:
        vault.unseal_browser(browser)
        cookie.write_bytes(b'opened')
    expected = b'example' if sealed else b'opened'
    backup = app.create_auth_backup('test')
    assert backup['error_count'] == 0
    assert vault.browser_vault_status(browser)['sealed'] is sealed
    checked = app.validate_auth_backup('test', backup['name'], deep=True)
    assert checked['ok'] and checked['has_browser']
    prefix = 'profiles/test/browser/user_data/'
    with vault.protected_zip(app.base_dir, backup['path']) as archive:
        assert archive.read(prefix + 'Default/Network/Cookies') == expected
        assert archive.read(prefix + 'Default/Local Storage/leveldb/000003.log') == b'latest-storage'
        assert prefix + '.heart-browser.json' in archive.namelist()
        assert not any('/Cache/' in name for name in archive.namelist())
        assert len(archive.namelist()) == len(set(archive.namelist()))
    if sealed:
        vault.unseal_browser(browser)
    cookie.write_bytes(b'changed')
    vault.seal_browser(browser)
    stamp = put(browser.parent, 'state/last_send_demo.txt', b'5000')
    result = app.restore_auth_backup('test', backup['name'])
    assert result['ok'] and result['browser_restored']
    assert uses_google_chrome(active) and vault.browser_vault_status(browser)['sealed']
    with browser_lease(browser):
        assert cookie.read_bytes() == expected
        assert journal.read_bytes() == b'latest-storage'
    assert stamp.read_bytes() == b'5000'
    with vault.protected_zip(app.base_dir, result['pre_restore_backup']['path']) as archive:
        assert archive.read(prefix + 'Default/Network/Cookies') == b'changed'


@pytest.mark.parametrize('phase', ['sealing', 'restoring', None])
def test_auth_backup_cannot_publish_ambiguous_browser_state(session, backup_app, phase):
    browser, _ = session
    vault.seal_browser(browser)
    if phase:
        put(browser, vault.JOURNAL, json.dumps({'phase': phase}).encode())
    else:
        put(browser, 'user_data/Default/Network/Cookies', b'other')
    with pytest.raises(ProtectionError):
        backup_app.create_auth_backup('test')
    assert not list((backup_app.base_dir / 'backups/auth').glob('*'))


def test_auth_backup_aborts_when_the_session_closes_during_copy(session, backup_app, monkeypatch):
    browser, _ = session
    vault.seal_browser(browser)
    vault.unseal_browser(browser)
    original = zipfile.ZipFile.write

    def close_on_write(archive, path, *args, **kwargs):
        original(archive, path, *args, **kwargs)
        if str(path).endswith('.heart-browser.json'):
            vault.seal_browser(browser)

    monkeypatch.setattr(zipfile.ZipFile, 'write', close_on_write)
    with pytest.raises(ProtectionError):
        backup_app.create_auth_backup('test')
    assert not list((backup_app.base_dir / 'backups/auth').glob('*'))


def test_auth_backup_before_first_migration_keeps_legacy_login(session, backup_app):
    browser, config = session
    config['version'] = 1
    put(browser, 'user_data/Default/Cache/old')
    vault.seal_browser(browser)
    config['version'] = 2
    backup = backup_app.create_auth_backup('test')
    prefix = 'profiles/test/browser/user_data/'
    with vault.protected_zip(backup_app.base_dir, backup['path']) as archive:
        assert archive.read(prefix + 'Default/Network/Cookies') == b'example'
        assert prefix + '.heart-browser.json' in archive.namelist()
        assert prefix + 'Default/Cache/old' not in archive.namelist()
    assert not (browser / 'user_data').exists()


def test_auth_backup_refuses_conflicting_legacy_chrome_marker(session, backup_app):
    browser, config = session
    config['version'] = 1
    vault.seal_browser(browser)
    config['version'] = 2
    marker = put(browser, 'user_data/.heart-browser.json', b'other marker')
    with pytest.raises(ProtectionError):
        backup_app.create_auth_backup('test')
    assert marker.read_bytes() == b'other marker'
    assert not list((backup_app.base_dir / 'backups/auth').glob('*'))
