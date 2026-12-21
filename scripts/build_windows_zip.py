"""Package the compiled window and verified sources, never the active installation."""
from __future__ import annotations

import argparse
import sys
import zipfile
from pathlib import Path

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.build_update_manifest import PLATFORM_FILES, RUNTIME_SCRIPTS, build_manifest
from yara_app import source_updates as updates

SHELL = 'src-tauri/target/release/yara-control.exe'
DOCS = ('README.md', 'INSTALL.md', 'CHANGELOG.md', 'LICENSE', 'SECURITY.md',
        'docs/CHROME_SESSION_IMPORT.md', 'docs/CODE_REVIEW_2026-10-25.md')
LAUNCHERS = RUNTIME_SCRIPTS + PLATFORM_FILES


def package(project: Path, shell: Path, destination: Path) -> None:
    raw = updates._read(updates._path(project, updates.MANIFEST))
    if raw != build_manifest(project):
        raise ValueError('Пересоберите UPDATE_MANIFEST.json после изменений.')
    files = updates._read_sources(project, updates._parse(raw))
    files[updates.MANIFEST] = raw
    missing = [name for name in LAUNCHERS if not (project / name).is_file()]
    if missing:
        raise ValueError('Не хватает файлов установки. ' + ', '.join(missing))
    for name in DOCS + PLATFORM_FILES:
        files[name] = updates._read(updates._path(project, name))
    with shell.open('rb') as binary:
        if binary.read(2) != b'MZ':
            raise ValueError('Укажите собранную оболочку Windows.')
    destination.parent.mkdir(exist_ok=True, parents=True)
    with zipfile.ZipFile(destination, 'x', compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in sorted(files.items()):
            if name.endswith(('.bat', '.vbs', '.ps1')):
                data = data.replace(b'\r\n', b'\n').replace(b'\n', b'\r\n')
            archive.writestr('TikTok Heart/' + name, data)
        archive.write(shell, 'TikTok Heart/' + SHELL)


if __name__ == '__main__':
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--shell', type=Path, default=root / SHELL)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    package(root, args.shell, args.output)
    print(args.output)
