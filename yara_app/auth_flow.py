from __future__ import annotations

import json
import logging
import tempfile
import time
from contextlib import suppress
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from yara_app.config import TIKTOK_BROWSER_CHANNEL, WORK_BROWSER_HEADLESS
from yara_app.journal_writer import login_event
from yara_app.native_login import LOGIN_PENDING, acquire_browser_lease, chrome_profile_running, uses_google_chrome
from yara_app.profile_keys import ProtectionError
from yara_app.runtime_paths import browser_profile_needs_recovery

logger = logging.getLogger(__name__)

_BENIGN_CLOSE_ERRORS = ('event loop is closed', 'target page, context or browser has been closed', 'browser has been closed', 'target closed')


def init_work_browser(playwright, user_data_dir):
    return _launch_persistent_chromium(
        playwright,
        user_data_dir,
        headless=WORK_BROWSER_HEADLESS,
        args=['--mute-audio'],
    )


def _launch_persistent_chromium(
    playwright, user_data_dir, *, headless: bool, args: list[str] | None = None, _acquire_lease: bool = True,
):
    user_data_dir = Path(user_data_dir)
    lease = acquire_browser_lease(user_data_dir.parent) if _acquire_lease else None
    kwargs = {
        'user_data_dir': str(user_data_dir),
        'headless': headless,
        'viewport': {'width': 1280, 'height': 720},
        'ignore_default_args': ['--enable-automation'],
    }
    kwargs['args'] = [*(args or []), '--disable-blink-features=AutomationControlled']
    if uses_google_chrome(user_data_dir):
        kwargs['channel'] = 'chrome'
    elif TIKTOK_BROWSER_CHANNEL:
        kwargs['channel'] = TIKTOK_BROWSER_CHANNEL
    try:
        if _acquire_lease and (user_data_dir.parent / LOGIN_PENDING).exists():
            raise RuntimeError('Ручной вход ещё не завершён. Закройте отдельный Chrome и нажмите «Проверить вход».')
        if _acquire_lease and (user_data_dir.parent / '.session_import.lock').exists():
            raise RuntimeError('Выполняется импорт сессии. Дождитесь результата.')
        if kwargs.get('channel') == 'chrome' and chrome_profile_running(user_data_dir):
            raise RuntimeError('Закройте отдельное окно Chrome для этого профиля перед скрытой работой.')
        # Check after acquiring the session: while sealed, Local State may
        # exist only in the vault. A Windows startup issue is not a logout.
        if _acquire_lease and browser_profile_needs_recovery(user_data_dir):
            raise ProtectionError('Windows пока не открыла данные Chrome. Сеанс сохранён.')
        context = playwright.chromium.launch_persistent_context(**kwargs)
        if lease:
            context.on('close', lambda *_args: lease.release())
        return context
    except BaseException:
        if lease:
            lease.release()
        raise


def record_session_validation(state_dir: Path, *, valid: bool | None, source: str, reason: str = '') -> None:
    """Store only validation metadata, never cookies or page contents."""
    if source in {'worker', 'self_test'}:
        origin = 'Самотест' if source == 'self_test' else 'Запуск'
        outcome = ('✅ Вход подтверждён.' if valid else 'Войдите в TikTok заново.' if valid is False
                   else 'Не удалось проверить вход. Состояние сессии неизвестно.')
        login_event(state_dir.parent, f'{origin}. {outcome}', 'INFO' if valid else 'WARNING')
    temporary = None
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=state_dir, delete=False) as handle:
            temporary = Path(handle.name)
            json.dump({'valid': valid, 'checked_at': time.time(), 'source': source, 'reason': reason}, handle)
        temporary.replace(state_dir / 'session_validation.json')
    except OSError:
        logger.warning('Не удалось сохранить время проверки авторизации.')
    finally:
        if temporary is not None:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)


def safe_unroute_all(obj: Any) -> None:
    if obj is None:
        return
    try:
        if hasattr(obj, 'unroute_all'):
            try:
                obj.unroute_all(behavior='ignoreErrors')
            except TypeError:
                obj.unroute_all()
            return
        obj.unroute('**/*')
    except Exception:
        pass


def safe_close_context(context, page=None) -> None:
    if context is None:
        return
    safe_unroute_all(page)
    safe_unroute_all(context)
    time.sleep(0.15)
    try:
        context.close()
    except Exception as exc:
        text = str(exc).lower()
        if any(marker in text for marker in _BENIGN_CLOSE_ERRORS):
            logger.warning('Контекст браузера уже закрыт или завершился с ошибкой: %s', exc)
        else:
            logger.exception('Не удалось корректно закрыть браузерный контекст: %s', exc)


def auth_backoff_seconds_left(auth_backoff_path: str | Path | None) -> int:
    if auth_backoff_path is None:
        return 0
    path = Path(auth_backoff_path)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        until_ts = float(payload.get("until", 0))
    except Exception:
        return 0

    left = int(until_ts - time.time())
    if left <= 0:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except Exception:
            pass
        return 0
    return left


def clear_auth_backoff(auth_backoff_path: str | Path | None) -> None:
    if auth_backoff_path is None:
        return
    try:
        Path(auth_backoff_path).unlink()
    except FileNotFoundError:
        pass
    except Exception:
        pass


def explicitly_logged_out(page) -> bool:
    """Only positive logout evidence; a timeout or missing DOM is unknown."""
    try:
        url = urlparse(page.url)
        if url.scheme != 'https' or url.hostname not in ('tiktok.com', 'www.tiktok.com'):
            return False
        return url.path.startswith('/login') or bool(page.locator('[data-e2e="top-login-button"]:visible').count())
    except Exception:
        return False


def is_logged_in(page) -> bool:
    url = urlparse(page.url)
    host = url.hostname or ''
    if url.scheme != 'https' or host not in ('tiktok.com', 'www.tiktok.com') or url.path.startswith('/login'):
        return False
    try:
        if page.locator('[data-e2e="top-login-button"]:visible').count():
            return False
    except Exception:
        return False

    logged_in_elements = [
        '#main-content-messages:visible',
        '[data-e2e="inbox-icon"]:visible',
        '.css-19p0p2f-DivInboxContainer:visible',
    ]
    for selector in logged_in_elements:
        try:
            if page.locator(selector).is_visible():
                return True
        except Exception:
            continue
    return False


def wait_for_authenticated_page(page, timeout_ms: int = 20000) -> bool:
    try:
        page.locator('#main-content-messages:visible, [data-e2e="inbox-icon"]:visible, .css-19p0p2f-DivInboxContainer:visible').first.wait_for(
            state='visible', timeout=timeout_ms,
        )
    except Exception:
        return False
    return is_logged_in(page)
