from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import threading
import time
import webbrowser
from dataclasses import asdict, is_dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

PROJECT_ROOT = Path(__file__).resolve().parents[1]
WEB_ROOT = Path(__file__).resolve().parent / "web"
SERVER_STATE_FILE = PROJECT_ROOT / "control" / "app_shell_server.json"
SERVER_LOCK_FILE = PROJECT_ROOT / "control" / "app_shell_server.lock"
PERF_LOG_FILE = Path(os.getenv("YARA_BASE_DIR") or PROJECT_ROOT) / "logs" / "app_shell_perf.log"
SLOW_REQUEST_MS = int(os.getenv("APP_SHELL_SLOW_REQUEST_MS", "250"))
MAX_JSON_BODY_BYTES = 2 * 1024 * 1024
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'; "
    "object-src 'none'; connect-src 'self'; img-src 'self' data:; script-src 'self'; style-src 'self'",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from yara_app.local_login import LocalLogin  # noqa: E402
from yara_app.log_events import classify_log_line  # noqa: E402
from yara_app.project_adapter import ProjectAdapter  # noqa: E402
from yara_app.redaction import redact_secrets, redact_value  # noqa: E402
from yara_app.scheduler import schedule_enabled  # noqa: E402
from yara_app.single_instance import SingleInstanceGuard  # noqa: E402
from yara_app.telegram_setup import TelegramSetup  # noqa: E402

LOG_LABELS = {
    "worker_stdout": "Запуск отправки",
    "log": "События отправки",
    "auth_debug": "Вход в TikTok",
    "worker_scheduler": "Планировщик Windows",
    "worker_queue": "Очередь",
    "launcher_log": "Запуск приложения",
    "telegram_log": "Бот Telegram",
    "app_shell_perf": "Быстродействие",
}
PROFILE_LOGS = {"worker_stdout", "log", "auth_debug"}
LOG_FILTERS = {"all", "errors", "warnings", "success", "important"}


def json_ready(value: Any) -> Any:
    if is_dataclass(value):
        return json_ready(asdict(value))
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(key): json_ready(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [json_ready(item) for item in value]
    return value


def read_json_body(handler: BaseHTTPRequestHandler) -> dict[str, Any]:
    raw_length = (handler.headers.get("Content-Length") or "0").strip()
    try:
        length = int(raw_length)
    except ValueError:
        raise ValueError("Invalid Content-Length header.") from None
    if length < 0:
        raise ValueError("Invalid Content-Length header.")
    if length > MAX_JSON_BODY_BYTES:
        raise ValueError(f"Request body exceeds the {MAX_JSON_BODY_BYTES // (1024 * 1024)} MB limit.")
    if length <= 0:
        return {}
    payload = handler.rfile.read(length)
    if len(payload) != length:
        raise ValueError("Incomplete request body.")
    try:
        decoded = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Request body must be valid UTF-8 JSON.") from exc
    if not isinstance(decoded, dict):
        raise ValueError("JSON request body must be an object.")
    return decoded


def find_free_port(preferred: int) -> int:
    for port in [preferred, *range(preferred + 1, preferred + 40)]:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise RuntimeError("No free localhost port found.")


def write_server_state(port: int, url: str) -> None:
    try:
        SERVER_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        SERVER_STATE_FILE.write_text(
            json.dumps(
                {
                    "pid": os.getpid(),
                    "port": port,
                    "url": url,
                    "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
    except OSError:
        pass


def read_live_server_url() -> str | None:
    try:
        payload = json.loads(SERVER_STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return None
    url = str(payload.get("url") or "").strip()
    if not url:
        return None
    parsed = urlparse(url)
    host = parsed.hostname or ""
    port = int(parsed.port or 0)
    if host not in {"127.0.0.1", "localhost"} or port <= 0:
        return None
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return url
    except OSError:
        return None


def append_perf_log(method: str, path: str, elapsed_ms: float) -> None:
    if elapsed_ms < SLOW_REQUEST_MS:
        return
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {method} {path} {elapsed_ms:.1f}ms\n"
    try:
        PERF_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with PERF_LOG_FILE.open("a", encoding="utf-8") as handle:
            handle.write(line)
    except OSError:
        pass
    if os.getenv("APP_SHELL_PERF_STDOUT") == "1":
        print(f"[perf] {method} {path} {elapsed_ms:.1f}ms", flush=True)


def int_query(params: dict[str, list[str]], name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int((params.get(name) or [default])[0])
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(maximum, value))


def normalize_log_filter(value: str) -> str:
    mode = str(value or "all").strip().lower()
    aliases = {
        "error": "errors",
        "warning": "warnings",
        "successes": "success",
        "ok": "success",
        "critical": "important",
    }
    mode = aliases.get(mode, mode)
    return mode if mode in LOG_FILTERS else "all"


def journal_filters(line: str, kind: str) -> set[str]:
    categories = {"all"}
    severity = {"error": "errors", "warning": "warnings", "success": "success"}.get(kind)
    if severity:
        categories.update((severity, "important"))
    elif any(token in line for token in ("auth", "login", "captcha", "409")):
        categories.add("important")
    return categories


def journal_tail(path: Path, limit: int) -> tuple[list[str], float | None, bool]:
    """Read the newest lines and timestamp from the same file, even during rotation."""
    try:
        with path.open("rb") as stream:
            stat = os.fstat(stream.fileno())
            offset = stat.st_size
            start = max(0, offset - 2 * 1024 * 1024)
            blocks = []
            breaks = 0
            while offset > start and breaks <= limit:
                size = min(offset - start, 65536)
                offset -= size
                stream.seek(offset)
                block = stream.read(size)
                breaks += block.count(b"\n")
                blocks.append(block)
    except FileNotFoundError:
        return [], None, False
    data = b"".join(reversed(blocks))
    truncated = offset > 0 and breaks <= limit
    if offset and b"\n" in data[:-1]:
        data = data.partition(b"\n")[2]
    records = [line for line in data.decode("utf-8-sig", errors="replace").splitlines() if line.strip()]
    return records[-limit:], stat.st_mtime, truncated


class AppShellHandler(BaseHTTPRequestHandler):
    adapter = ProjectAdapter(PROJECT_ROOT)
    _diagnostics_cache: dict[str, Any] | None = None
    _diagnostics_cache_at = 0.0
    _diagnostics_cache_ttl = 5.0
    _live_cache: dict[str, Any] | None = None
    _live_cache_at = 0.0
    _live_cache_ttl = 1.25
    _schedule_lock = threading.Lock()
    _process_action_lock = threading.Lock()
    _diagnostic_run_lock = threading.Lock()
    _login_lock = threading.Lock()
    _login_service = None

    @classmethod
    def _login(cls):
        with cls._login_lock:
            if cls._login_service is None or cls._login_service.adapter is not cls.adapter:
                if cls._login_service is not None:
                    cls._login_service.close()
                cls._login_service = LocalLogin(cls.adapter)
            return cls._login_service

    server_version = "TikTokHeartDesktop/2.1"

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(15)

    def parse_request(self) -> bool:
        if not super().parse_request():
            return False
        port = self.server.server_address[1]
        hosts = {f'127.0.0.1:{port}', f'localhost:{port}'}
        host = self.headers.get('Host', '').lower()
        origin = self.headers.get('Origin')
        valid_origin = origin is None or origin == f'http://{host}'
        if (len(self.headers.get_all('Host', [])) != 1 or host not in hosts
                or not valid_origin or self.headers.get('Sec-Fetch-Site') == 'cross-site'):
            self.send_error(HTTPStatus.FORBIDDEN, 'Local same-origin requests only')
            self.close_connection = True
            return False
        if self.command == 'POST' and (
                self.headers.get('Content-Type', '').split(';')[0].strip().lower() != 'application/json'
                or self.headers.get('Transfer-Encoding')
                or len(self.headers.get_all('Content-Length', [])) != 1):
            self.send_error(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, 'Expected JSON with Content-Length')
            self.close_connection = True
            return False
        return True

    def log_message(self, fmt: str, *args: Any) -> None:
        if os.getenv("APP_SHELL_HTTP_LOG") != "1":
            return
        timestamp = time.strftime("%H:%M:%S")
        print(f"[{timestamp}] {self.address_string()} {fmt % args}")

    def _send_json(self, payload: Any, status: int = 200, *, recovery_phrase: bool = False) -> None:
        safe = redact_value(json_ready(payload))
        if recovery_phrase:
            # Only the explicit, origin-checked local recovery POST may reveal
            # this field. Diagnostics and ordinary JSON keep redacting it.
            safe['data']['phrase'] = payload['data']['phrase']
        body = json.dumps(safe, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self._send_security_headers()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionError):
            self.close_connection = True

    def _send_error_json(self, exc: Exception, status: int = 500) -> None:
        self._send_json({"ok": False, "error": redact_secrets(str(exc)), "type": type(exc).__name__}, status)

    def _send_security_headers(self) -> None:
        for name, value in SECURITY_HEADERS.items():
            self.send_header(name, value)

    @classmethod
    def _clear_diagnostics_cache(cls) -> None:
        cls._diagnostics_cache = None
        cls._diagnostics_cache_at = 0.0
        cls._live_cache = None
        cls._live_cache_at = 0.0

    def _get_diagnostics(self, *, fresh: bool = False) -> Any:
        now = time.time()
        cached = self.__class__._diagnostics_cache
        cache_age = now - self.__class__._diagnostics_cache_at
        if not fresh and cached is not None and cache_age < self.__class__._diagnostics_cache_ttl:
            return cached
        data = self.adapter.diagnostics()
        self.__class__._diagnostics_cache = data
        self.__class__._diagnostics_cache_at = now
        return data

    def _get_live_status(self, *, fresh: bool = False) -> Any:
        now = time.time()
        cached = self.__class__._live_cache
        cache_age = now - self.__class__._live_cache_at
        if not fresh and cached is not None and cache_age < self.__class__._live_cache_ttl:
            return cached
        data = self.adapter.live_status()
        self.__class__._live_cache = data
        self.__class__._live_cache_at = now
        return data

    def _send_static(self, request_path: str) -> None:
        rel = "index.html" if request_path in {"", "/"} else request_path.lstrip("/")
        target = (WEB_ROOT / rel).resolve()
        try:
            target.relative_to(WEB_ROOT.resolve())
        except ValueError:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        if not target.exists() or not target.is_file():
            target = WEB_ROOT / "index.html"
        suffix = target.suffix.lower()
        content_type = {
            ".html": "text/html; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".png": "image/png",
            ".ico": "image/x-icon",
            ".svg": "image/svg+xml",
        }.get(suffix, "application/octet-stream")
        body = target.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        self._send_security_headers()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        started = time.perf_counter()
        try:
            try:
                if parsed.path == '/api/telegram/settings':
                    self._send_json({'ok': True, 'data': TelegramSetup(self.adapter).public_settings()})
                    return
                # /api/live обновляет текущие показатели, /api/diagnostics собирает данные панелей.
                # Проверки конкретного профиля и их история находятся в /api/checks.
                if parsed.path == "/api/diagnostics":
                    query = parse_qs(parsed.query)
                    self._send_json({"ok": True, "data": self._get_diagnostics(fresh=query.get("fresh") == ["1"])})
                    return
                if parsed.path in {'/api/checks', '/api/checks/history'}:
                    from yara_app.diagnostic_service import DiagnosticService
                    service = DiagnosticService(self.adapter)
                    query = parse_qs(parsed.query)
                    data = service.history() if parsed.path.endswith('/history') else service.collect(
                        (query.get('profile_key') or [None])[0])
                    self._send_json({'ok': True, 'data': data})
                    return
                if parsed.path == "/api/live":
                    query = parse_qs(parsed.query)
                    self._send_json({"ok": True, "data": self._get_live_status(fresh=query.get("fresh") == ["1"])})
                    return
                if parsed.path == '/api/worker-exit':
                    query = parse_qs(parsed.query)
                    pid = int(query.get('pid', ['0'])[0])
                    if pid <= 0:
                        raise ValueError('Не указан процесс отправки.')
                    stamp = query.get('started_at', [''])[0]
                    changed = self.adapter.wait_for_worker_exit(pid, float(stamp) if stamp else None)
                    if changed:
                        self._clear_diagnostics_cache()
                    self._send_json({'ok': True, 'data': {'changed': changed}})
                    return
                if parsed.path in {'/api/login/status', '/api/login/photo'}:
                    sid = (parse_qs(parsed.query).get('id') or [''])[0]
                    if parsed.path.endswith('/photo'):
                        image = self._login().image(sid)
                        self.send_response(200)
                        self.send_header('Content-Type', 'image/png')
                        self.send_header('Content-Length', str(len(image)))
                        self.send_header('Cache-Control', 'no-store')
                        self._send_security_headers()
                        self.end_headers()
                        self.wfile.write(image)
                    else:
                        self._send_json({'ok': True, 'data': self._login().status(sid)})
                    return
                if parsed.path == "/api/chrome-profiles":
                    self._send_json({"ok": True, "data": self.adapter.list_google_chrome_profiles()})
                    return
                if parsed.path == "/api/browser-profile":
                    query = parse_qs(parsed.query)
                    profile_key = self._browser_profile_key((query.get("profile_key") or [""])[0])
                    self._send_json({"ok": True, "data": self.adapter.browser_profile_summary(profile_key)})
                    return
                if parsed.path == "/api/profiles":
                    self._send_json({"ok": True, "data": self.adapter.get_profiles()})
                    return
                if parsed.path in {'/api/profile-overview', '/api/profile-messages'}:
                    key = (parse_qs(parsed.query).get('profile_key') or [''])[0].strip()
                    if not key:
                        raise ValueError('Выберите профиль.')
                    result = (self.adapter.get_profile_overview(key, compact=parse_qs(parsed.query).get('compact') == ['1']) if parsed.path.endswith('overview')
                              else self.adapter.get_profile_messages(key))
                    self._send_json({'ok': True, 'data': result})
                    return
                if parsed.path == '/api/worker-queue':
                    self._send_json({'ok': True, 'data': self.adapter.worker_queue().snapshot()})
                    return
                if parsed.path == '/api/protection':
                    from yara_app.profile_keys import ProfileProtection
                    self._send_json({'ok': True, 'data': ProfileProtection(self.adapter.base_dir).status()})
                    return
                if parsed.path.startswith('/api/protection/'):
                    self._send_json({'ok': False, 'error': 'Используйте кнопки в разделе «Защита».'}, status=405)
                    return
                if parsed.path == "/api/schedule":
                    self._send_json({"ok": True, "data": self.adapter.get_worker_schedule_status()})
                    return
                if parsed.path == "/api/message-pool":
                    self._send_json({"ok": True, "data": self.adapter.get_message_pool_snapshot()})
                    return
                if parsed.path == "/api/logs":
                    self._handle_get_logs(parsed.query)
                    return
                if parsed.path == "/api/diagnostics-text":
                    diag = self._get_diagnostics(fresh=True)
                    self._send_json({"ok": True, "data": {"text": self._build_diagnostics_text(diag)}})
                    return
            except ValueError as exc:
                self._send_error_json(exc, HTTPStatus.BAD_REQUEST)
                return
            except Exception as exc:  # noqa: BLE001
                self._send_error_json(exc)
                return
            self._send_static(parsed.path)
        finally:
            if parsed.path != '/api/worker-exit':
                append_perf_log("GET", parsed.path, (time.perf_counter() - started) * 1000)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        started = time.perf_counter()
        try:
            try:
                payload = read_json_body(self)
                self._clear_diagnostics_cache()
                if parsed.path in {'/api/checks/run', '/api/checks/self-test'}:
                    from yara_app.diagnostic_service import DiagnosticService
                    if not self._diagnostic_run_lock.acquire(blocking=False):
                        self._send_json({'ok': False, 'error': 'Проверка уже выполняется. Дождитесь результата.'}, status=409)
                        return
                    try:
                        report = DiagnosticService(self.adapter).run(str(payload.get('profile_key') or '') or None,
                                                                    self_test=parsed.path.endswith('/self-test'))
                        self._send_json({'ok': True, 'data': report})
                    finally:
                        self._diagnostic_run_lock.release()
                    return
                if parsed.path.startswith('/api/protection/'):
                    from yara_app.profile_keys import ProfileProtection
                    from yara_app.profile_vault import enable_protection
                    protection = ProfileProtection(self.adapter.base_dir)
                    if parsed.path == '/api/protection/enable':
                        result = enable_protection(self.adapter)
                    elif parsed.path == '/api/protection/recovery':
                        self._send_json({'ok': True, 'data': protection.recovery()}, recovery_phrase=True)
                        return
                    elif parsed.path == '/api/protection/restore':
                        if self.adapter.get_worker_status().running or self.adapter.get_telegram_bot_status().running:
                            raise ValueError('Сначала остановите отправку и управление Telegram.')
                        result = protection.restore(payload.get('package') or {}, str(payload.get('phrase') or ''))
                    else:
                        raise ValueError('Неизвестное действие защиты.')
                    self._send_json({'ok': True, 'data': result})
                    return
                if parsed.path.startswith('/api/login/'):
                    action = parsed.path.rsplit('/', 1)[-1]
                    sid = str(payload.get('id') or '')
                    service = self._login()
                    if action == 'start':
                        result = service.start(str(payload.get('profile') or ''), str(payload.get('method') or ''))
                    elif action == 'input':
                        result = service.submit(sid, str(payload.get('value') or ''))
                    elif action in {'cancel', 'check', 'refresh', 'request_code'}:
                        result = service.command(sid, action)
                    else:
                        raise ValueError('Неизвестный шаг входа.')
                    self._send_json({'ok': True, 'data': result})
                    return
                if parsed.path.startswith('/api/telegram/'):
                    setup = TelegramSetup(self.adapter)
                    token = str(payload.get('token') or '')
                    if parsed.path == '/api/telegram/settings':
                        result = setup.save(payload)
                    elif parsed.path == '/api/telegram/check':
                        result = setup.check(token)
                    elif parsed.path == '/api/telegram/chats':
                        result = setup.discover_chats(token)
                    elif parsed.path == '/api/telegram/test':
                        result = setup.test_notification()
                    elif parsed.path == '/api/telegram/botfather':
                        webbrowser.open('https://t.me/BotFather')
                        result = {'opened': True}
                    else:
                        raise ValueError('Неизвестная операция Telegram.')
                    self._send_json({'ok': True, 'data': result})
                    return
                if parsed.path in {"/api/action", "/api/profile-action"}:
                    with self._process_action_lock:
                        try:
                            if parsed.path == "/api/action":
                                self._handle_action(payload)
                            else:
                                self._handle_profile_action(payload)
                        finally:
                            # A refresh during a long stop can cache a process that has since exited.
                            self._clear_diagnostics_cache()
                    return
                if parsed.path == '/api/worker-queue/cancel':
                    removed = self.adapter.worker_queue().cancel(
                        str(payload.get('profile') or '') or None, expected_token=payload.get('cancel_token') or ''
                    )
                    self._send_json({'ok': True, 'data': {'removed': removed}})
                    return
                if parsed.path == '/api/worker-queue/resume':
                    self.adapter.resume_displayed_queue(str(payload.get('resume_token') or ''))
                    self._clear_diagnostics_cache()
                    self._send_json({'ok': True, 'data': {'resumed': True}})
                    return
                if parsed.path == "/api/schedule":
                    self._handle_schedule(payload)
                    return
                if parsed.path == "/api/message-pool":
                    self._handle_message_pool(payload)
                    return
                if parsed.path == "/api/message-pool/backup":
                    self._handle_message_pool_backup(payload)
                    return
                if parsed.path == '/api/profile-messages':
                    revision = str(payload.get('revision') or '')
                    if not revision:
                        raise ValueError('Сначала загрузите сообщения профиля.')
                    result = self.adapter.save_profile_messages(str(payload.get('profile_key') or ''),
                        str(payload.get('text') or ''), use_shared=payload.get('use_shared') is True,
                        expected_revision=revision)
                    self._send_json({'ok': True, 'data': result})
                    return
                if parsed.path == "/api/target-action":
                    self._handle_target_action(payload)
                    return
                if parsed.path == "/api/open-path":
                    self._handle_open_path(payload)
                    return
                if parsed.path == "/api/export-diagnostics":
                    self._handle_export_diagnostics(payload)
                    return
                if parsed.path == "/api/project-backup":
                    self._handle_project_backup(payload)
                    return
                if parsed.path == "/api/auth-backup":
                    self._handle_auth_backup(payload)
                    return
                if parsed.path == "/api/import-chrome":
                    self._handle_import_chrome(payload)
                    return
                if parsed.path in {"/api/dedicated-login/open", "/api/dedicated-login/verify", "/api/dedicated-login/cancel"}:
                    profile_key = self._browser_profile_key(payload.get("bot_profile_key"))
                    if parsed.path.endswith("/open"):
                        result = self.adapter.begin_dedicated_login(profile_key)
                    elif parsed.path.endswith("/verify"):
                        result = self.adapter.finish_dedicated_login(profile_key)
                    else:
                        result = self.adapter.cancel_dedicated_login(profile_key)
                    self._clear_diagnostics_cache()
                    self._send_json({"ok": True, "data": result})
                    return
                if parsed.path == "/api/import-chrome-request":
                    result = self.adapter.import_chrome_request(
                        request_text=payload.get("request_text", ""),
                        bot_profile_key=self._browser_profile_key(payload.get("bot_profile_key")),
                    )
                    self._send_json({"ok": True, "data": result})
                    return
                if parsed.path == "/api/compact-browser":
                    self._handle_compact_browser(payload)
                    return
                if parsed.path == "/api/prune-browser-backups":
                    self._handle_prune_browser_backups(payload)
                    return
                if parsed.path == "/api/delete-backups":
                    self._handle_delete_backups(payload)
                    return
                if parsed.path == "/api/restore-auth-backup":
                    self._handle_restore_auth_backup(payload)
                    return
                if parsed.path == "/api/validate-auth-backup":
                    self._handle_validate_auth_backup(payload)
                    return
                if parsed.path == "/api/maintenance":
                    self._handle_maintenance(payload)
                    return
                if parsed.path == "/api/worker-self-test":
                    self._handle_worker_self_test(payload)
                    return
            except ValueError as exc:
                self._send_error_json(exc, HTTPStatus.BAD_REQUEST)
                return
            except Exception as exc:  # noqa: BLE001
                self._send_error_json(exc)
                return
            self._send_error_json(RuntimeError("Unknown endpoint"), HTTPStatus.NOT_FOUND)
        finally:
            append_perf_log("POST", parsed.path, (time.perf_counter() - started) * 1000)

    def _handle_action(self, payload: dict[str, Any]) -> None:
        action = str(payload.get("action") or "").strip()
        if action == "start_all":
            result = self.adapter.start_all()
        elif action == "stop_all":
            result = self.adapter.stop_all()
        elif action == "restart_all":
            result = self.adapter.restart_all()
        elif action == "start_worker":
            result = self.adapter.start_worker()
        elif action == "stop_worker":
            result = self.adapter.stop_worker()
        elif action == "restart_worker":
            result = self.adapter.restart_worker()
        elif action == "start_telegram":
            result = self.adapter.start_telegram_bot()
        elif action == "stop_telegram":
            result = self.adapter.stop_telegram_bot()
        elif action == "clear_telegram_lock":
            result = self.adapter.clear_telegram_lock()
        elif action == "reset_runtime_flags":
            result = self.adapter.reset_runtime_flags()
        elif action == "toggle_pause":
            state = self.adapter.get_control_state()
            result = self.adapter.set_paused(not bool(state.get("paused")))
        elif action == "toggle_dry_run":
            state = self.adapter.get_control_state()
            result = self.adapter.set_dry_run(not bool(state.get("dry_run")))
        else:
            raise ValueError(f"Unknown action: {action}")
        self._send_json({"ok": True, "data": result})

    def _handle_get_logs(self, raw_query: str) -> None:
        params = parse_qs(raw_query, keep_blank_values=True)
        name = str((params.get("name") or ["worker_stdout"])[0]).strip()
        lines = int_query(params, "lines", 160, 40, 900)
        mode = normalize_log_filter(str((params.get("filter") or ["all"])[0]))
        search = str((params.get("search") or [""])[0]).strip().lower()
        if name not in LOG_LABELS:
            raise ValueError("Выберите доступный источник журнала.")
        profile_key = (params.get("profile_key") or [None])[0] if name in PROFILE_LOGS else None
        paths = self.adapter.log_files(profile_key)
        path = paths[name]
        raw_lines, modified_at, truncated = journal_tail(path, lines)
        alternate = None
        if name in {"worker_stdout", "log"}:
            other = "log" if name == "worker_stdout" else "worker_stdout"
            try:
                candidate = paths[other].stat()
                newest = params.get("newest") == ["1"]
                if candidate.st_size and (not raw_lines or (newest and candidate.st_mtime > modified_at)):
                    if newest:
                        fresh, stamp, limited = journal_tail(paths[other], lines)
                        if fresh and (not raw_lines or stamp > modified_at):
                            name, path = other, paths[other]
                            raw_lines, modified_at, truncated = fresh, stamp, limited
                    else:
                        alternate = other
            except OSError:
                pass
        filtered = []
        counts = dict.fromkeys(LOG_FILTERS, 0)
        for line in raw_lines:
            low = line.lower()
            if search and search not in low:
                continue
            kind = classify_log_line(line)
            categories = journal_filters(low, kind)
            for entry in categories:
                counts[entry] += 1
            if mode in categories:
                filtered.append({"text": line, "kind": kind})
        self._send_json({
            "ok": True,
            "data": {
                "name": name,
                "label": LOG_LABELS.get(name, name),
                "profile_key": path.parent.parent.name if name in PROFILE_LOGS else None,
                "path": str(path),
                "exists": modified_at is not None,
                "modified_at": modified_at,
                "truncated": truncated,
                "alternate": alternate,
                "counts": counts,
                "line_limit": lines,
                "filter": mode,
                "search": search,
                "shown": len(filtered),
                "total": len(raw_lines),
                "options": [{"value": key, "label": label, "profile": key in PROFILE_LOGS}
                            for key, label in LOG_LABELS.items()],
                "filters": sorted(LOG_FILTERS),
                "lines": filtered,
            },
        })

    def _build_diagnostics_text(self, diag: dict[str, Any]) -> str:
        health = dict(diag.get("health") or {})
        browser = dict(diag.get("browser_profile") or {})
        schedule = dict(diag.get("worker_schedule") or {})
        automatic = schedule_enabled(schedule)
        run = dict(diag.get("run") or {})
        lines = [
            "TikTok Heart diagnostics",
            "",
            "Summary",
            f"Готовность: {health.get('score', 0)}/100 · {health.get('summary') or '—'}",
            f"Worker: {'running' if dict(diag.get('worker') or {}).get('running') else 'stopped'}",
            f"Telegram: {'running' if dict(diag.get('telegram_bot') or {}).get('running') else 'stopped'}",
            f"Active profile: {dict(diag.get('state') or {}).get('active_profile') or '—'}",
            f"Messages: {dict(diag.get('message_pool_details') or {}).get('unique_count', 0)} unique",
            "",
            "Browser",
            f"user_data: {browser.get('user_data_dir') or '—'}",
            f"cookies: {'yes' if browser.get('cookies_exists') else 'no'}",
            f"needs recovery: {'yes' if browser.get('needs_recovery') else 'no'}",
            f"size: {browser.get('size_bytes', 0)} bytes",
            "",
            "Schedule",
            f"installed: {'unknown' if automatic is None else 'yes' if schedule.get('installed') else 'no'}",
            f"enabled: {'unknown' if automatic is None else 'yes' if automatic else 'no'}",
            f"triggers: windows={bool(schedule.get('at_startup') or schedule.get('at_logon'))}, 12h={bool(schedule.get('every_12_hours'))}",
            f"next run: {(schedule.get('next_run_time') if automatic else None) or '—'}",
            "",
            "Current run",
            json.dumps(run, ensure_ascii=False, indent=2),
            "",
            "Issues",
        ]
        issues = list(health.get("issues") or [])
        if issues:
            lines.extend(f"- [{item.get('severity')}] {item.get('title')}: {item.get('details')}" for item in issues)
        else:
            lines.append("- none")
        lines.extend(["", "Raw diagnostics", json.dumps(diag, ensure_ascii=False, indent=2)])
        return "\n".join(lines).strip() + "\n"

    def _handle_schedule(self, payload: dict[str, Any]) -> None:
        if not self.__class__._schedule_lock.acquire(blocking=False):
            cached = self.adapter.get_worker_schedule_status_cached(max_age_seconds=300.0)
            self._send_json({"ok": True, "data": {**cached, "busy": True}})
            return
        enabled = bool(payload.get("enabled", True))
        try:
            if not enabled:
                result = self.adapter.unregister_worker_schedule()
            else:
                result = self.adapter.register_worker_schedule(
                    at_startup=True,
                    at_logon=False,
                    every_12_hours=bool(payload.get("every_12_hours", True)),
                    first_run_at=self._schedule_first_run_anchor(),
                )
            self._send_json({"ok": True, "data": result})
        finally:
            self.__class__._schedule_lock.release()

    def _schedule_first_run_anchor(self) -> str | None:
        state = self.adapter.get_control_state()
        active_profile = str(state.get("active_profile") or "") or None
        queue = self.adapter.queue_snapshot(active_profile)
        if int(queue.get("target_count") or 0) <= 0:
            return None
        if int(queue.get("ready_count") or 0) > 0:
            return None
        first_run_at = str(queue.get("next_send_at_text") or "").strip()
        return first_run_at or None

    def _handle_message_pool(self, payload: dict[str, Any]) -> None:
        revision = str(payload.get('revision') or '')
        if not revision:
            raise ValueError('Сначала загрузите общий набор сообщений.')
        text = str(payload.get("text") or "")
        if bool(payload.get("normalize", True)):
            text = self.adapter.normalize_message_pool_text(text)
        result = self.adapter.save_message_pool_text_raw(
            text, expected_revision=revision, backup=bool(payload.get("backup", True)),
        )
        self._send_json({"ok": True, "data": result})

    def _handle_message_pool_backup(self, payload: dict[str, Any]) -> None:
        text = payload.get("text")
        backup = self.adapter.create_message_pool_backup(str(text) if text is not None else None)
        self._send_json({"ok": True, "data": {"path": str(backup), "name": backup.name}})

    def _handle_profile_action(self, payload: dict[str, Any]) -> None:
        action = str(payload.get("action") or "").strip()
        index = int(payload.get("index") or 0)
        profile_key = str(payload.get("profile_key") or "").strip()
        if action == "create":
            result = self.adapter.create_profile(profile_key)
        elif action == "set_active":
            result = self.adapter.set_active_profile_key(profile_key) if profile_key else self.adapter.set_active_profile(index)
        elif action in {"enable", "disable"}:
            if not profile_key:
                raise ValueError("Выберите профиль.")
            result = self.adapter.set_profile_enabled(profile_key, action == "enable")
        elif action == "toggle":
            result = self.adapter.toggle_profile_key(profile_key) if profile_key else self.adapter.toggle_profile(index)
        elif action == 'start':
            if not profile_key:
                raise ValueError('Выберите профиль для отправки.')
            result = self.adapter.start_displayed_profile(profile_key, payload.get('launch_revision'))
        elif action == 'stop':
            if not profile_key:
                raise ValueError('Выберите профиль для остановки.')
            result = self.adapter.stop_displayed_worker(profile_key, payload.get('pid'), payload.get('started_at'))
        elif action == 'cancel_queue':
            if not profile_key:
                raise ValueError('Выберите профиль для отмены ожидания.')
            result = {'removed': self.adapter.worker_queue().cancel(
                profile_key, expected_token=payload.get('cancel_token') or ''
            )}
        else:
            raise ValueError(f"Unknown profile action: {action}")
        self._send_json({"ok": True, "data": result})

    def _handle_target_action(self, payload: dict[str, Any]) -> None:
        action = str(payload.get("action") or "").strip()
        profile_key = str(payload.get("profile_key") or "") or None
        target_name = str(payload.get("target_name") or "").strip()
        if not target_name:
            raise ValueError("target_name is required")
        if action == "add":
            result = self.adapter.add_target(profile_key or '', target_name, str(payload.get('profile_url') or ''))
        elif action == 'remove':
            result = self.adapter.remove_target(profile_key or '', int(payload.get('index', -1)),
                expected_name=target_name, expected_url=payload.get('profile_url'))
        elif action in {"reset_cooldown", "set_streak"}:
            with self.adapter.displayed_target(profile_key or '', target_name, str(payload.get('profile_url') or '')):
                if action == "reset_cooldown":
                    removed, path = self.adapter.reset_target_cooldown(
                        target_name, profile_key, reviewed_guard=str(payload.get('reviewed_guard') or '')
                    )
                    result = {"removed": removed, "path": path}
                else:
                    value = payload.get("value")
                    if type(value) is not int or value < 0:
                        raise ValueError('Введите целое число от нуля.')
                    written, path = self.adapter.set_target_streak(target_name, value, profile_key)
                    result = {"written": written, "path": path, "value": value}
        else:
            raise ValueError(f"Unknown target action: {action}")
        self._send_json({"ok": True, "data": result})

    def _browser_profile_key(self, value: Any) -> str:
        # Удалённый или пустой профиль не должен незаметно стать профилем расписания.
        if not isinstance(value, str) or not value.strip() or not any(p.key == value for p in self.adapter.get_profiles()):
            raise ValueError("Выберите существующий профиль для работы с браузером.")
        return value

    def _resolve_project_path(self, payload: dict[str, Any]) -> Path:
        kind = str(payload.get("kind") or "").strip()
        if kind == "project":
            return PROJECT_ROOT
        if kind == "logs":
            return self.adapter.get_active_profile_logs_dir()
        if kind == "common_logs":
            return self.adapter.get_common_logs_dir()
        if kind == "backups":
            target = self.adapter.base_dir / "backups"
            target.mkdir(parents=True, exist_ok=True)
            return target
        if kind == "browser_profile":
            key = self._browser_profile_key(payload.get("bot_profile_key"))
            return Path(self.adapter.browser_profile_summary(key)["user_data_dir"])

        raw = str(payload.get("path") or "").strip()
        if not raw:
            raise ValueError("path is required")
        target = Path(raw)
        if not target.is_absolute():
            target = PROJECT_ROOT / target
        target = target.resolve()
        allowed_roots = [PROJECT_ROOT.resolve()]
        try:
            for root in allowed_roots:
                target.relative_to(root)
                return target
        except ValueError as exc:
            raise ValueError(f"Refusing to open path outside project: {target}") from exc
        return target

    def _handle_open_path(self, payload: dict[str, Any]) -> None:
        target = self._resolve_project_path(payload)
        if not target.exists():
            raise FileNotFoundError(str(target))
        if os.name == "nt":
            os.startfile(str(target))  # type: ignore[attr-defined]
        else:
            import subprocess

            opener = "open" if sys.platform == "darwin" else "xdg-open"
            subprocess.Popen([opener, str(target)])
        self._send_json({"ok": True, "data": {"path": str(target)}})

    def _handle_export_diagnostics(self, payload: dict[str, Any]) -> None:
        fmt = str(payload.get("format") or "json").strip().lower()
        if fmt not in {"json", "txt"}:
            raise ValueError("format must be json or txt")
        diag = redact_value(self.adapter.diagnostics())
        target_dir = self.adapter.get_common_logs_dir()
        target_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        if fmt == "json":
            target = target_dir / f"diagnostics_export_{stamp}.json"
            target.write_text(json.dumps(json_ready(diag), ensure_ascii=False, indent=2), encoding="utf-8")
        else:
            target = target_dir / f"diagnostics_export_{stamp}.txt"
            target.write_text(self._build_diagnostics_text(diag), encoding="utf-8")
        self._send_json({"ok": True, "data": {"path": str(target), "name": target.name}})

    def _handle_project_backup(self, _payload: dict[str, Any]) -> None:
        result = self.adapter.create_public_project_backup()
        self._send_json({"ok": True, "data": result})

    def _handle_auth_backup(self, payload: dict[str, Any]) -> None:
        result = self.adapter.create_auth_backup(
            profile_key=self._browser_profile_key(payload.get("bot_profile_key")),
        )
        self._send_json({"ok": True, "data": result})

    def _handle_import_chrome(self, payload: dict[str, Any]) -> None:
        result = self.adapter.import_google_chrome_profile(
            chrome_profile_id=str(payload.get("chrome_profile_id") or "Default"),
            bot_profile_key=self._browser_profile_key(payload.get("bot_profile_key")),
            copy_mode=str(payload.get("copy_mode") or "tiktok_session"),
        )
        self._send_json({"ok": True, "data": result})

    def _handle_compact_browser(self, payload: dict[str, Any]) -> None:
        result = self.adapter.compact_browser_profile(
            profile_key=self._browser_profile_key(payload.get("bot_profile_key")),
            filter_cookies=bool(payload.get("filter_cookies", True)),
        )
        self._send_json({"ok": True, "data": result})

    def _handle_prune_browser_backups(self, payload: dict[str, Any]) -> None:
        profile_key = self._browser_profile_key(payload.get("bot_profile_key"))
        keep_latest = int(payload.get("keep_latest") or 1)
        browser_result = self.adapter.prune_browser_backups(profile_key=profile_key, keep_latest=keep_latest)
        auth_result = self.adapter.prune_auth_backups(profile_key=profile_key, keep_latest=keep_latest)
        result = {
            **browser_result,
            "removed_count": int(browser_result.get("removed_count") or 0) + int(auth_result.get("removed_count") or 0),
            "freed_bytes": int(browser_result.get("freed_bytes") or 0) + int(auth_result.get("freed_bytes") or 0),
            "browser_backups": browser_result,
            "auth_backups": auth_result,
        }
        self._send_json({"ok": True, "data": result})

    def _handle_delete_backups(self, payload: dict[str, Any]) -> None:
        raw_items = payload.get("items") or []
        if not isinstance(raw_items, list):
            raise ValueError("items must be a list")
        items = [item for item in raw_items if isinstance(item, dict)]
        result = self.adapter.delete_selected_backups(
            profile_key=self._browser_profile_key(payload.get("bot_profile_key")),
            selections=items,
        )
        self._send_json({"ok": True, "data": result})

    def _handle_restore_auth_backup(self, payload: dict[str, Any]) -> None:
        result = self.adapter.restore_auth_backup(
            profile_key=self._browser_profile_key(payload.get("bot_profile_key")),
            backup_name=str(payload.get("name") or ""),
            include_global=bool(payload.get("include_global", False)),
        )
        self._send_json({"ok": True, "data": result})

    def _handle_validate_auth_backup(self, payload: dict[str, Any]) -> None:
        result = self.adapter.validate_auth_backup(
            profile_key=self._browser_profile_key(payload.get("bot_profile_key")),
            backup_name=str(payload.get("name") or ""),
            include_global=bool(payload.get("include_global", False)),
            deep=bool(payload.get("deep", False)),
        )
        self._send_json({"ok": True, "data": result})

    def _handle_maintenance(self, payload: dict[str, Any]) -> None:
        result = self.adapter.run_maintenance(
            profile_key=self._browser_profile_key(payload.get("bot_profile_key")),
        )
        self._send_json({"ok": True, "data": result})

    def _handle_worker_self_test(self, payload: dict[str, Any]) -> None:
        result = self.adapter.worker_starter_self_test(
            no_browser=bool(payload.get("no_browser", True)),
        )
        self._send_json({"ok": True, "data": result})


def _watch_desktop(server: ThreadingHTTPServer) -> None:
    # Only the owning Tauri process holds the write end. No timer or public shutdown route.
    try:
        sys.stdin.buffer.read(1)
    finally:
        server.shutdown()


def main() -> int:
    parser = argparse.ArgumentParser(description="Modern local web shell for TikTok Heart desktop.")
    parser.add_argument("--port", type=int, default=5874)
    parser.add_argument("--open-browser", action="store_true")
    parser.add_argument("--desktop", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()

    guard = SingleInstanceGuard.acquire(SERVER_LOCK_FILE, app_name="app_shell_server")
    if guard is None:
        existing_url = read_live_server_url()
        if existing_url:
            print(f"TikTok Heart Desktop: {existing_url}", flush=True)
        return 0
    try:
        port = find_free_port(args.port)
        server = ThreadingHTTPServer(("127.0.0.1", port), AppShellHandler)
        url = f"http://127.0.0.1:{port}/"
        write_server_state(port, url)
        from yara_app.profile_vault import seal_idle_profiles
        seal_idle_profiles(AppShellHandler.adapter)
        # Opening the panel is read-only for sending. The dispatcher lives independently.
        if args.desktop:
            threading.Thread(target=_watch_desktop, args=(server,), daemon=True).start()
        print(f"TikTok Heart Desktop: {url}", flush=True)
        print("Press Ctrl+C to stop.", flush=True)

        if args.open_browser:
            threading.Timer(0.4, lambda: webbrowser.open(url)).start()

        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\nStopping...")
        finally:
            server.server_close()
            # HTTP request threads are daemons. Finish an accepted start/stop before exiting.
            with AppShellHandler._process_action_lock:
                pass
            if AppShellHandler._login_service is not None:
                AppShellHandler._login_service.close()
    finally:
        guard.release()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
