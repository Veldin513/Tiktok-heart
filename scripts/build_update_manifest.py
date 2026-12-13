"""Build UPDATE_MANIFEST.json in a clean release tree, after setting BUILD_INFO.json version."""
from __future__ import annotations

import sys
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from yara_app import source_updates as updates

# Do not recurse into user data, profiles, backups, logs or build outputs.
_PATTERNS = (
    "app_shell/server.py", "app_shell/web/*.html", "app_shell/web/*.css", "app_shell/web/*.js",
    "yara_app/*.py", "yara_app/ttbot/*.py", "scripts/*.py", "BUILD_INFO.json",
)
# Changing one of these requires a manual installation or a rebuilt Windows shell.
_PLATFORM = (
    "requirements.txt", "requirements-desktop.txt", "Install.bat", "scripts/windows/runtime.lock",
    "start_app.bat", "start_app.vbs", "recover_profiles.vbs",
    "scripts/windows/*.bat", "scripts/windows/*.ps1", "scripts/windows/*.vbs", "src-tauri/src/*.rs",
    "src-tauri/build.rs", "src-tauri/Cargo.toml", "src-tauri/tauri.conf.json", "app_shell/web/app_icon.png",
)


def _hashes(root: Path, patterns: tuple[str, ...]) -> dict[str, str]:
    result = {}
    for pattern in patterns:
        for path in root.glob(pattern):
            name = path.relative_to(root).as_posix()
            data = updates._read(updates._path(root, name))
            result[name] = updates._sha(data if path.suffix == ".png" else updates._normalized(data))
    return result


def build_manifest(root: Path) -> bytes:
    files = _hashes(root, _PATTERNS)
    platform = _hashes(root, _PLATFORM)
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
