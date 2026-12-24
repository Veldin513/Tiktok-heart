from __future__ import annotations

import io
import json
import os
import socket
import threading
from pathlib import Path

import pytest

import app_shell.server as server
from yara_app.project_adapter import ProjectAdapter


def test_imported_server_uses_isolated_runtime():
    assert server.AppShellHandler.adapter.base_dir == Path(os.environ["YARA_BASE_DIR"]).resolve()
    assert server.AppShellHandler.adapter.base_dir != server.PROJECT_ROOT


class FakeRequest:
    def __init__(self, payload: bytes, content_length: str | None = None) -> None:
        self.headers = {"Content-Length": content_length or str(len(payload))}
        self.rfile = io.BytesIO(payload)


@pytest.mark.parametrize('legacy', [True, False])
def test_explicit_profile_actions_are_idempotent_after_reordering(tmp_path, legacy):
    adapter = ProjectAdapter(tmp_path)
    adapter.profiles_path.parent.mkdir(parents=True, exist_ok=True)
    handler = object.__new__(server.AppShellHandler)
    handler.adapter = adapter
    replies = []
    handler._send_json = lambda payload: replies.append(payload['data'])
    records = [{'key': key, 'enabled': True, 'targets': []} for key in ('beta', 'alpha')]
    adapter.profiles_path.write_text(json.dumps(records if legacy else {r['key']: r for r in records}))
    for action, expected in [('disable', False), ('enable', True)]:
        for _ in range(2):
            handler._dispatch_command("/api/profile-action", {'action': action, 'profile_key': 'beta', 'index': 1})
            assert replies[-1].key == 'beta' and replies[-1].enabled is expected
            assert {p.key: p.enabled for p in adapter.get_profiles()} == {'alpha': True, 'beta': expected}
    with pytest.raises(ValueError):
        handler._dispatch_command("/api/profile-action", {'action': 'disable', 'index': 0})


@pytest.mark.parametrize('action', ['set_streak', 'reset_cooldown'])
def test_recipient_actions_require_the_displayed_profile_and_recipient(tmp_path, action):
    adapter = ProjectAdapter(tmp_path)
    adapter.profiles_path.parent.mkdir(parents=True, exist_ok=True)
    adapter.profiles_path.write_text(json.dumps({'beta': [{'name': 'friend', 'url': '@new'}]}))
    handler = object.__new__(server.AppShellHandler)
    handler.adapter = adapter
    replies = []
    handler._send_json = lambda payload: replies.append(payload['data'])
    payload = {'profile_key': 'beta', 'target_name': 'friend', 'profile_url': '@new', 'action': action, 'value': 6, 'expected_streak': 0}
    for changed in [{'profile_key': ''}, {'profile_key': 'deleted'}, {'profile_url': '@old'}, {'target_name': 'old'}]:
        with pytest.raises(ValueError):
            handler._dispatch_command("/api/target-action", {**payload, **changed})
    if action == 'set_streak':
        for value in [None, -1, 0.5, True]:
            with pytest.raises(ValueError):
                handler._dispatch_command("/api/target-action", {**payload, 'value': value})
    assert not replies
    handler._dispatch_command("/api/target-action", payload)
    assert len(replies) == 1
    if action == 'set_streak':
        assert adapter.get_target_state('friend', 'beta')['streak_count'] == 6
        for stale in (0, None, '6', 6.0, False):
            with pytest.raises(ValueError, match='изменилась'):
                handler._dispatch_command("/api/target-action", {**payload, 'value': 10, 'expected_streak': stale})
        with pytest.raises(ValueError, match='Обновите'):
            handler._dispatch_command("/api/target-action", {k: v for k, v in payload.items() if k != 'expected_streak'})
        assert adapter.get_target_state('friend', 'beta')['streak_count'] == 6
        handler._dispatch_command("/api/target-action", {**payload, 'value': 10, 'expected_streak': 6})
        assert adapter.get_target_state('friend', 'beta')['streak_count'] == 10


@pytest.mark.parametrize('normalize', [True, False])
def test_shared_text_rejects_stale_editor_before_backup(tmp_path, normalize):
    adapter = ProjectAdapter(tmp_path)
    adapter.save_message_pool_text_raw('one\n# original')
    handler = object.__new__(server.AppShellHandler)
    handler.adapter = adapter
    results = []
    handler._send_json = lambda payload: results.append(payload['data'])
    stale = adapter.get_message_pool_snapshot()
    assert stale['stats']['count'] == 1
    other_window = ProjectAdapter(tmp_path)
    other_window.save_message_pool_text_raw('one\n# updated')
    payload = {'text': 'two\ntwo', 'normalize': normalize, 'backup': True}
    with pytest.raises(ValueError):
        handler._dispatch_command("/api/message-pool", payload)
    with pytest.raises(ValueError, match='измен'):
        handler._dispatch_command("/api/message-pool", {**payload, 'revision': stale['revision']})
    assert adapter.get_message_pool_text() == 'one\n# updated\n'
    assert not list((tmp_path / 'backups/message_pool').glob('*.txt'))
    revision = adapter.get_message_pool_snapshot()['revision']
    handler._dispatch_command("/api/message-pool", {**payload, 'revision': revision})
    assert results[-1]['revision'] == adapter.get_message_pool_snapshot()['revision'] != revision
    assert adapter.get_message_pool_text() == ('two\n' if normalize else 'two\ntwo\n')
    backup, = (tmp_path / 'backups/message_pool').glob('*.txt')
    assert backup.read_text(encoding='utf-8') == 'one\n# updated\n'


def test_read_json_body_accepts_only_complete_json_objects() -> None:
    assert server.read_json_body(FakeRequest(b'{"action":"start"}')) == {"action": "start"}

    for payload in (b"[]", b"null", b'"text"', b"{"):
        try:
            server.read_json_body(FakeRequest(payload))
        except ValueError:
            continue
        raise AssertionError(f"Expected ValueError for {payload!r}")


def test_read_json_body_rejects_invalid_lengths_without_reading_payload() -> None:
    oversized = FakeRequest(b"", str(server.MAX_JSON_BODY_BYTES + 1))
    for request in (FakeRequest(b"", "-1"), FakeRequest(b"", "not-a-number"), oversized):
        try:
            server.read_json_body(request)
        except ValueError:
            continue
        raise AssertionError(f"Expected ValueError for {request.headers['Content-Length']!r}")

    try:
        server.read_json_body(FakeRequest(b"{}", "3"))
    except ValueError as exc:
        assert "Incomplete" in str(exc)
    else:
        raise AssertionError("Expected ValueError for a truncated body")


def test_json_responses_include_security_headers() -> None:
    handler = object.__new__(server.AppShellHandler)
    sent_headers: dict[str, str] = {}
    handler.send_response = lambda status: None
    handler.send_header = lambda name, value: sent_headers.__setitem__(name, value)
    handler.end_headers = lambda: None
    handler.wfile = io.BytesIO()

    handler._send_json({"ok": True})

    assert handler.wfile.getvalue() == b'{"ok":true}'
    assert int(sent_headers["Content-Length"]) == len(handler.wfile.getvalue())
    assert {name: sent_headers[name] for name in server.SECURITY_HEADERS} == server.SECURITY_HEADERS


def test_post_returns_bad_request_for_invalid_json_body(monkeypatch) -> None:
    handler = object.__new__(server.AppShellHandler)
    handler.path = "/api/action"
    handler.headers = {"Content-Length": "invalid"}
    handler.rfile = io.BytesIO()
    sent: list[tuple[Exception, int]] = []
    handler._send_error_json = lambda exc, status=500: sent.append((exc, int(status)))
    monkeypatch.setattr(server, "append_perf_log", lambda *args: None)

    handler.do_POST()

    assert len(sent) == 1
    assert isinstance(sent[0][0], ValueError)
    assert sent[0][1] == 400


def test_write_server_state_records_runtime_url(tmp_path: Path, monkeypatch) -> None:
    state_file = tmp_path / "control" / "app_shell_server.json"
    monkeypatch.setattr(server, "SERVER_STATE_FILE", state_file)

    server.write_server_state(5999, "http://127.0.0.1:5999/")

    data = json.loads(state_file.read_text(encoding="utf-8"))
    assert data["port"] == 5999
    assert data["url"] == "http://127.0.0.1:5999/"
    assert isinstance(data["pid"], int)


@pytest.mark.parametrize("fail", [False, True])
def test_desktop_commands_log_only_operation_and_status(tmp_path, monkeypatch, fail):
    adapter = ProjectAdapter(tmp_path)
    handler = object.__new__(server.AppShellHandler)
    handler.adapter = adapter
    handler.path = '/api/action'
    body = json.dumps({'action': 'set_pause', 'paused': True, 'private': 'private-marker'}).encode()
    handler.headers = {'Content-Length': str(len(body))}
    handler.rfile = io.BytesIO(body)
    handler.wfile = io.BytesIO()
    handler.send_response = lambda status: None
    handler.send_header = lambda *args: None
    handler.end_headers = lambda: None
    monkeypatch.setattr(server, 'append_perf_log', lambda *args: None)
    monkeypatch.setattr(adapter, 'get_control_state', lambda: {'paused': False})
    def set_paused(value, **_kwargs):
        if fail:
            raise ValueError('private-marker')
        return {'paused': value}
    monkeypatch.setattr(adapter, 'set_paused', set_paused)
    handler.do_POST()
    event = adapter.launcher_log_path.read_text(encoding='utf-8')
    assert len(event.splitlines()) == 1
    assert 'Изменение паузы' in event and 'private-marker' not in event
    assert ('[ERROR]' if fail else '[INFO]') in event


def test_read_live_server_url_requires_open_local_port(tmp_path: Path, monkeypatch) -> None:
    state_file = tmp_path / "control" / "app_shell_server.json"
    monkeypatch.setattr(server, "SERVER_STATE_FILE", state_file)
    server.write_server_state(5999, "http://127.0.0.1:5999/")
    assert server.read_live_server_url() is None

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        port = int(sock.getsockname()[1])
        server.write_server_state(port, f"http://127.0.0.1:{port}/")
        assert server.read_live_server_url() == f"http://127.0.0.1:{port}/"


def test_append_perf_log_writes_only_slow_requests(tmp_path: Path, monkeypatch, capsys) -> None:
    perf_log = tmp_path / "logs" / "app_shell_perf.log"
    monkeypatch.setattr(server, "PERF_LOG_FILE", perf_log)
    monkeypatch.setattr(server, "SLOW_REQUEST_MS", 100)
    monkeypatch.delenv("APP_SHELL_PERF_STDOUT", raising=False)

    server.append_perf_log("GET", "/api/diagnostics", 99.9)
    assert not perf_log.exists()

    server.append_perf_log("GET", "/api/diagnostics", 101.0)
    assert "/api/diagnostics 101.0ms" in perf_log.read_text(encoding="utf-8")
    assert capsys.readouterr().out == ""

    monkeypatch.setenv("APP_SHELL_PERF_STDOUT", "1")
    server.append_perf_log("GET", "/api/live", 120.0)
    assert "[perf] GET /api/live 120.0ms" in capsys.readouterr().out


def test_project_adapter_exposes_app_shell_perf_log(tmp_path: Path) -> None:
    paths = ProjectAdapter(tmp_path).log_files()

    assert paths["app_shell_perf"] == tmp_path / "logs" / "app_shell_perf.log"


def test_project_adapter_summarizes_app_shell_performance(tmp_path: Path) -> None:
    perf_log = tmp_path / "logs" / "app_shell_perf.log"
    perf_log.parent.mkdir(parents=True)
    perf_log.write_text(
        "\n".join(
            [
                "2026-05-06 13:00:00 GET /api/diagnostics 320.5ms",
                "2026-05-06 13:00:01 GET /api/live 1234.0ms",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    summary = ProjectAdapter(tmp_path).app_shell_performance_summary()

    assert summary["slow_count"] == 2
    assert summary["warning_count"] == 1
    assert summary["status"] == "warning"
    assert summary["latest"]["path"] == "/api/live"
    assert summary["worst"]["elapsed_ms"] == 1234.0


def test_project_adapter_summarizes_worker_phase_performance(tmp_path: Path) -> None:
    history = tmp_path / "profiles" / "main" / "artifacts" / "run_history.jsonl"
    history.parent.mkdir(parents=True)
    rows = [
        {"event": "phase_timing", "phase": "internet_check", "elapsed_ms": 120.0, "time": "2026-05-06 13:00:00"},
        {"event": "phase_timing", "phase": "target_send_message", "elapsed_ms": 6200.0, "time": "2026-05-06 13:00:01"},
    ]
    history.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")

    summary = ProjectAdapter(tmp_path).worker_phase_summary("main")

    assert summary["phase_count"] == 2
    assert summary["warning_count"] == 1
    assert summary["status"] == "warning"
    assert summary["worst"]["phase"] == "target_send_message"


def test_project_adapter_live_status_is_lightweight(tmp_path: Path, monkeypatch) -> None:
    control = tmp_path / "control"
    control.mkdir()
    (control / "profiles.json").write_text(
        json.dumps(
            {
                "main": {
                    "name": "main",
                    "targets": [{"name": "target_one", "url": "https://example.test"}],
                }
            }
        ),
        encoding="utf-8",
    )
    (control / "control_state.json").write_text(
        json.dumps({"active_profile": "main", "cooldown_hours": 12}),
        encoding="utf-8",
    )

    adapter = ProjectAdapter(tmp_path)
    handler = object.__new__(server.AppShellHandler)
    handler.adapter = adapter
    reads = []
    monkeypatch.setattr(adapter, 'get_worker_schedule_status_cached',
                        lambda **kw: reads.append(kw) or {'installed': True})
    monkeypatch.setattr(server.AppShellHandler, '_live_cache', None)
    monkeypatch.setattr(server.AppShellHandler, '_live_cache_at', 0)
    initial = handler._get_live_status(startup=True)
    assert not reads and initial['worker_schedule'] == {'state': 'pending'}
    assert initial['profiles']['items'][0]['key'] == 'main'
    assert 'targets' not in initial['profiles']['items'][0]
    live = handler._get_live_status()
    assert len(reads) == 1 and live['worker_schedule']['installed']
    assert 'items' not in live['profiles']
    assert handler._get_live_status(startup=True)['profiles']['items']
    assert handler._get_live_status() is live

    assert live["mode"] == "live"
    assert live["profiles"]["total"] == 1
    assert live["queue"]["target_count"] == 1
    assert "size_bytes" not in live["browser_profile"]
    assert "performance" not in live
    assert "run_history" not in live
    assert "worker_lifecycle" not in live


@pytest.mark.parametrize("enabled", [False, True])
def test_schedule_handler_never_replaces_other_copy(tmp_path, monkeypatch, enabled):
    adapter = ProjectAdapter(tmp_path)
    monkeypatch.setattr(adapter, 'get_worker_schedule_status_cached',
                        lambda max_age_seconds: {'other_installation': True} if max_age_seconds == 0 else {})
    monkeypatch.setattr(adapter, 'register_worker_schedule', lambda **kw: pytest.fail('registration'))
    monkeypatch.setattr(adapter, 'unregister_worker_schedule', lambda: pytest.fail('removal'))
    handler = object.__new__(server.AppShellHandler)
    handler.adapter = adapter
    with pytest.raises(ValueError, match='другой папке'):
        handler._handle_schedule({'enabled': enabled, 'every_12_hours': True})


@pytest.mark.parametrize("payload", [
    {}, {"enabled": "false"}, {"enabled": 0}, {"enabled": True},
    {"enabled": True, "every_12_hours": "false"},
])
def test_invalid_schedule_never_contacts_windows(payload):
    handler = object.__new__(server.AppShellHandler)
    with pytest.raises(ValueError, match="параметры автозапуска"):
        handler._handle_schedule(payload)


@pytest.mark.parametrize("enabled", [True, False])
def test_schedule_not_overwritten_if_windows_unavailable(enabled):
    from types import SimpleNamespace

    handler = object.__new__(server.AppShellHandler)
    handler.adapter = SimpleNamespace(get_worker_schedule_status_cached=lambda **kwargs: {"state": "unknown"})
    with pytest.raises(ValueError, match="проверить расписание"):
        handler._handle_schedule({"enabled": enabled, "every_12_hours": False})


@pytest.mark.parametrize(("enabled", "status", "confirmed"), [
    (True, {"state": "unknown"}, False),
    (True, {"installed": True, "at_logon": False, "every_12_hours": False}, False),
    (True, {"installed": True, "at_logon": True, "every_12_hours": True}, False),
    (True, {"installed": True, "at_logon": True, "every_12_hours": False}, True),
    (False, {"installed": True, "enabled": True}, False),
    (False, {"installed": False}, True),
])
def test_schedule_confirmation_matches_real_triggers(enabled, status, confirmed):
    from types import SimpleNamespace

    handler = object.__new__(server.AppShellHandler)
    handler.adapter = SimpleNamespace(
        get_worker_schedule_status_cached=lambda **kwargs: {"installed": False},
        register_worker_schedule=lambda **kwargs: status,
        unregister_worker_schedule=lambda: status,
    )
    sent = []
    handler._send_json = sent.append
    handler._handle_schedule({"enabled": enabled, "every_12_hours": False})
    assert sent[0]["data"]["save_confirmed"] is confirmed


def test_schedule_handler_keeps_startup_exception(monkeypatch) -> None:
    class FakeAdapter:
        def __init__(self) -> None:
            self.register_payload = None

        def get_worker_schedule_status_cached(self, **kwargs):
            return {"installed": False}

        def register_worker_schedule(self, **kwargs):
            self.register_payload = kwargs
            return {"installed": True, **kwargs}

        def unregister_worker_schedule(self):
            return {"installed": False}

        def get_control_state(self):
            return {"active_profile": "alpha"}

        def queue_snapshot(self, profile_key=None):
            return {
                "profile_key": profile_key,
                "target_count": 1,
                "ready_count": 0,
                "next_send_at_text": "2026-07-15 17:29:31",
            }

    adapter = FakeAdapter()
    handler = object.__new__(server.AppShellHandler)
    handler.adapter = adapter
    sent = []
    handler._send_json = lambda payload, status=200: sent.append((payload, status))
    monkeypatch.setattr(server.AppShellHandler, "_schedule_lock", threading.Lock())

    handler._handle_schedule(
        {
            "enabled": True,
            "at_startup": True,
            "at_logon": False,
            "every_12_hours": True,
        }
    )

    assert adapter.register_payload == {
        "at_startup": False,
        "at_logon": True,
        "every_12_hours": True,
        "first_run_at": "2026-07-15 17:29:31",
    }
    assert sent[0][0]["data"]["at_startup"] is False
    assert sent[0][0]["data"]["at_logon"] is True
    assert sent[0][0]["data"]["save_confirmed"] is True


def test_desktop_mode_change_is_explicit_and_safe_to_retry(tmp_path, monkeypatch):
    from types import SimpleNamespace

    adapter = ProjectAdapter(tmp_path)
    adapter.ensure_runtime_files()
    monkeypatch.setattr(adapter, 'get_worker_status', lambda: SimpleNamespace(running=False))
    handler = object.__new__(server.AppShellHandler)
    handler.adapter = adapter
    replies = []
    handler._send_json = replies.append
    for _ in range(2):
        handler._dispatch_command("/api/action", {'action': 'set_dry_run', 'enabled': True})
        assert replies[-1] == {'ok': True, 'data': {'dry_run': True}}
        assert adapter.get_control_state()['dry_run'] is True
    for value in (None, 0, 'false', [], {}):
        with pytest.raises(ValueError):
            handler._dispatch_command("/api/action", {'action': 'set_dry_run', 'enabled': value})
    with pytest.raises(ValueError, match='устарело'):
        handler._dispatch_command("/api/action", {'action': 'toggle_dry_run'})
    assert adapter.get_control_state()['dry_run'] is True
    handler._dispatch_command("/api/action", {'action': 'set_dry_run', 'enabled': False})
    assert adapter.get_control_state()['dry_run'] is False


def test_missing_webview_fallback_opens_only_local_interface_and_records_reason(tmp_path, monkeypatch):
    adapter = ProjectAdapter(tmp_path)
    adapter.ensure_runtime_files()
    opened = []
    before = adapter.get_control_state()
    monkeypatch.setattr(server, 'SERVER_LOCK_FILE', adapter.control_dir / 'app_shell_server.lock')
    monkeypatch.setattr(server, 'SERVER_STATE_FILE', adapter.control_dir / 'app_shell_server.json')
    monkeypatch.setattr(server.AppShellHandler, 'adapter', adapter)
    monkeypatch.setattr(server.AppShellHandler, '_closing', False)
    monkeypatch.setattr(server.AppShellHandler, '_login_service', None)
    monkeypatch.setattr(server.sys, 'argv', ['server.py', '--open-browser', '--webview-missing'])
    monkeypatch.setattr(server.webbrowser, 'open', opened.append)
    monkeypatch.setattr(server.threading.Timer, 'start', lambda self: self.function())
    monkeypatch.setattr(server.ThreadingHTTPServer, 'serve_forever', lambda self: None)
    monkeypatch.setattr(adapter, 'start_worker', lambda: pytest.fail('unexpected worker'))
    monkeypatch.setattr(adapter, 'start_telegram_bot', lambda: pytest.fail('unexpected bot'))
    assert server.main() == 0
    assert len(opened) == 1 and opened[0].startswith('http://127.0.0.1:')
    assert adapter.get_control_state() == before
    log = adapter.launcher_log_path.read_text('utf8')
    assert log.count('WebView2') == 1
    assert 'Приложение запущено' not in log
