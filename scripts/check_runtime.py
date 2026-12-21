"""Fast local check for the packaged Windows launchers. Never imports the app."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path


def _modules_ready(base: Path) -> bool:
    # Ignore unavailable update metadata on older/manual installations. The
    # updater validates the manifest separately. Only scan known code folders.
    try:
        with (base / 'UPDATE_MANIFEST.json').open('rb') as stream:
            doc = json.loads(stream.read(65537))
    except (OSError, ValueError, RecursionError):
        return True
    if not isinstance(doc, dict) or not isinstance(doc.get('files'), dict):
        return True
    modules: dict[str, set[str]] = {}
    for name in doc['files']:
        match = re.fullmatch(r'(scripts|yara_app(?:/ttbot)?|app_shell)/([a-z_][a-z0-9_]{0,80}\.py)', name)
        if match:
            modules.setdefault(match[1], set()).add(match[2])
    for folder, expected in modules.items():
        with os.scandir(base / folder) as entries:
            for entry in entries:
                if entry.name in expected and entry.is_file(follow_symlinks=False) and entry.stat().st_size:
                    expected.remove(entry.name)
        if expected:
            return False
    return True


def frontend_ready(base: Path) -> bool:
    # Let the server restore a consistent tree before checking a mixed update.
    updates = base / 'release/source_updates'
    if any((updates / marker).is_file() for marker in ('installing.json', 'rolling_back.json')):
        return True
    web = base / 'app_shell/web'
    try:
        index = (web / 'index.html').read_text('utf-8-sig')
        assets = set(re.findall(r"""<(?:script|link)\b[^>]*?\b(?:src|href)=["']/([^"'?#]+)""", index))
        if '</html>' not in index or not {'app.js', 'styles.css'} <= assets:
            return False
        # One directory scan on Windows. Do not follow paths from the HTML
        # or read the body of each script every time the window opens.
        with os.scandir(web) as entries:
            for entry in entries:
                if entry.name in assets and entry.is_file(follow_symlinks=False) and entry.stat().st_size:
                    assets.remove(entry.name)
        return not assets and _modules_ready(base)
    except (OSError, UnicodeError):
        return False


def browsers_ready(base: Path, manifest: Path, *, setup: bool = False) -> bool:
    # Importing the Python bindings does not check the bundled installer.
    # A missing driver requires replacing the runtime before downloading Chromium.
    try:
        for path in (manifest.parent.parent / 'node.exe', manifest.parent / 'cli.js'):
            if not path.is_file() or not path.stat().st_size:
                return False
        data = json.loads(manifest.read_text('utf8'))
        if not isinstance(data, dict) or not isinstance(data.get('browsers'), list):
            return False
        revisions = {}
        for entry in data['browsers']:
            if not isinstance(entry, dict):
                return False
            name, revision = entry.get('name'), entry.get('revision')
            if (not isinstance(name, str) or not name.strip() or name in revisions
                    or not isinstance(revision, str) or not re.fullmatch('[0-9]+', revision)):
                return False
            revisions[name] = revision
        for name, executable in [('chromium', 'chrome.exe'), ('chromium-headless-shell', 'chrome-headless-shell.exe')]:
            if name not in revisions:
                return False
            if not setup:
                folder = base / '.playwright-browsers' / (name.replace('-', '_') + '-' + revisions[name])
                if not any(path.is_file() and path.stat().st_size for path in folder.glob('*/' + executable)):
                    return False
        return True
    except (OSError, ValueError, RecursionError):
        return False


def ready(base: Path, runtime: Path, *, setup: bool = False, verify_install: bool = False) -> bool:
    lock = (base / 'scripts/windows/runtime.lock').read_bytes()
    # Only the installer runs the full check before publishing heart-ready.
    if not setup and not verify_install:
        marker = (runtime / 'heart-ready').read_text('ascii').strip().lower()
        if marker != hashlib.sha256(lock).hexdigest():
            return False
    for line in lock.decode('ascii').splitlines():
        if line.strip():
            name, expected = line.split()[0].split('==')
            if version(name) != expected:
                return False
    import tkinter

    import certifi
    import cryptography.fernet
    import playwright.sync_api
    import psutil

    tkinter.Tcl()
    if not (Path(certifi.where()).is_file() and cryptography.fernet.Fernet and psutil.Process):
        return False
    manifest = Path(playwright.__file__).parent / 'driver/package/browsers.json'
    return browsers_ready(base, manifest, setup=setup) and (setup or frontend_ready(base))


if __name__ == '__main__':
    try:
        valid = ready(Path(__file__).resolve().parents[1], Path(sys.executable).parent,
                      setup='--setup' in sys.argv, verify_install='--verify-install' in sys.argv)
    except (OSError, ValueError, ImportError, PackageNotFoundError, KeyError, RuntimeError):
        valid = False
    sys.exit(0 if valid else 1)
