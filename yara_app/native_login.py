"""A manual login in installed Chrome, without copying another browser's cookies."""
from __future__ import annotations

import hashlib
import json
import logging
import os
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

BROWSER_MARKER = '.heart-browser.json'
LOGIN_PENDING = '.manual_login.json'


def read_login_attempt(pending: Path) -> tuple[dict, str]:
    """Read the marker and its UI revision from the same file, including pre-ID markers."""
    try:
        with pending.open('rb') as stream:
            stat = os.fstat(stream.fileno())
            raw = stream.read(8192)
    except FileNotFoundError:
        return {}, ''
    identity = f'{pending}:{stat.st_ino}:{stat.st_mtime_ns}:{stat.st_size}:'.encode()
    revision = hashlib.blake2s(identity + raw, digest_size=8).hexdigest()
    try:
        data = json.loads(raw) if stat.st_size <= len(raw) else {}
    except (ValueError, RecursionError):
        data = {}
    return data if isinstance(data, dict) else {}, revision


def login_attempt_status(browser_dir: Path) -> dict:
    try:
        _, revision = read_login_attempt(browser_dir / LOGIN_PENDING)
    except OSError:
        # Keep diagnostics available but never allow actions on an unreadable marker.
        return {'manual_login_pending': True, 'manual_login_revision': ''}
    return {'manual_login_pending': bool(revision), 'manual_login_revision': revision}


def require_login_attempt(pending: Path, expected_revision: str) -> dict:
    data, revision = read_login_attempt(pending)
    if not revision or revision != expected_revision:
        raise ValueError('Кнопка устарела. Обновите профиль и проверьте состояние входа.')
    return data


def uses_google_chrome(user_data_dir: Path) -> bool:
    try:
        data = json.loads((Path(user_data_dir) / BROWSER_MARKER).read_text(encoding='utf-8'))
        return data.get('channel') == 'chrome'
    except (OSError, ValueError, AttributeError):
        return False


def mark_google_chrome(user_data_dir: Path) -> None:
    user_data_dir.mkdir(parents=True, exist_ok=True)
    (user_data_dir / BROWSER_MARKER).write_text(
        json.dumps({'channel': 'chrome', 'login_method': 'dedicated'}), encoding='utf-8',
    )


def _restore_pending(browser: Path) -> bool:
    if browser.name != 'browser' or browser.parent.parent.name != 'profiles':
        return False
    from yara_app.restore_transaction import MARKER, RestoreTransaction
    root = browser.parents[2]
    if not (root / 'control' / MARKER).exists():
        return False
    try:
        return RestoreTransaction.load(root).profile.casefold() == browser.parent.name.casefold()
    except (OSError, ValueError, TypeError, KeyError):
        return True


@dataclass
class BrowserLease:
    fd: int | None
    browser_dir: Path | None = None

    def release(self) -> None:
        if self.fd is not None:
            try:
                if self.browser_dir is not None and not _restore_pending(self.browser_dir):
                    from yara_app.profile_vault import seal_browser
                    seal_browser(self.browser_dir)
            except Exception:
                logging.getLogger(__name__).error('Не удалось зашифровать профиль после закрытия. Исходные файлы сохранены.')
                from yara_app.fileio import atomic_write_text
                with suppress(OSError):
                    atomic_write_text(self.browser_dir / '.vault-error.json', json.dumps({'error': 'Не удалось завершить защиту. Исходные файлы сохранены.'}))
            finally:
                os.close(self.fd)  # The OS also releases the lock on a crash.
                self.fd = None


def acquire_browser_lease(browser_dir: Path, *, recovering=False, lock_only=False) -> BrowserLease:
    browser_dir.mkdir(parents=True, exist_ok=True)
    # Keep this tiny file in place: unlinking an advisory lock can let another
    # process lock a different inode. Ownership is an OS lock, not a saved PID.
    fd = os.open(browser_dir / '.browser_session.lock', os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if os.fstat(fd).st_size == 0:
            os.write(fd, b'0')
        os.lseek(fd, 0, os.SEEK_SET)
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise RuntimeError('Профиль браузера занят входом, проверкой или worker. Дождитесь завершения.') from None
    try:
        if not recovering and _restore_pending(browser_dir):
            raise RuntimeError('Восстановление входа прервано. Перезапустите приложение.')
        # Изменение метаданных профиля не требует открывать файлы входа.
        if lock_only:
            return BrowserLease(fd)
        if not recovering:
            from yara_app.profile_vault import unseal_browser
            unseal_browser(browser_dir)
    except BaseException:
        os.close(fd)
        raise
    return BrowserLease(fd, browser_dir)


@contextmanager
def browser_lease(browser_dir: Path, *, recovering=False, lock_only=False):
    lease = acquire_browser_lease(browser_dir, recovering=recovering, lock_only=lock_only)
    try:
        yield
    finally:
        lease.release()


def find_google_chrome() -> Path:
    for variable, suffix in (
        ('PROGRAMFILES', 'Google/Chrome/Application/chrome.exe'),
        ('PROGRAMFILES(X86)', 'Google/Chrome/Application/chrome.exe'),
        ('LOCALAPPDATA', 'Google/Chrome/Application/chrome.exe'),
    ):
        root = os.environ.get(variable)
        if root:
            candidate = Path(root) / suffix
            if candidate.is_file():
                return candidate
    raise RuntimeError('Google Chrome не найден. Установите обычный Google Chrome и повторите вход.')


def chrome_profile_running(user_data_dir: Path) -> bool:
    import psutil

    expected = Path(user_data_dir).resolve()
    for proc in psutil.process_iter(['name', 'cmdline']):
        try:
            if str(proc.info.get('name') or '').lower() not in {'chrome.exe', 'chrome'}:
                continue
            args = proc.info.get('cmdline') or []
            for index, arg in enumerate(args):
                if arg.startswith('--user-data-dir='):
                    value = arg.split('=', 1)[1]
                elif arg == '--user-data-dir' and index + 1 < len(args):
                    value = args[index + 1]
                else:
                    continue
                if Path(value.strip('"')).resolve() == expected:
                    return True
        except (psutil.Error, OSError, ValueError):
            continue
    return False


def verify_chrome_session(user_data_dir: Path) -> None:
    """Caller holds the active profile lease; do not send messages or export state."""
    from playwright.sync_api import sync_playwright

    from yara_app.auth_flow import _launch_persistent_chromium, wait_for_authenticated_page

    try:
        with sync_playwright() as playwright:
            context = _launch_persistent_chromium(
                playwright, str(user_data_dir), headless=True, _acquire_lease=False,
            )
            try:
                page = context.pages[0] if context.pages else context.new_page()
                response = page.goto('https://www.tiktok.com/messages', wait_until='domcontentloaded', timeout=45000)
                if response is None or response.status >= 400 or not wait_for_authenticated_page(page):
                    raise RuntimeError('not authenticated')
            finally:
                context.close()
    except Exception:
        # Browser errors can include page content and session-bearing URLs.
        raise RuntimeError(
            'Вход пока не подтверждён. Откройте отдельный Chrome, убедитесь, что сообщения доступны, '
            'закройте его окно и повторите проверку. Возможны также ограничение TikTok или проблема сети. '
            'Автоматический повтор не выполняется.'
        ) from None
