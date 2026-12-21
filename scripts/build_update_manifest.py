"""Build UPDATE_MANIFEST.json in a clean release tree, after setting BUILD_INFO.json version."""
from __future__ import annotations

import sys
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from yara_app import source_updates as updates

# scripts/ contains both public entry points and local build tools. Keep this
# list shared with the ZIP builder so a scratch script never becomes an update.
RUNTIME_SCRIPTS = (
    "scripts/check_runtime.py", "scripts/import_chrome_session.py", "scripts/manual_tiktok_login.py",
    "scripts/recover_profiles.py", "scripts/session_access.py",
    "scripts/start_worker_once.py", "scripts/worker_queue_runner.py",
)
WINDOWS_LAUNCHERS = (
    "Install.bat", "start_app.bat", "start_app.vbs", "recover_profiles.vbs", "session_access.bat",
    "scripts/windows/install.ps1", "scripts/windows/runtime.lock", "scripts/windows/python_env.bat",
    "scripts/windows/start_app_shell.bat", "scripts/windows/start_yara_tauri.bat",
    "scripts/windows/manual_tiktok_login.bat", "scripts/windows/import_chrome_session.bat",
    "scripts/windows/import_chrome_session.ps1", "scripts/windows/run_telegram_bot_background.bat",
    "scripts/windows/start_worker.bat", "scripts/windows/start_worker.vbs", "scripts/windows/start_worker.ps1",
    "scripts/windows/register_worker_schedule.bat", "scripts/windows/register_worker_schedule.ps1",
    "scripts/windows/unregister_worker_schedule.bat", "scripts/windows/unregister_worker_schedule.ps1",
    # Older shortcuts still use these two names for the window and one-off job.
    "scripts/windows/start_bot.bat", "scripts/windows/run_bot.bat",
)

# Do not recurse into user data, profiles, backups, logs or build outputs.
_PATTERNS = (
    "app_shell/server.py", "app_shell/web/*.html", "app_shell/web/*.css", "app_shell/web/*.js",
    "yara_app/*.py", "yara_app/ttbot/*.py", *RUNTIME_SCRIPTS, "BUILD_INFO.json",
)
# Changing one of these requires a manual installation or a rebuilt Windows shell.
PLATFORM_FILES = ("requirements.txt", "requirements-desktop.txt", "app_shell/web/app_icon.png", *WINDOWS_LAUNCHERS)
_NATIVE_BUILD = (
    "src-tauri/src/*.rs", "src-tauri/build.rs", "src-tauri/Cargo.toml", "src-tauri/Cargo.lock",
    "src-tauri/tauri.conf.json", "src-tauri/icons/icon.ico", "src-tauri/icons/icon.png",
)


def _hashes(root: Path, patterns: tuple[str, ...]) -> dict[str, str]:
    result = {}
    for pattern in patterns:
        for path in root.glob(pattern):
            name = path.relative_to(root).as_posix()
            data = updates._read(updates._path(root, name))
            result[name] = updates._sha(data if path.suffix in {".png", ".ico"} else updates._normalized(data))
    return result


def build_manifest(root: Path) -> bytes:
    files = _hashes(root, _PATTERNS)
    platform = _hashes(root, PLATFORM_FILES + _NATIVE_BUILD)
    doc = {
        "schema": 1,
        "version": updates._version(updates._read(updates._path(root, "BUILD_INFO.json"))),
        "platform": updates._sha(updates._serialize(platform)),
        "files": files,
    }
    raw = updates._serialize(doc)
    updates._read_sources(root, updates._parse(raw))
    return raw


if __name__ == "__main__":
    project = Path(__file__).resolve().parents[1]
    manifest = build_manifest(project)
    updates._write(updates._path(project, updates.MANIFEST), manifest)
    print(f"Wrote {updates.MANIFEST} ({len(updates._parse(manifest)['files'])} files).")
