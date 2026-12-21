from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import threading
import time
import webbrowser
from contextlib import ExitStack, contextmanager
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


def _watch_desktop(server: ThreadingHTTPServer) -> None:
    # Only the owning Tauri process holds the write end. No timer or public shutdown route.
    try:
        sys.stdin.buffer.read(1)
    finally:
        server.shutdown()


def _interactive_startup() -> bool:
    return "--desktop" in sys.argv or (os.name == "nt" and "--open-browser" in sys.argv)


def _show_recovery_error(message: str, *, profile=False) -> None:
    """A read-only screen while the normal backend cannot start safely."""
    from html import escape

    title = 'Не удалось восстановить профиль' if profile else 'Не удалось завершить обновление'
    help_text = ('Закройте отдельный Chrome и перезапустите приложение. Если ошибка повторится, '
                 'сохраните папки backups, profiles и control. Не удаляйте временные файлы восстановления.'
                 if profile else 'Закройте окно и запустите приложение ещё раз. Если ошибка повторится, '
                 'сохраните папку приложения и следуйте разделу «Ручная установка» в INSTALL.md. '
                 'Не удаляйте профили и резервные копии.')

    if "--desktop" not in sys.argv and os.name == "nt" and "--open-browser" in sys.argv:
        # Browser mode has no parent listening for a URL or holding stdin open.
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, f"{message}\n\n{help_text}", f"TikTok Heart · {title}", 0x10)
        return

    body = f"""<!doctype html><html lang="ru"><meta charset="utf-8">
    <meta name="color-scheme" content="light dark"><title>TikTok Heart</title>
    <style>body{{font:17px/1.6 "Segoe UI",sans-serif;margin:12vh auto;padding:24px;max-width:620px}}
    h1{{font-size:28px}}small{{opacity:.8}}</style>
    <small>TikTok Heart · Восстановление</small><h1>{title}</h1>
    <p>{escape(message)}</p><p>{help_text}</p></html>""".encode()

    class RecoveryPage(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != "/":
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), RecoveryPage) as server:
        threading.Thread(target=_watch_desktop, args=(server,), daemon=True).start()
        print(f"TikTok Heart Desktop: http://127.0.0.1:{server.server_port}/", flush=True)
        server.serve_forever()


if __name__ == "__main__" and any(
    (PROJECT_ROOT / "release" / "source_updates" / name).exists() for name in ("installing.json", "rolling_back.json")
):
    from yara_app.source_updates import recover_entrypoint
    recover_entrypoint(PROJECT_ROOT, __file__, on_error=_show_recovery_error if _interactive_startup() else None)

from yara_app.desktop_operations import desktop_event, desktop_operation  # noqa: E402
from yara_app.fileio import file_lock  # noqa: E402
from yara_app.journal_reader import read_journal  # noqa: E402
from yara_app.journal_watch import wait_for_change  # noqa: E402
from yara_app.journal_writer import append_event  # noqa: E402
from yara_app.local_login import LocalLogin  # noqa: E402
from yara_app.native_login import LOGIN_PENDING  # noqa: E402
from yara_app.project_adapter import (  # noqa: E402
    DamagedSettings,
    PartialStopError,
    ProjectAdapter,
    QueueControlError,
    StaleWorkerError,
    WorkerBusyError,
)
from yara_app.redaction import redact_secrets, redact_value  # noqa: E402
from yara_app.restore_transaction import RestorePending  # noqa: E402
from yara_app.scheduler import OTHER_INSTALLATION, schedule_enabled  # noqa: E402
from yara_app.single_instance import SingleInstanceGuard  # noqa: E402
from yara_app.telegram_setup import TelegramSetup  # noqa: E402

UPDATE_READ = {"/api/updates/status", "/api/updates/check"}
UPDATE_WRITE = {"/api/updates/install", "/api/updates/rollback"}

# Keep only names of desktop operations, never the request fields or exception text.


def json_ready(value: Any) -> Any:
    if type(value) in (str, int, float, bool) or value is None:
        return value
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
    if not isinstance(payload, dict):
        return None
    url = str(payload.get("url") or "").strip()
    try:
        parsed = urlparse(url)
        host = parsed.hostname or ""
        port = int(parsed.port or 0)
    except ValueError:
        return None
    if host not in {"127.0.0.1", "localhost"} or port <= 0 or url != f"http://{host}:{port}/":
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


_JOURNAL_ROUTES = {"/api/logs", "/api/log-watch", "/api/journal-feed"}


class AppShellHandler(BaseHTTPRequestHandler):
    try:
        adapter = ProjectAdapter(PROJECT_ROOT if __name__ == "__main__" else os.getenv("YARA_BASE_DIR") or PROJECT_ROOT)
    except RestorePending as exc:
        if __name__ == "__main__" and _interactive_startup():
            _show_recovery_error(str(exc), profile=True)
            raise SystemExit(0) from None
        raise
    _diagnostics_cache: dict[str, Any] | None = None
    _diagnostics_cache_at = 0.0
    _diagnostics_cache_ttl = 5.0
    _live_cache: dict[str, Any] | None = None
    _live_cache_at = 0.0
    _live_cache_ttl = 1.25
    _schedule_lock = threading.Lock()
    _process_action_lock = threading.Lock()
    _update_gate = threading.Lock()
    _active_posts = 0
    _updating = False
    _restart_required = False
    _closing = False
    _diagnostic_run_lock = threading.Lock()
    _telegram_test_lock = threading.Lock()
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
        route = urlparse(getattr(self, "path", "")).path
        message = route if route in _JOURNAL_ROUTES else fmt % args
        print(f"[{timestamp}] {self.address_string()} {message}")

    def _send_json(self, payload: Any, status: int = 200, *, recovery_phrase: bool = False) -> None:
        ready = json_ready(payload)
        receipt = getattr(self, '_launch_receipt', None)
        if receipt is not None and ready.get('ok'):
            data = ready.get('data') or {}
            worker = data.get('worker') or data
            if worker.get('queued'):
                receipt.update(status='queued', queue_position=worker.get('queue_position'))
            elif worker.get('running') is True:
                receipt.update(status='running')
        operation = getattr(self, "_desktop_operation", None)
        if operation:
            self._desktop_operation = None
            if event := desktop_event(operation, ready, status):
                append_event(self.adapter.launcher_log_path, *event)
        safe = redact_value(ready)
        if recovery_phrase:
            # Only the explicit, origin-checked local recovery POST may reveal
            # this field. Diagnostics and ordinary JSON keep redacting it.
            safe['data']['phrase'] = payload['data']['phrase']
        body = json.dumps(safe, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self._send_security_headers()
        self.send_header("Content-Length", str(len(body)))
        try:
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            # A cancelled live subscription may disconnect before the headers.
            self.close_connection = True

    def _send_error_json(self, exc: Exception, status: int = 500) -> None:
        if isinstance(exc, DamagedSettings):
            self._send_json({"ok": False, "error": str(exc), "type": "DamagedSettings",
                             "settings_file": exc.settings_file, "settings_revision": exc.revision,
                             "copies": self.adapter.backups.profile_recovery_choices()
                             if exc.settings_file == "profiles" else []}, HTTPStatus.CONFLICT)
            return
        if isinstance(exc, (WorkerBusyError, StaleWorkerError, QueueControlError)):
            status = HTTPStatus.CONFLICT
        if isinstance(exc, PartialStopError):
            self._desktop_operation = None  # The adapter logged the failed steps together.
        if self._restart_required and urlparse(self.path).path in UPDATE_WRITE:
            self._send_json({"ok": False, "restart_required": True, "type": type(exc).__name__,
                             "error": "Файлы приложения могли измениться. Перезапустите приложение."}, status)
            return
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

    def _get_live_status(self, *, fresh: bool = False, startup: bool = False) -> Any:
        now = time.time()
        cached = self.__class__._live_cache
        cache_age = now - self.__class__._live_cache_at
        if not startup and not fresh and cached is not None and cache_age < self.__class__._live_cache_ttl:
            return cached
        if startup and not fresh:
            # Never serve a partial snapshot to regular refreshes.
            return self.adapter.live_status(defer_schedule=True)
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

    def _send_desktop_status(self, data: dict) -> None:
        # The update may have finished after this snapshot was cached.
        if self._restart_required:
            data = {**data, "update_restart_required": True}
        self._send_json({"ok": True, "data": data})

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
                    data = self._get_diagnostics(fresh=query.get("fresh") == ["1"])
                    if globals().get("RECOVERY_NOTICE"):
                        data = {**data, "recovery_notice": globals()["RECOVERY_NOTICE"]}
                    if notice := getattr(self.adapter, "restore_notice", ""):
                        data = {**data, "profile_restore_notice": notice}
                    self._send_desktop_status(data)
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
                    data = self._get_live_status(fresh=query.get("fresh") == ["1"], startup=query.get("startup") == ["1"])
                    self._send_desktop_status(data)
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
                if parsed.path == "/api/run-activity":
                    from yara_app.run_activity import profile_activity
                    key = (parse_qs(parsed.query).get("profile_key") or [""])[0].strip()
                    self._send_json({"ok": True, "data": profile_activity(self.adapter, key)})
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
                    protection = ProfileProtection(self.adapter.base_dir)
                    if protection.path.exists() and protection.config().get('version') == 2:
                        status = {'enabled': True, 'automatic': True}
                    else:
                        status = protection.status()
                    self._send_json({'ok': True, 'data': status})
                    return
                if parsed.path.startswith('/api/protection/'):
                    self._send_json({'ok': False, 'error': 'Для восстановления используйте раздел «Браузер».'}, status=405)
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
                if parsed.path == "/api/log-watch":
                    query = parse_qs(parsed.query)
                    revision = query.get("revision", [""])[0]
                    if not revision:
                        raise ValueError("Сначала обновите журнал.")
                    data = wait_for_change(self.adapter, query.get("name", [""])[0],
                                           query.get("profile_key", [None])[0], revision, self.connection)
                    self._send_json({"ok": True, "data": data})
                    return
                if parsed.path == "/api/journal-feed":
                    from yara_app.journal_feed import journal_feed

                    profile = parse_qs(parsed.query).get("profile_key", [""])[0]
                    self._send_json({"ok": True, "data": journal_feed(self.adapter, profile)})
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
            # Reading a slow performance log must not append to the same file
            # or wake the subscription that just triggered this request.
            if parsed.path != '/api/worker-exit' and parsed.path not in _JOURNAL_ROUTES:
                append_perf_log("GET", parsed.path, (time.perf_counter() - started) * 1000)

    @staticmethod
    def _allowed_before_restart(path: str, payload: dict[str, Any]) -> bool:
        # A scheduled process can start after replacement, while this window is
        # still open. Keep stop and pause available, without allowing a resume.
        action = str(payload.get("action") or "").strip()
        if path == "/api/action":
            return (action in {"stop_all", "stop_worker", "stop_telegram"}
                    or (action == "set_pause" and payload.get("paused") is True))
        if path == "/api/profile-action":
            return action in {"stop", "cancel_queue"}
        return path in {"/api/updates/status", "/api/worker-queue/cancel", "/api/launch-result"}

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        started = time.perf_counter()
        cls = type(self)
        registered = False
        updating = parsed.path in UPDATE_WRITE
        try:
            try:
                payload = read_json_body(self)
                self._desktop_operation = desktop_operation(parsed.path, payload)
                # The Windows scheduler can start a worker during the download.
                # Keep stop and pause available, without admitting starts or edits.
                permitted = self._allowed_before_restart(parsed.path, payload)
                emergency = permitted and parsed.path in {"/api/action", "/api/profile-action", "/api/worker-queue/cancel"}
                with cls._update_gate:
                    if cls._restart_required and not permitted:
                        conflict = "Для продолжения перезапустите приложение."
                    elif (cls._updating and not emergency) or (updating and cls._active_posts):
                        conflict = "Дождитесь завершения текущей операции."
                    else:
                        conflict = None
                        cls._active_posts += 1
                        if updating:
                            cls._updating = True
                        registered = True
                if conflict:
                    self._send_json({"ok": False, "error": conflict}, status=HTTPStatus.CONFLICT)
                    return
                if updating or parsed.path in UPDATE_READ:
                    self._handle_update(parsed.path, payload)
                    return
                self._clear_diagnostics_cache()
                if parsed.path in {'/api/recover-controls', '/api/recover-profiles'}:
                    token = str(payload.get('copy') or '') if parsed.path == '/api/recover-profiles' else None
                    try:
                        self.adapter.recover_damaged_settings(str(payload.get('revision') or ''), profile_copy=token)
                    except OSError:
                        raise ValueError('Не удалось сохранить файлы. Проверьте доступ к папке приложения и место на диске.') from None
                    finally:
                        self._clear_diagnostics_cache()
                    self._send_json({'ok': True, 'data': {'recovered': True}})
                    return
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
                    protection = ProfileProtection(self.adapter.base_dir)
                    if (parsed.path not in {'/api/protection/recovery', '/api/protection/restore'}
                            or not protection.path.exists() or protection.config().get('version') != 1):
                        self._send_json({'ok': False, 'error': 'Нет прежней настройки шифрования.'}, status=404)
                        return
                    if parsed.path == '/api/protection/recovery':
                        self._send_json({'ok': True, 'data': protection.recovery()}, recovery_phrase=True)
                        return
                    if self.adapter.get_worker_status().running or self.adapter.get_telegram_bot_status().running:
                        raise ValueError('Сначала остановите отправку и управление Telegram.')
                    result = protection.restore(payload.get('package') or {}, str(payload.get('phrase') or ''))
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
                        if not self._telegram_test_lock.acquire(blocking=False):
                            self._send_json({'ok': False, 'error': 'Тест уже отправляется. Дождитесь итога в журнале.'},
                                            status=409)
                            return
                        try:
                            result = setup.test_notification(str(payload.get('revision') or ''))
                        finally:
                            self._telegram_test_lock.release()
                    elif parsed.path == '/api/telegram/botfather':
                        webbrowser.open('https://t.me/BotFather')
                        result = {'opened': True}
                    else:
                        raise ValueError('Неизвестная операция Telegram.')
                    self._send_json({'ok': True, 'data': result})
                    return
                if parsed.path in {"/api/action", "/api/profile-action", "/api/launch-result"}:
                    with self._process_action_lock:
                        try:
                            if not self._admit_launch(parsed.path, payload):
                                return
                            if parsed.path == "/api/action":
                                self._handle_action(payload)
                            else:
                                self._handle_profile_action(payload)
                        finally:
                            self._launch_receipt = None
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
                    shared = payload.get('use_shared') is True
                    pool_revision = str(payload.get('shared_revision') or '')
                    if shared and not pool_revision:
                        raise ValueError('Сначала проверьте общий набор и подтвердите переход заново.')
                    result = self.adapter.save_profile_messages(str(payload.get('profile_key') or ''),
                        str(payload.get('text') or ''), use_shared=shared,
                        expected_revision=revision, expected_shared_revision=pool_revision if shared else None)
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
                        result = self.adapter.finish_dedicated_login(profile_key, expected_revision=payload.get("revision") or "")
                    else:
                        result = self.adapter.cancel_dedicated_login(profile_key, expected_revision=payload.get("revision") or "")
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
            self._desktop_operation = None
            if registered:
                with cls._update_gate:
                    cls._active_posts -= 1
                    if updating:
                        cls._updating = False
            append_perf_log("POST", parsed.path, (time.perf_counter() - started) * 1000)

    def _handle_update(self, path: str, payload: dict[str, Any]) -> None:
        from yara_app import source_updates

        if self.adapter.base_dir != PROJECT_ROOT:
            raise ValueError("Обновление доступно только из папки приложения.")
        token = payload.get("token")
        if path in UPDATE_WRITE:
            if set(payload) != {"token"} or not isinstance(token, str) or not token.strip() or len(token) > 1024:
                raise ValueError("Подтвердите выбранную версию заново.")
        elif path not in UPDATE_READ or payload:
            raise ValueError("Некорректный запрос обновления.")
        try:
            if path == "/api/updates/status":
                try:
                    result = source_updates.update_status(PROJECT_ROOT)
                except (source_updates.UpdateError, OSError):
                    if not self._restart_required:
                        raise
                    result = {}
                if self._restart_required:
                    result = {**result, "restart_required": True, "install_token": "", "rollback_token": "",
                              "message": "Для продолжения перезапустите приложение."}
            elif path == "/api/updates/check":
                result = source_updates.check_update(PROJECT_ROOT)
            else:
                # The download can outlive the window. Only the two local
                # checks and replacement must serialize with stop and shutdown.
                if path == "/api/updates/install":
                    with self._idle_for_update():
                        pass  # Reject busy installations before beginning a download.
                try:
                    if path == "/api/updates/install":
                        result = source_updates.install_update(PROJECT_ROOT, token, before_write=self._idle_for_update)
                    else:
                        with self._idle_for_update():
                            result = source_updates.rollback_update(PROJECT_ROOT, token)
                except Exception:
                    # The last status read can fail after commit, or a partial
                    # replacement can require startup recovery. Keep the gate
                    # closed before any other request leaves do_POST admission.
                    if source_updates.restart_required(PROJECT_ROOT):
                        type(self)._restart_required = True
                        self._clear_diagnostics_cache()
                    raise
                type(self)._restart_required = bool(result.get("restart_required"))
                self._clear_diagnostics_cache()
        except source_updates.UpdateError:
            raise
        except OSError:
            raise ValueError("Файлы обновления заняты или недоступны. Повторите попытку позже.") from None
        self._send_json({"ok": True, "data": result})

    @contextmanager
    def _idle_for_update(self):
        from yara_app import source_updates

        queue = self.adapter.worker_queue()
        # The dispatcher acquires its lease before worker_launch. A busy lease
        # means we cannot replace files, even between two processes.
        with self._process_action_lock, ExitStack() as locks:
            if self._closing:
                raise ValueError("Приложение закрывается.")
            try:
                for path in (queue.dispatch_lock, queue.launch_lock, self.adapter.control_dir / "telegram_launch"):
                    locks.enter_context(file_lock(path, timeout=0))
            except TimeoutError:
                raise source_updates.UpdateError("Дождитесь завершения запуска и освобождения очереди.") from None
            scripts = (self.adapter.main_script_path, self.adapter.telegram_script_path,
                       PROJECT_ROOT / "scripts" / "start_worker_once.py",
                       PROJECT_ROOT / "scripts" / "worker_queue_runner.py")
            if (self.adapter.get_worker_status().running or self.adapter.get_telegram_bot_status().running
                    or any(self.adapter._iter_python_script_pids(path) for path in scripts)):
                raise source_updates.UpdateError("Сначала дождитесь окончания запуска и остановите бота Telegram.")
            try:
                jobs = queue.read()
            except (OSError, ValueError):
                raise source_updates.UpdateError("Не удалось проверить очередь. Откройте диагностику.") from None
            if jobs["current"] is not None or jobs["waiting"] or jobs["awaiting_login"]:
                raise source_updates.UpdateError("Сначала завершите или отмените задания в очереди.")
            if self._login_service is not None:
                engine = self._login_service.engine
                with engine.lock:
                    # current(0) hides a cancelled login before cleanup finishes.
                    if engine.sessions:
                        raise source_updates.UpdateError("Сначала завершите вход в TikTok.")
            if any((PROJECT_ROOT / "profiles").glob(f"*/browser/{LOGIN_PENDING}")):
                raise source_updates.UpdateError("Сначала завершите вход в TikTok.")
            yield

    def _admit_launch(self, path: str, payload: dict[str, Any]) -> bool:
        """Serialize receipt lookup with dispatch. Never replay a launch to learn its outcome."""
        lookup = path == '/api/launch-result'
        action = str(payload.get('action') or '').strip()
        tracked = (path == '/api/profile-action' and action == 'start'
                   or path == '/api/action' and action in {'restart_worker', 'restart_all'})
        token = self.headers.get('X-Launch-Id')
        if not lookup and (not tracked or token is None):
            return True
        if not token or len(token) != 32 or any(char not in '0123456789abcdef' for char in token):
            raise ValueError('Некорректный номер запроса запуска.')
        # Only the last 128 requests in this local server session. No account data or files.
        receipts = vars(self.server).setdefault('_launch_receipts', {})
        if token in receipts and not lookup:
            self._desktop_operation = None
            self._send_json({'ok': False, 'error': 'Повторный запуск отклонён. Проверьте журнал.'}, 409)
            return False
        # A lookup can overtake a delayed POST. Reserve the ID even in that case.
        receipt = receipts.setdefault(token, {'status': 'unknown'})
        if len(receipts) > 128:
            del receipts[next(iter(receipts))]
        if lookup:
            self._send_json({'ok': True, 'data': receipt})
            return False
        self._launch_receipt = receipt
        return True

    def _handle_action(self, payload: dict[str, Any]) -> None:
        action = str(payload.get("action") or "").strip()
        if action == "start_all":
            result = self.adapter.start_all()
        elif action == "stop_all":
            result = self.adapter.stop_all()
        elif action == "restart_all":
            result = self.adapter.restart_all(expected=payload)
        elif action == "start_worker":
            result = self.adapter.start_worker()
        elif action == "stop_worker":
            worker = payload.get('worker')
            if not isinstance(worker, dict):
                raise StaleWorkerError('Обновите данные текущего запуска перед остановкой.')
            result = self.adapter.stop_displayed_worker(None, worker.get('pid'), worker.get('started_at'))
        elif action == "restart_worker":
            result = self.adapter.restart_worker(expected=payload)
        elif action == "start_telegram":
            result = self.adapter.start_telegram_bot()
        elif action == "stop_telegram":
            result = self.adapter.stop_telegram_bot()
        elif action == "clear_telegram_lock":
            result = self.adapter.clear_telegram_lock()
        elif action == "reset_runtime_flags":
            result = self.adapter.reset_runtime_flags(expected_token=str(payload.get('resume_token') or ''))
        elif action == "set_pause":
            paused = payload.get('paused')
            if type(paused) is not bool:
                raise ValueError('Выберите действие с паузой заново.')
            result = self.adapter.set_paused(paused, expected_token=str(payload.get('resume_token') or ''))
        elif action == "toggle_pause":
            raise ValueError('Окно устарело. Откройте приложение заново.')
        elif action == "set_dry_run":
            requested = payload.get("enabled")
            if type(requested) is not bool:
                raise ValueError("Выберите режим запуска заново.")
            state = self.adapter.set_dry_run(requested)
            result = {"dry_run": state["dry_run"]}
        elif action == "toggle_dry_run":
            raise ValueError("Окно устарело. Откройте приложение заново и выберите режим запуска.")
        else:
            raise ValueError(f"Unknown action: {action}")
        if action in {"set_pause", "reset_runtime_flags"}:
            result = {"paused": bool(result["paused"]), "stop_requested": bool(result.get("stop_requested"))}
        self._send_json({"ok": True, "data": result})

    def _handle_get_logs(self, raw_query: str) -> None:
        params = parse_qs(raw_query, keep_blank_values=True)
        lines = int_query(params, "lines", 160, 40, 900)
        self._send_json({"ok": True, "data": read_journal(self.adapter, params, lines)})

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
        enabled = payload.get("enabled")
        repeat = payload.get("every_12_hours") if enabled is not False else False
        if type(enabled) is not bool or type(repeat) is not bool:
            raise ValueError("Проверьте параметры автозапуска и повтора.")
        if not self.__class__._schedule_lock.acquire(blocking=False):
            cached = self.adapter.get_worker_schedule_status_cached(max_age_seconds=300.0)
            self._send_json({"ok": True, "data": {**cached, "busy": True}})
            return
        try:
            current = self.adapter.get_worker_schedule_status_cached(max_age_seconds=0)
            if current.get("other_installation"):
                raise ValueError(OTHER_INSTALLATION + " Отключите его в прежней папке перед переносом.")
            if schedule_enabled(current) is None:
                raise ValueError("Не удалось проверить расписание Windows. Обновите данные перед сохранением.")
            if not enabled:
                result = self.adapter.unregister_worker_schedule()
            else:
                result = self.adapter.register_worker_schedule(
                    at_startup=False,
                    at_logon=True,
                    every_12_hours=repeat,
                    first_run_at=self._schedule_first_run_anchor() if repeat else None,
                )
            confirmed = schedule_enabled(result) is enabled and not result.get("other_installation")
            if enabled:
                confirmed = confirmed and result.get("at_logon") is True and result.get("every_12_hours") is repeat
            self._send_json({"ok": True, "data": {**result, "save_confirmed": confirmed}})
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
        elif action in {"reset_cooldown", "set_streak", "confirm_visible"}:
            with self.adapter.displayed_target(profile_key or '', target_name, str(payload.get('profile_url') or '')):
                if action == "confirm_visible":
                    until = self.adapter.confirm_visible_message(
                        target_name, profile_key, str(payload.get('reviewed_guard') or '')
                    )
                    result = {"until": until}
                elif action == "reset_cooldown":
                    removed, path = self.adapter.reset_target_cooldown(
                        target_name, profile_key, reviewed_guard=str(payload.get('reviewed_guard') or '')
                    )
                    result = {"removed": removed, "path": path}
                else:
                    value = payload.get("value")
                    if 'expected_streak' not in payload:
                        raise ValueError('Обновите список адресатов перед сохранением серии.')
                    written, path = self.adapter.set_target_streak(
                        target_name, value, profile_key, expected_count=payload['expected_streak']
                    )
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
        if kind == "control":
            return self.adapter.control_dir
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
        include_global = payload.get("include_global", False)
        if type(include_global) is not bool:
            raise ValueError("Уточните, нужно ли восстанавливать общие настройки.")
        result = self.adapter.restore_auth_backup(
            profile_key=self._browser_profile_key(payload.get("bot_profile_key")),
            backup_name=str(payload.get("name") or ""),
            include_global=include_global,
            expected_revision=payload.get('revision'),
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


def main() -> int:
    parser = argparse.ArgumentParser(description="Modern local web shell for TikTok Heart desktop.")
    parser.add_argument("--port", type=int, default=5874)
    parser.add_argument("--open-browser", action="store_true")
    parser.add_argument("--webview-missing", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--desktop", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()

    guard = SingleInstanceGuard.acquire(SERVER_LOCK_FILE, app_name="app_shell_server")
    if guard is None:
        existing_url = read_live_server_url()
        if existing_url:
            print(f"TikTok Heart Desktop: {existing_url}", flush=True)
            if args.open_browser:
                webbrowser.open(existing_url)
        return 0
    log_path = AppShellHandler.adapter.launcher_log_path
    try:
        port = find_free_port(args.port)
        server = ThreadingHTTPServer(("127.0.0.1", port), AppShellHandler)
        url = f"http://127.0.0.1:{port}/"
        write_server_state(port, url)
        from yara_app.profile_vault import seal_idle_profiles
        seal_idle_profiles(AppShellHandler.adapter)
        mode = "окно Windows" if args.desktop else "локальный интерфейс"
        if args.webview_missing and args.open_browser:
            append_event(log_path, "Открываем приложение в браузере. Для отдельного окна проверьте WebView2.", "WARNING")
        else:
            append_event(log_path, "Приложение запущено — " + mode + ".")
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
            # HTTP request threads are daemons. Finish any accepted source replacement
            # or start/stop before exiting, and prevent late replacement requests.
            with AppShellHandler._process_action_lock:
                AppShellHandler._closing = True
            if AppShellHandler._login_service is not None:
                AppShellHandler._login_service.close()
        append_event(log_path, "Интерфейс закрыт. Фоновые задачи работают независимо.")
    except Exception as exc:
        append_event(log_path, f"Ошибка интерфейса ({type(exc).__name__}). Проверьте установку.", "ERROR")
        raise
    finally:
        guard.release()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
