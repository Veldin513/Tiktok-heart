"""Desktop source update API, using only in-memory requests and a fake updater."""
from __future__ import annotations

import io
import json
import threading
from types import SimpleNamespace

import pytest

import yara_app
from app_shell import server
from yara_app.fileio import file_lock
from yara_app.project_adapter import ProjectAdapter


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    class Handler(server.AppShellHandler):
        adapter = ProjectAdapter(tmp_path)
        _login_service = None
        _closing = False

    calls = []

    def invoke(action, root, *args):
        calls.append((action, root, *args))
        return {"current_version": "1.0.0", "restart_required": action in ("install", "rollback"),
                "install_token": "confirmed"}

    def install(root, token, *, before_write):
        with before_write():
            return invoke("install", root, token)

    service = SimpleNamespace(
        UpdateError=type("UpdateError", (ValueError,), {}),
        update_status=lambda root: invoke("status", root),
        check_update=lambda root: invoke("check", root),
        install_update=install,
        rollback_update=lambda root, token: invoke("rollback", root, token),
    )
    monkeypatch.setattr(yara_app, "source_updates", service, raising=False)
    monkeypatch.setattr(server, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(server, "append_perf_log", lambda *args: None)
    adapter = Handler.adapter
    monkeypatch.setattr(adapter, "get_worker_status", lambda: SimpleNamespace(running=False))
    monkeypatch.setattr(adapter, "get_telegram_bot_status", lambda: SimpleNamespace(running=False))
    monkeypatch.setattr(adapter, "_iter_python_script_pids", lambda path: [])

    def post(path, payload=None):
        handler = object.__new__(Handler)
        handler.path = path
        data = json.dumps(payload or {}).encode()
        handler.rfile = io.BytesIO(data)
        handler.headers = {"Content-Length": str(len(data))}
        replies = []
        handler._send_json = lambda body, status=200: replies.append((int(status), body))
        handler.do_POST()
        assert len(replies) == 1
        return replies[0]

    return SimpleNamespace(post=post, calls=calls, adapter=adapter, service=service, handler=Handler)


@pytest.mark.parametrize("operation", ["install", "rollback"])
def test_update_explicit_confirmation_and_restart(desktop, tmp_path, operation):
    d = desktop
    assert d.post("/api/updates/status")[0] == 200
    assert d.post("/api/updates/check")[1]["data"]["install_token"] == "confirmed"
    status, body = d.post("/api/updates/" + operation, {"token": "confirmed"})
    assert status == 200 and body["data"]["restart_required"]
    assert d.calls == [("status", tmp_path), ("check", tmp_path), (operation, tmp_path, "confirmed")]
    assert d.post("/api/action", {"action": "start_worker"})[0] == 409
    assert d.post("/api/worker-queue/resume")[0] == 409
    assert d.post("/api/updates/rollback", {"token": "confirmed"})[0] == 409
    data = d.post("/api/updates/status")[1]["data"]
    assert data["restart_required"] and not data["install_token"] and not data["rollback_token"]


@pytest.mark.parametrize("operation, payload", [
    ("install", {}), ("rollback", {"token": " "}), ("install", {"token": 7}),
    ("install", {"token": "abc", "root": "other"}), ("check", {"url": "other"}),
    ("status", {"path": "other"}),
])
def test_invalid_update_rejected_before_service(desktop, operation, payload):
    assert desktop.post("/api/updates/" + operation, payload)[0] == 400
    assert not desktop.calls


@pytest.mark.parametrize("busy", ["worker", "telegram_bot", "waiting", "current", "awaiting_login",
                                   "login", "chrome", "closing", "bad_queue"])
def test_busy_desktop_does_not_replace_files(desktop, tmp_path, monkeypatch, busy):
    d = desktop
    queue = d.adapter.worker_queue()
    if busy in ("worker", "telegram_bot"):
        monkeypatch.setattr(d.adapter, f"get_{busy}_status", lambda: SimpleNamespace(running=True))
    elif busy == "chrome":
        pending = tmp_path / "profiles" / "demo" / "browser" / server.LOGIN_PENDING
        pending.parent.mkdir(parents=True, exist_ok=True)
        pending.touch()
    elif busy == "login":
        d.handler._login_service = SimpleNamespace(engine=SimpleNamespace(current=lambda _: True))
    elif busy == "closing":
        d.handler._closing = True
    elif busy == "bad_queue":
        queue.path.parent.mkdir(parents=True, exist_ok=True)
        queue.path.write_text("invalid")
    else:
        jobs = {"current": None, "waiting": [], "awaiting_login": [], busy: ["busy"]}
        monkeypatch.setattr(d.adapter, "worker_queue", lambda: queue)
        monkeypatch.setattr(queue, "read", lambda: jobs)
    assert d.post("/api/updates/install", {"token": "confirmed"})[0] == 400
    assert not d.calls


def test_exclusive_update_prevents_competing_launches(desktop):
    d = desktop
    queue = d.adapter.worker_queue()
    blocked = []

    def probe():
        for path in [queue.dispatch_lock, queue.launch_lock, d.adapter.control_dir / "telegram_launch"]:
            try:
                with file_lock(path, timeout=0):
                    pass
            except TimeoutError:
                blocked.append(path.name)
        blocked.append(d.post("/api/updates/rollback", {"token": "other"})[0])
        blocked.append(d.post("/api/action", {"action": "start_worker"})[0])

    def install(root, token, *, before_write):
        with before_write():
            thread = threading.Thread(target=probe)
            thread.start()
            thread.join(timeout=3)
            assert not thread.is_alive()
            raise d.service.UpdateError("Версия изменилась.")

    d.service.install_update = install
    code, body = d.post("/api/updates/install", {"token": "confirmed"})
    assert code == 400 and body["error"] == "Версия изменилась."
    assert blocked == ["worker_queue_dispatch", "worker_launch", "telegram_launch", 409, 409]
    assert d.post("/api/updates/status")[0] == 200


def test_scheduled_start_during_download_blocks_commit(desktop, monkeypatch):
    d = desktop
    launched = []

    def scheduled_run():
        with file_lock(d.adapter.worker_queue().launch_lock, timeout=0):
            launched.append(42)

    def install(root, token, *, before_write):
        thread = threading.Thread(target=scheduled_run)
        thread.start()
        thread.join(timeout=3)
        with before_write():
            pytest.fail("A scheduler started after the first check")

    d.service.install_update = install
    monkeypatch.setattr(d.adapter, "_iter_python_script_pids",
                        lambda path: launched if path.name == "start_worker_once.py" else [])
    assert d.post("/api/updates/install", {"token": "confirmed"})[0] == 400
    assert launched == [42]


def test_active_post_prevents_install(desktop):
    d = desktop

    def check(root):
        assert d.post("/api/updates/install", {"token": "confirmed"})[0] == 409
        return {}

    d.service.check_update = check
    assert d.post("/api/updates/check")[0] == 200
    assert not d.calls


@pytest.mark.parametrize("origin, content_type, status", [
    ("https://example.invalid", "application/json", 403),
    ("http://127.0.0.1:5000", "text/plain", 415),
    ("http://127.0.0.1:5000", "application/json", 200),
])
def test_update_requests_share_origin_and_json_checks(origin, content_type, status):
    handler = object.__new__(server.AppShellHandler)
    handler.server = SimpleNamespace(server_address=("127.0.0.1", 5000))
    handler.raw_requestline = b"POST /api/updates/install HTTP/1.1\r\n"
    handler.rfile = io.BytesIO((
        f"Host: 127.0.0.1:5000\r\nOrigin: {origin}\r\nContent-Type: {content_type}\r\nContent-Length: 2\r\n\r\n{{}}"
    ).encode())
    errors = []
    handler.send_error = lambda code, *args: errors.append(int(code))
    assert handler.parse_request() == (status == 200)
    assert errors == ([] if status == 200 else [status])
