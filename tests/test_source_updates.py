"""All release and installation files are generated in the test directory; network calls are mocked."""
from __future__ import annotations

import json
import shutil
from contextlib import contextmanager
from pathlib import Path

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

    def write(path, data):
        if path.name == su.MANIFEST and b"2.10.0" in data:
            if interrupt:
                raise KeyboardInterrupt
            raise OSError("disk full")
        original(path, data)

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

    def interrupt(path, data):
        if path.name == "unchanged.py":
            raise KeyboardInterrupt
        original(path, data)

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

        def read(self, size):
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
