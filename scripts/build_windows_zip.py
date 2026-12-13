"""Package the compiled window and verified sources, never the active installation."""
from __future__ import annotations

import argparse
import sys
import zipfile
from pathlib import Path

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.build_update_manifest import _PLATFORM, build_manifest
from yara_app import source_updates as updates

SHELL = 'src-tauri/target/release/yara-control.exe'
DOCS = ('README.md', 'INSTALL.md', 'CHANGELOG.md', 'LICENSE')
LAUNCHERS = ('Install.bat', 'start_app.bat', 'start_app.vbs', 'recover_profiles.vbs',
             'scripts/windows/install.ps1', 'scripts/windows/runtime.lock',
             'scripts/windows/python_env.bat', 'scripts/windows/start_app_shell.bat',
             'scripts/windows/start_worker.vbs', 'scripts/windows/start_worker.ps1')


def package(project: Path, shell: Path, destination: Path) -> None:
    raw = updates._read(updates._path(project, updates.MANIFEST))
    if raw != build_manifest(project):
        raise ValueError('Пересоберите UPDATE_MANIFEST.json после изменений.')
    files = updates._read_sources(project, updates._parse(raw))
    files[updates.MANIFEST] = raw
    for name in DOCS:
        files[name] = updates._read(updates._path(project, name))
    for pattern in _PLATFORM:
        if pattern.startswith('src-tauri/'):
            continue
        for path in project.glob(pattern):
            name = path.relative_to(project).as_posix()
            files[name] = updates._read(updates._path(project, name))
    if set(LAUNCHERS).difference(files):
        raise ValueError('Не хватает файлов установки.')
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
