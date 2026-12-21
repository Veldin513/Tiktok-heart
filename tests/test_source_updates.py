"""All release and installation files are generated in the test directory; network calls are mocked."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.client import HTTPConnection, HTTPResponse
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.build_update_manifest import build_manifest
from yara_app import source_updates as su


def put(root: Path, name: str, data: bytes) -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def release(root: Path, version: str) -> None:
    put(root, "BUILD_INFO.json", json.dumps({"version": version}).encode())
    put(root, su.MANIFEST, build_manifest(root))


@pytest.fixture
def project(tmp_path, monkeypatch):
    local = tmp_path / "installed"
    remote = tmp_path / "remote"
    for name in su._ANCHORS:
        put(local, name, b"old\r\n")
    put(local, "requirements.txt", b"dependency")
    put(local, "yara_app/unchanged.py", b"untouched")
    release(local, "2.9.9")
    shutil.copytree(local, remote)
    put(remote, "app_shell/web/index.html", b"new\n")
    put(remote, "yara_app/new.py", b"pass\n")
    release(remote, "2.10.0")

    def get(name, limit):
        path = remote / name
        assert path.resolve().is_relative_to(remote)
        data = path.read_bytes()
        assert len(data) <= limit
        return data

    monkeypatch.setattr(su, "_download", get)
    return local, remote


def install(root):
    check = su.check_update(root)
    assert check["available_version"] == "2.10.0" and check["install_token"]
    status = su.install_update(root, check["install_token"])
    assert status["restart_required"] and status["current_version"] == "2.10.0"
    assert not su.check_update(root)["install_token"]
    with pytest.raises(su.UpdateError, match="перезапустите"):
        su.install_update(root, check["install_token"])
    su._restart.discard(root.resolve())  # Simulate a fresh app process.
    return su.update_status(root)["rollback_token"]


def test_install_and_rollback_preserve_data(project, monkeypatch):
    root, _ = project
    user_files = [".env", "profiles/a/state.json", "logs/test.log", "message_pool.txt", "control/settings.json"]
    for name in user_files:
        put(root, name, b"private-example")
    local = (root / su.MANIFEST).read_bytes()
    assert local == build_manifest(root)
    assert su.update_status(root)["current_version"] == "2.9.9"
    requested = []
    get = su._download
    monkeypatch.setattr(su, "_download", lambda name, size: requested.append(name) or get(name, size))
    token = install(root)
    assert set(requested) == {su.MANIFEST, "BUILD_INFO.json", "app_shell/web/index.html", "yara_app/new.py"}
    assert (root / "app_shell/web/index.html").read_bytes() == b"new\n"
    assert (root / "yara_app/new.py").is_file()
    assert not su.check_update(root)["install_token"]
    assert su.update_status(root)["rollback_version"] == "2.9.9"
    monkeypatch.setattr(su, "_download", lambda *args: pytest.fail("unexpected network"))
    result = su.rollback_update(root, token)
    assert result["current_version"] == "2.9.9" and result["restart_required"]
    assert (root / su.MANIFEST).read_bytes() == local
    assert (root / "app_shell/web/index.html").read_bytes() == b"old\r\n"
    assert not (root / "yara_app/new.py").exists()
    assert all((root / f).read_bytes() == b"private-example" for f in user_files)


@pytest.mark.parametrize("version", ["2.9.9", "2.1.0"])
def test_version_guard_and_no_downgrade(project, version):
    root, remote = project
    release(remote, version)
    assert not su.check_update(root)["install_token"]
    forged = su._token((root / su.MANIFEST).read_bytes(), (remote / su.MANIFEST).read_bytes())
    with pytest.raises(su.UpdateError, match="новой версии"):
        su.install_update(root, forged)


@pytest.mark.parametrize("case", ["changed", "dependency", "git", "missing", "collision"])
def test_unsupported_layout_or_changes(project, case):
    root, remote = project
    if case == "changed":
        put(root, "app_shell/server.py", b"local")
    elif case == "git":
        (root / ".git").mkdir()
    elif case == "dependency":
        put(remote, "requirements.txt", b"new")
        release(remote, "2.10.0")
    elif case == "collision":
        put(root, "yara_app/new.py", b"local")
    else:
        (root / su.MANIFEST).unlink()
    check = su.check_update(root)
    assert check["available_version"] and not check["install_token"]
    assert not (root / su._RESTORE).exists()


@pytest.mark.parametrize("name", [
    "profiles/test.py", "control/settings.json", "yara_app/../foo.py", "/root.py",
    "app_shell/web/.env", "yara_app/nul.py", "app_shell/web/com1.js", "scripts/a.py:ads",
    "yara_app/aux.py", "scripts\\foo.py", "C:/bad.py", "scripts/%2e%2e/a.py", "scripts/.env",
])
def test_untrusted_manifest_paths(project, name):
    root, remote = project
    manifest = json.loads((remote / su.MANIFEST).read_bytes())
    manifest["files"][name] = "f" * 64
    put(remote, su.MANIFEST, su._serialize(manifest))
    with pytest.raises(su.UpdateError, match="недопустимый"):
        su.check_update(root)


def test_integrity_and_race(project):
    root, remote = project
    token = su.check_update(root)["install_token"]
    put(remote, "app_shell/web/index.html", b"bogus")
    with pytest.raises(su.UpdateError, match="не совпадают"):
        su.install_update(root, token)
    release(remote, "2.10.1")
    with pytest.raises(su.UpdateError, match="Версия изменилась"):
        su.install_update(root, token)
    token = su.check_update(root)["install_token"]
    put(root, "app_shell/server.py", b"local changes")
    with pytest.raises(su.UpdateError, match="локальные изменения"):
        su.install_update(root, token)
    assert (root / "app_shell/server.py").read_bytes() == b"local changes"
    assert not (root / su._RESTORE).exists()


def test_busy_after_download_prevents_commit(project, monkeypatch):
    root, _ = project
    requested = []
    get = su._download
    monkeypatch.setattr(su, "_download", lambda name, size: requested.append(name) or get(name, size))

    @contextmanager
    def busy():
        assert "app_shell/web/index.html" in requested
        if requested:
            raise su.UpdateError("Очередь уже запущена.")
        yield

    with pytest.raises(su.UpdateError, match="Очередь"):
        su.install_update(root, su.check_update(root)["install_token"], before_write=busy)
    assert not (root / su._RESTORE).exists()
    assert (root / "app_shell/web/index.html").read_bytes() == b"old\r\n"


def test_backup_integrity_before_rollback(project):
    root, _ = project
    token = install(root)
    backup = json.loads((root / su._RESTORE).read_bytes())
    backup["sources"]["app_shell/server.py"] = su._b64(b"tampered")
    put(root, su._RESTORE, su._serialize(backup))
    with pytest.raises(su.UpdateError, match="изменилась"):
        su.rollback_update(root, token)
    with pytest.raises(su.UpdateError, match="сумма"):
        su.rollback_update(root, su.update_status(root)["rollback_token"])
    assert su.update_status(root)["current_version"] == "2.10.0"


def test_hardlinked_file_is_never_replaced(project, tmp_path):
    root, _ = project
    protected = tmp_path / "linked"
    protected.hardlink_to(root / "app_shell/web/index.html")
    assert not su.check_update(root)["install_token"]
    assert protected.read_bytes() == b"old\r\n"


def test_restore_never_overwrites_edited_file(project):
    root, _ = project
    token = install(root)
    put(root, "yara_app/new.py", b"new content")
    with pytest.raises(su.UpdateError, match="изменились"):
        su.rollback_update(root, token)
    assert (root / "yara_app/new.py").read_bytes() == b"new content"
    assert su.update_status(root)["current_version"] == "2.10.0"


@pytest.mark.parametrize("interrupt", [True, False])
def test_interrupted_install(project, monkeypatch, interrupt):
    root, _ = project
    token = su.check_update(root)["install_token"]
    original = su._write

    def write(path, data, **kwargs):
        if path.name == su.MANIFEST and b"2.10.0" in data:
            if interrupt:
                raise KeyboardInterrupt
            raise OSError("disk full")
        original(path, data, **kwargs)

    monkeypatch.setattr(su, "_write", write)
    if interrupt:
        with pytest.raises(KeyboardInterrupt):
            su.install_update(root, token)
        status = su.update_status(root)
        assert "прервана" in status["message"]
        assert not su.check_update(root)["install_token"]
        su.rollback_update(root, status["rollback_token"])
    else:
        with pytest.raises(su.UpdateError, match="восстановлена"):
            su.install_update(root, token)
    assert su.update_status(root)["current_version"] == "2.9.9"
    assert (root / "app_shell/web/index.html").read_bytes() == b"old\r\n"
    assert not (root / "yara_app/new.py").exists()


@pytest.mark.parametrize("legacy", [False, True])
def test_resume_interrupted_manual_rollback_after_removing_added_module(project, monkeypatch, legacy):
    root, remote = project
    before = (root / su.MANIFEST).read_bytes()
    # The importer sorts after the new module. The old updater removed that module first.
    put(remote, "yara_app/unchanged.py", b"from yara_app import new\n")
    release(remote, "2.10.0")
    token = install(root)
    original = su._write

    def interrupt(path, data, **kwargs):
        if path.name == "unchanged.py":
            raise KeyboardInterrupt
        original(path, data, **kwargs)

    if legacy:
        # Emulate an interruption left by an earlier release, with BUILD_INFO still new.
        put(root, "app_shell/web/index.html", b"old\r\n")
        (root / "yara_app/new.py").unlink()
    else:
        with monkeypatch.context() as patch:
            patch.setattr(su, "_write", interrupt)
            with pytest.raises(KeyboardInterrupt):
                su.rollback_update(root, token)
        assert (root / "yara_app/new.py").exists()
    assert (root / "app_shell/web/index.html").read_bytes() == b"old\r\n"
    assert (root / "yara_app/unchanged.py").read_bytes() != b"untouched"
    monkeypatch.setattr(su, "_download", lambda *args: pytest.fail("unexpected network during recovery"))
    status = su.update_status(root)
    assert "прервана" in status["message"]
    assert status["rollback_token"] == token
    assert su.check_update(root) == status
    result = su.rollback_update(root, status["rollback_token"])
    assert result["current_version"] == "2.9.9" and result["restart_required"]
    assert (root / su.MANIFEST).read_bytes() == before == build_manifest(root)
    assert not (root / su._RESTORE).exists()


def test_redirect_size_timeout(monkeypatch):
    class Response:
        status = 301

        def __init__(self, host, timeout):
            assert host == "raw.githubusercontent.com" and timeout > 0

        def request(self, method, path, headers):
            assert method == "GET" and path == "/Veldin513/Tiktok-heart/main/UPDATE_MANIFEST.json"

        def getresponse(self):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read1(self, size):
            if self.status == 200:
                return bytes(size)
            raise AssertionError("unexpected read")

        def close(self):
            pass

    monkeypatch.setattr(su.http.client, "HTTPSConnection", Response)
    with pytest.raises(su.UpdateError, match="GitHub не предоставил"):
        su._download(su.MANIFEST, 10)
    Response.status = 404
    with pytest.raises(su.UpdateError, match="нет манифеста"):
        su._download(su.MANIFEST, 10)
    Response.status = 200
    with pytest.raises(su.UpdateError, match="Размер"):
        su._download(su.MANIFEST, 10)
    monkeypatch.setattr(Response, "getresponse", lambda self: (_ for _ in ()).throw(TimeoutError("secret")))
    with pytest.raises(su.UpdateError, match="Нет связи") as exc:
        su._download(su.MANIFEST, 10)
    assert "secret" not in str(exc.value)


def test_premature_eof_is_reported_as_network_loss(monkeypatch):
    class Connection:
        body = b"trunc"

        def __init__(self, host, timeout):
            pass

        def request(self, method, path, headers):
            pass

        def makefile(self, mode):
            return BytesIO(b"HTTP/1.1 200 OK\r\nContent-Length: 12\r\n\r\n" + self.body)

        def getresponse(self):
            response = HTTPResponse(self)
            response.begin()
            return response

        def close(self):
            pass

    monkeypatch.setattr(su.http.client, "HTTPSConnection", Connection)
    with pytest.raises(su.UpdateError, match="Нет связи"):
        su._download(su.MANIFEST, 256)
    Connection.body = b"complete now"
    assert su._download(su.MANIFEST, 256) == Connection.body


def test_offline_restart_keeps_last_rollback_and_retry_restores_added_files(project, monkeypatch):
    root, remote = project
    old_token = install(root)
    previous = (root / su.MANIFEST).read_bytes()
    extra = ["app_shell/web/new.js", "yara_app/another.py"]
    for name in extra:
        put(remote, name, b"# added in version three\n")
    release(remote, "2.10.1")
    token = su.check_update(root)["install_token"]
    get = su._download
    requested = []

    def interrupted(name, limit):
        requested.append(name)
        if name == extra[1]:
            raise su.UpdateError("Нет связи с GitHub.")
        return get(name, limit)

    with monkeypatch.context() as patch:
        patch.setattr(su, "_download", interrupted)
        with pytest.raises(su.UpdateError, match="Нет связи"):
            su.install_update(root, token)
        assert requested[-2:] == extra
        patch.setattr(su, "_download", lambda *_: pytest.fail("unexpected network on restart"))
        assert not su.recover_interrupted(root)
        assert su.update_status(root)["rollback_token"] == old_token
        assert (root / su.MANIFEST).read_bytes() == previous == build_manifest(root)
        assert all(not (root / name).exists() for name in extra)

    assert su.install_update(root, token)["current_version"] == "2.10.1"
    su._restart.discard(root.resolve())
    assert all((root / name).read_bytes() == (remote / name).read_bytes() for name in extra)
    crash_update(root, remote, su.MANIFEST, "rollback")
    monkeypatch.setattr(su, "_download", lambda *_: pytest.fail("unexpected network on restart"))
    assert "2.10.0" in su.recover_interrupted(root)
    assert (root / su.MANIFEST).read_bytes() == previous == build_manifest(root)
    assert (root / "yara_app/new.py").read_bytes() == b"pass\n"
    assert all(not (root / name).exists() for name in extra)


def crash_update(root, remote, point, operation="install"):
    # Hard-exit a dedicated process, bypassing Python exception handling and cleanup.
    code = """
import os, sys
from pathlib import Path
from yara_app import source_updates as su
root, remote = map(Path, sys.argv[1:3])
point, operation = sys.argv[3:]
su._download = lambda name, size: (remote / name).read_bytes()
original = su._write

def write(path, data, **kwargs):
    original(path, data, **kwargs)
    if path.relative_to(root).as_posix() == point:
        os._exit(73)

su._write = write
if operation == 'install':
    su.install_update(root, su.check_update(root)['install_token'])
elif operation == 'rollback':
    su.rollback_update(root, su.update_status(root)['rollback_token'])
else:
    su.recover_interrupted(root)
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", code, root, remote, point, operation],
        cwd=Path(__file__).resolve().parents[1], env={**os.environ, "YARA_BASE_DIR": str(root)},
        capture_output=True, timeout=20, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 73, result.stderr.decode(errors="replace")


@pytest.mark.parametrize(("operation", "point"), [
    ("install", su._INSTALLING), ("install", su._BUILD), ("install", "app_shell/web/index.html"),
    ("install", "yara_app/new.py"), ("install", su.MANIFEST),
    ("rollback", su._BUILD), ("rollback", "app_shell/web/index.html"), ("rollback", su.MANIFEST),
])
def test_process_crash_and_restart(project, monkeypatch, operation, point):
    root, remote = project
    originals = ["profiles/a/state.json", "logs/test.log", "control/schedule.json", "control/queue.json"]
    for name in originals:
        put(root, name, b"preserve")
    if operation == "rollback":
        install(root)
    crash_update(root, remote, point, operation)
    monkeypatch.setattr(su, "_download", lambda *args: pytest.fail("network during recovery"))
    assert "прервана" in su.check_update(root)["message"]
    committed = operation == "install" and point == su.MANIFEST
    version = "2.10.0" if committed else "2.9.9"
    assert version in su.recover_interrupted(root)
    assert not su.recover_interrupted(root)
    assert not su._pending(root)
    assert (root / su.MANIFEST).read_bytes() == build_manifest(root)
    assert bool(su.update_status(root)["rollback_token"]) == committed
    assert all((root / name).read_bytes() == b"preserve" for name in originals)
    if committed:
        su.rollback_update(root, su.update_status(root)["rollback_token"])
        assert (root / su.MANIFEST).read_bytes() == build_manifest(root)


def test_second_crash_keeps_previous_rollback(project):
    root, remote = project
    token = install(root)
    put(remote, "app_shell/web/index.html", b"third")
    release(remote, "2.10.1")
    crash_update(root, remote, "app_shell/web/index.html")
    crash_update(root, remote, su._BUILD, "recover")
    assert "2.10.0" in su.recover_interrupted(root)
    assert su.update_status(root)["rollback_token"] == token
    assert su.rollback_update(root, token)["current_version"] == "2.9.9"


@pytest.mark.parametrize("operation", ["install", "rollback"])
def test_restart_restores_lost_manifest_only_for_interrupted_operation(project, monkeypatch, operation):
    root, remote = project
    before = (root / su.MANIFEST).read_bytes()
    if operation == "rollback":
        install(root)
    crash_update(root, remote, "app_shell/web/index.html", operation)
    (root / su.MANIFEST).unlink()
    monkeypatch.setattr(su, "_download", lambda *_: pytest.fail("network during recovery"))
    assert "2.9.9" in su.recover_interrupted(root)
    assert (root / su.MANIFEST).read_bytes() == before == build_manifest(root)
    assert not su.restart_required(root)
    assert not su.recover_interrupted(root)


def test_missing_manifest_without_pending_marker_does_not_authorize_rollback(project):
    root, _ = project
    token = install(root)
    (root / su.MANIFEST).unlink()
    before = build_manifest(root)
    assert not su.recover_interrupted(root)
    with pytest.raises(su.UpdateError):
        su.rollback_update(root, token)
    assert build_manifest(root) == before
    assert not (root / su.MANIFEST).exists()
    assert not su._pending(root)


@pytest.mark.parametrize("concurrent", [False, True])
def test_recovery_keeps_an_unrecognized_manifest(project, monkeypatch, concurrent):
    root, remote = project
    crash_update(root, remote, su._BUILD)
    manifest = root / su.MANIFEST
    original = su._write

    def write(path, data, **kwargs):
        if path == manifest:
            path.write_bytes(b"edited")
        original(path, data, **kwargs)

    if concurrent:
        manifest.unlink()
        monkeypatch.setattr(su, "_write", write)
    else:
        manifest.write_bytes(b"edited")
    with pytest.raises(su.UpdateError):
        su.recover_interrupted(root)
    assert manifest.read_bytes() == b"edited"
    assert su.restart_required(root)


@pytest.mark.parametrize("stale", [su._BUILD, "app_shell/web/index.html"])
def test_committed_manifest_with_a_stale_file_rolls_back_offline(project, monkeypatch, stale):
    root, remote = project
    before = (root / su.MANIFEST).read_bytes()
    old = (root / stale).read_bytes()
    crash_update(root, remote, su.MANIFEST)
    put(root, stale, old)
    monkeypatch.setattr(su, "_download", lambda *_: pytest.fail("network during recovery"))
    assert "2.9.9" in su.recover_interrupted(root)
    assert (root / su.MANIFEST).read_bytes() == before == build_manifest(root)
    assert not su.restart_required(root)


def test_install_never_overwrites_a_new_local_module(project, monkeypatch):
    root, _ = project
    path = root / "yara_app/new.py"
    original = su._write

    def write(target, data, **kwargs):
        if target == path:
            path.write_bytes(b"concurrent edit")
        original(target, data, **kwargs)

    monkeypatch.setattr(su, "_write", write)
    with pytest.raises(su.UpdateError):
        su.install_update(root, su.check_update(root)["install_token"])
    assert path.read_bytes() == b"concurrent edit"
    assert su.restart_required(root)
    path.rename(path.with_suffix(".local"))
    assert "2.9.9" in su.recover_interrupted(root)
    assert path.with_suffix(".local").read_bytes() == b"concurrent edit"


@pytest.mark.parametrize("point", ["yara_app/new.py", su.MANIFEST])
def test_recovery_refuses_local_edits(project, point):
    root, remote = project
    crash_update(root, remote, point)
    put(root, "yara_app/new.py", b"manual edit")
    with pytest.raises(su.UpdateError, match="измен"):
        su.recover_interrupted(root)
    assert (root / "yara_app/new.py").read_bytes() == b"manual edit"
    assert (root / su._BUILD).read_bytes() == (remote / su._BUILD).read_bytes()
    assert su._pending(root)


@pytest.mark.parametrize("entry", ["app_shell/server.py", "scripts/start_worker_once.py", "scripts/worker_queue_runner.py"])
def test_real_entrypoint_repairs_before_imports(project, entry):
    root, remote = project
    source = Path(__file__).resolve().parents[1]
    # Only public Python modules, without application data or user settings.
    for pattern in ("yara_app/*.py", "yara_app/ttbot/*.py", "scripts/*.py", "app_shell/server.py"):
        for path in source.glob(pattern):
            for dest in (root, remote):
                put(dest, path.relative_to(source), path.read_bytes())
    # Both the entry script and a dependency would fail if stale code ran after repair.
    data = (remote / entry).read_bytes().replace(
        b"from yara_app.project_adapter import ", b"raise RuntimeError('stale entry')\nfrom yara_app.project_adapter import ", 1,
    )
    put(remote, entry, data)
    put(remote, "yara_app/project_adapter.py", b"raise RuntimeError('mixed version')")
    release(root, "2.9.9")
    release(remote, "2.10.0")
    crash_update(root, remote, "yara_app/project_adapter.py")
    assert b"stale entry" in (root / entry).read_bytes()
    for _ in range(2):
        result = subprocess.run(
            [sys.executable, "-I", "-B", entry, "--help"], cwd=root,
            env={**os.environ, "YARA_BASE_DIR": str(root)}, capture_output=True, timeout=25,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        assert result.returncode == 0, result.stderr.decode(errors="replace")
        assert b"--help" in result.stdout
    assert (root / su.MANIFEST).read_bytes() == build_manifest(root)
    journal = (root / "logs/launcher.log").read_text("utf8")
    assert journal.count("Восстановлена версия 2.9.9") == 1


@pytest.mark.parametrize("profile", [False, True])
@pytest.mark.parametrize("browser", [False, pytest.param(True, marks=pytest.mark.skipif(
    os.name != "nt", reason="Windows browser fallback"))])
def test_unrecoverable_update_shows_instructions_without_running_backend(tmp_path, profile, browser):
    root = tmp_path / "app"
    source = Path(__file__).resolve().parents[1]
    entry = "app_shell/server.py"
    for name in (entry, "yara_app/__init__.py", "yara_app/fileio.py", "yara_app/source_updates.py",
                 "yara_app/journal_writer.py", "yara_app/redaction.py"):
        put(root, name, (source / name).read_bytes())
    if profile:
        for pattern in ("yara_app/*.py", "yara_app/ttbot/*.py"):
            for path in source.glob(pattern):
                put(root, path.relative_to(source), path.read_bytes())
    marker = "control/auth_restore.json" if profile else su._INSTALLING
    put(root, marker, b"private-invalid-data")
    if browser:
        probe = """
import ctypes, runpy, sys, webbrowser
from pathlib import Path
from types import SimpleNamespace
def capture(window, message, title, flags):
    with Path('dialog.txt').open('x', encoding='utf-8') as f:
        print(title, message, file=f)
ctypes.windll.user32 = SimpleNamespace(MessageBoxW=capture)
webbrowser.open = lambda *a: sys.exit(9)
sys.argv = ['app_shell/server.py', '--open-browser', '--webview-missing']
runpy.run_path(sys.argv[0], run_name="__main__")
"""
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-c", probe], cwd=root,
            env={**os.environ, "YARA_BASE_DIR": str(root)}, capture_output=True, timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        assert result.returncode == 0
        message = (root / "dialog.txt").read_text("utf8")
        assert ("восстановить профиль" if profile else "завершить обновление") in message
        assert "private-invalid-data" not in message and "Не удаляйте" in message
        assert not (root / "control/app_shell_server.json").exists()
        return
    with subprocess.Popen(
        [sys.executable, "-I", "-B", entry, "--desktop"], cwd=root,
        env={**os.environ, "YARA_BASE_DIR": str(root)}, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ) as child, ThreadPoolExecutor(max_workers=1) as pool:
        try:
            line = pool.submit(child.stdout.readline).result(timeout=10)
            assert line.startswith(b"TikTok Heart Desktop: http://127.0.0.1:")
            port = int(line.rsplit(b":", 1)[1].split(b"/")[0])
            conn = HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/")
            page = conn.getresponse().read().decode()
            if profile:
                assert "Не удалось восстановить профиль" in page and "Не удаляйте временные файлы" in page
                assert "Ручная установка" not in page
            else:
                assert "Не удалось завершить обновление" in page and "Ручная установка" in page
            assert "private-invalid-data" not in page
            conn.request("GET", "/api/diagnostics")
            assert conn.getresponse().status == 404
            conn.close()
        finally:
            child.stdin.close()
            try:
                assert child.wait(timeout=5) == 0
            except subprocess.TimeoutExpired:
                child.kill()
                raise
    assert (root / marker).read_bytes() == b"private-invalid-data"
    journal = (root / "logs/launcher.log").read_text("utf8")
    assert "[ERROR]" in journal and "private-invalid-data" not in journal
    assert not (root / "control/app_shell_server.json").exists()


def test_recovery_waits_for_launch_lock(project):
    root, remote = project
    crash_update(root, remote, su._BUILD)
    with (
        ThreadPoolExecutor(max_workers=1) as pool,
        su.file_lock(root / "control/worker_launch"),
        pytest.raises(su.UpdateError, match="Повторите запуск"),
    ):
        pool.submit(su.recover_interrupted, root).result(timeout=5)
    assert su._pending(root)
    assert "2.9.9" in su.recover_interrupted(root)


@pytest.mark.parametrize('damaged', [None, 'app_shell/web/index.html', su.MANIFEST])
def test_full_archive_after_an_update_does_not_offer_unrelated_rollback(project, damaged):
    root, remote = project
    previous = install(root)
    saved = (root / su._RESTORE).read_bytes()
    # Full archives replace the application files but leave release/source_updates alone.
    put(remote, "scripts/windows/install.ps1", b"new installer")
    release(remote, "2.11.0")
    shutil.copytree(remote, root, dirs_exist_ok=True)
    release(remote, "2.11.1")
    if damaged:
        (root / damaged).unlink()

    status = su.update_status(root)
    assert not status["rollback_token"] and not status["rollback_version"]
    assert (root / su._RESTORE).read_bytes() == saved
    with pytest.raises(su.UpdateError):
        su.rollback_update(root, previous)
    check = su.check_update(root)
    if damaged:
        assert not check["install_token"] and "вручную" in check["message"]
        assert not (root / damaged).exists()
        return
    assert not status["message"]
    assert check["install_token"]
    assert su.install_update(root, check["install_token"])["current_version"] == "2.11.1"
    su._restart.discard(root.resolve())
    token = su.update_status(root)["rollback_token"]
    assert token and token != previous
    assert su.rollback_update(root, token)["current_version"] == "2.11.0"


@pytest.mark.parametrize("point", [su._BUILD, su.MANIFEST])
@pytest.mark.parametrize("missing", ["app_shell/web/index.html", "yara_app/unchanged.py", "yara_app/new.py"])
def test_restart_recovers_incomplete_files_from_verified_backup(project, monkeypatch, missing, point):
    root, remote = project
    before = (root / su.MANIFEST).read_bytes()
    put(root, "control/profiles.json", b"private-example")
    if point == su._BUILD and missing == "yara_app/new.py":
        point = missing
    crash_update(root, remote, point)
    (root / missing).unlink()
    assert su.restart_required(root)
    monkeypatch.setattr(su, "_download", lambda *_: pytest.fail("network during recovery"))
    assert "2.9.9" in su.recover_interrupted(root)
    assert not su.restart_required(root)
    assert (root / su.MANIFEST).read_bytes() == before == build_manifest(root)
    assert (root / "control/profiles.json").read_bytes() == b"private-example"
    assert not (root / "yara_app/new.py").exists()


def test_restart_does_not_replace_local_edits_when_another_file_is_missing(project):
    root, remote = project
    crash_update(root, remote, su.MANIFEST)
    (root / "yara_app/unchanged.py").unlink()
    put(root, "app_shell/web/index.html", b"user edits")
    with pytest.raises(su.UpdateError):
        su.recover_interrupted(root)
    assert su.restart_required(root)
    assert (root / "app_shell/web/index.html").read_bytes() == b"user edits"
    assert not (root / "yara_app/unchanged.py").exists()


def test_restart_guard_checks_markers_without_loading_application_files(project, monkeypatch):
    root, _ = project
    assert not su.restart_required(root)
    monkeypatch.setattr(su, "_read", lambda *_: pytest.fail("unnecessary file read"))
    put(root, su._INSTALLING, b"")
    assert su.restart_required(root)
    put(root, su._ROLLING_BACK, b"")
    assert su.restart_required(root)
    (root / su._INSTALLING).unlink()
    assert su.restart_required(root)
    (root / su._ROLLING_BACK).unlink()
    assert not su.restart_required(root)
    su._restart.add(root.resolve())
    try:
        assert su.restart_required(root)
    finally:
        su._restart.discard(root.resolve())


def test_slow_last_file_cannot_commit_after_download_deadline(project, monkeypatch):
    root, remote = project
    before = (root / su.MANIFEST).read_bytes()
    token = su.check_update(root)["install_token"]
    get = su._download
    elapsed = [0.0]

    def slow(name, limit):
        if name == "yara_app/new.py":
            elapsed[0] += 65
        return get(name, limit)

    with monkeypatch.context() as patch:
        patch.setattr(su, "_download", slow)
        patch.setattr(su, "time", SimpleNamespace(monotonic=lambda: elapsed[0]))
        with pytest.raises(su.UpdateError, match="времени"):
            su.install_update(root, token)
    assert not su.restart_required(root)
    assert before == (root / su.MANIFEST).read_bytes() == build_manifest(root)
    assert not (root / su._RESTORE).exists()
    assert su.install_update(root, token)["restart_required"]
    assert build_manifest(root) == (remote / su.MANIFEST).read_bytes()


def test_invalid_python_entry_is_refused_before_any_file_change(project):
    root, remote = project
    before = build_manifest(root)
    put(remote, "app_shell/server.py", b"if True:\ninvalid entry point\n")
    release(remote, "2.10.0")
    token = su.check_update(root)["install_token"]
    with pytest.raises(su.UpdateError, match="Python") as error:
        su.install_update(root, token)
    assert "invalid entry" not in str(error.value)
    assert build_manifest(root) == before == (root / su.MANIFEST).read_bytes()
    assert not su.restart_required(root) and not (root / su._RESTORE).exists()


def test_restore_never_replaces_a_file_created_during_repair(project, monkeypatch):
    root, remote = project
    crash_update(root, remote, su._BUILD)
    path = root / "yara_app/unchanged.py"
    path.unlink()
    original = su._write

    def write(target, data, **kwargs):
        if target == path:
            path.write_bytes(b"concurrent edit")
        original(target, data, **kwargs)

    monkeypatch.setattr(su, "_write", write)
    with pytest.raises(su.UpdateError):
        su.recover_interrupted(root)
    assert su.restart_required(root)
    assert path.read_bytes() == b"concurrent edit"


def test_dripping_response_cannot_hold_updater_indefinitely(monkeypatch):
    elapsed = [0]
    closed = []

    class Connection:
        status = 200
        length = None

        def __init__(self, host, timeout):
            pass

        def request(self, method, path, headers):
            pass

        def getresponse(self):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read1(self, size):
            elapsed[0] += 5
            return b"x"

        def close(self):
            closed.append(True)

    monkeypatch.setattr(su.http.client, "HTTPSConnection", Connection)
    monkeypatch.setattr(su, "time", SimpleNamespace(monotonic=lambda: elapsed[0]))
    with pytest.raises(su.UpdateError, match="времени"):
        su._download(su.MANIFEST, 1024)
    assert closed and elapsed[0] <= 35
