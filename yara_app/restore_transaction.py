"""Crash recovery for one profile restore, serialized by worker_launch and auth_backup."""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import stat
import tempfile
from contextlib import ExitStack, contextmanager
from pathlib import Path, PurePosixPath

from yara_app.fileio import atomic_write_text, file_lock
from yara_app.paths import profile_directory

MARKER = 'auth_restore.json'


class RestorePending(RuntimeError):
    """The original files must be kept intact until the restore can be recovered."""


def _identity(path: Path):
    # A rename on the same volume preserves the file ID. Never remove an
    # unrelated file that appeared at the same path while the app was closed.
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if (stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400
            or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))):
        raise ValueError('Недопустимый тип файла восстановления.')
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]


def _tree_stamp(path: Path):
    # Editing an existing file does not update its parent directory's mtime.
    # Check metadata only, never read browser contents into the recovery record.
    if not path.is_dir():
        return None
    digest = hashlib.sha256()
    for child in sorted(path.rglob('*')):
        relative = child.relative_to(path).as_posix()
        digest.update(json.dumps([relative, _identity(child)]).encode())
    return digest.hexdigest()


def _checked(base: Path, relative: str) -> Path:
    parts = PurePosixPath(relative)
    if (not parts.parts or parts.is_absolute() or parts.as_posix() != relative
            or any(p == '..' or p.endswith(('.', ' ')) or any(c in p for c in ':\\\0') for p in parts.parts)):
        raise ValueError('Недопустимый путь восстановления.')
    target = base / relative
    if target.resolve() != target.absolute():
        raise ValueError('Папка восстановления содержит ссылку.')
    return target


class RestoreTransaction:
    def __init__(self, base: Path, data: dict):
        self.base = base
        self.marker = base / 'control' / MARKER
        self.data = data
        self.profile = data['profile']
        if (not isinstance(self.profile, str) or profile_directory(base, self.profile) != base / 'profiles' / self.profile
                or not re.fullmatch(r'auth_restore_[a-z0-9_]{8}', data['folder'])
                or data['phase'] not in ('discard', 'swapping', 'committed')):
            raise ValueError('Некорректная запись восстановления.')
        self.stage = _checked(base, 'backups/' + data['folder'])
        if self.stage.exists():
            if not self.stage.is_dir() or _identity(self.stage)[:2] != data['id']:
                raise ValueError('Временная папка изменилась.')
        elif data['phase'] == 'swapping':
            raise ValueError('Не найдена папка с исходными файлами.')

    @classmethod
    def load(cls, base: Path):
        marker = _checked(base, 'control/' + MARKER)
        with marker.open('rb') as stream:
            raw = stream.read(32 * 1024**2 + 1)
        if len(raw) > 32 * 1024**2:
            raise ValueError('Слишком большая запись восстановления.')
        record = json.loads(raw)
        checksum = record.pop('checksum')
        if checksum != hashlib.sha256(json.dumps(record, ensure_ascii=False).encode()).hexdigest():
            raise ValueError('Повреждена запись восстановления.')
        return cls(base, record)

    def _record(self, phase, items=None):
        data = {**self.data, 'phase': phase, 'items': items or []}
        checksum = hashlib.sha256(json.dumps(data, ensure_ascii=False).encode()).hexdigest()
        raw = json.dumps({**data, 'checksum': checksum}, ensure_ascii=False)
        if len(raw.encode('utf8')) > 32 * 1024**2:
            raise ValueError('Слишком большая запись восстановления.')
        atomic_write_text(self.marker, raw)
        self.data = data

    def cleanup(self):
        if self.data['phase'] == 'swapping':
            raise RestorePending('Не удалось завершить откат. Исходные файлы сохранены для повторного запуска.')
        if self.stage.exists():
            if _identity(self.stage)[:2] != self.data['id'] or self.stage.resolve() != self.stage:
                raise RestorePending('Папка восстановления изменилась. Файлы сохранены.')
            shutil.rmtree(self.stage)
        self.marker.unlink()

    @contextmanager
    def _locks(self, targets):
        with ExitStack() as locks:
            for live in sorted(targets, key=str):
                _checked(self.base, live.relative_to(self.base).as_posix() + '.lock')
                locks.enter_context(file_lock(live))
            yield

    def install(self, replacements):
        with self._locks(replacements):
            telegram = self.base / 'control/telegram_bot_v2.json'
            if staged := replacements.get(telegram):
                from yara_app.telegram_setup import TelegramSetup

                # The queue survives the restore. Reconcile its grants while
                # settings are locked, before recording the staged file ID.
                _identity(telegram)
                TelegramSetup.prepare_restored_access(telegram, staged)
            items = [[live.relative_to(self.base).as_posix(), _identity(live),
                      _identity(staged) if staged else None, _tree_stamp(staged) if staged else None]
                     for live, staged in replacements.items()]
            if not items:
                self._record('committed')
                return
            self._record('swapping', items)
            try:
                for index, (live, staged) in enumerate(replacements.items()):
                    if _identity(live) != items[index][1]:
                        raise ValueError('Файл профиля изменился.')
                    if items[index][1] is not None:
                        live.rename(self.stage / f'previous_{index}')
                    if staged is not None:
                        staged.rename(live)
                self._record('committed')
            except Exception:
                self._rollback(list(replacements))
                raise

    def _rollback(self, targets):
        # Validate every destination first. The same plan survives a second
        # crash before or after either rename in this loop.
        actions = []
        for index, live in enumerate(targets):
            _, old, new, stamp = self.data['items'][index]
            previous = self.stage / f'previous_{index}'
            original = _identity(previous)
            current = _identity(live)
            if original is None and current == old:
                continue
            if original != old or (current is not None and (current != new or _tree_stamp(live) != stamp)):
                raise RestorePending('Файлы профиля изменились. Автоматический откат остановлен.')
            actions.append((index, live, previous, current, old))
        for index, live, previous, current, old in reversed(actions):
            if _identity(live) != current or _identity(previous) != old:
                raise RestorePending('Файлы изменились во время отката.')
            if current is not None:
                live.rename(self.stage / f'failed_{index}')
            if old is not None:
                previous.rename(live)
        self._record('discard')

    def recover(self, classify):
        if self.data['phase'] == 'swapping':
            targets = []
            for name, old, new, _stamp in self.data['items']:
                kind = classify(name + '/' if name.endswith(('/user_data', '/state')) else name,
                                self.profile, include_global=self.data['global'])
                if kind not in ('profile', 'global'):
                    raise ValueError('Недопустимая область восстановления.')
                if any(value is not None and (not isinstance(value, list) or len(value) != 4
                       or not all(isinstance(n, int) for n in value)) for value in (old, new)):
                    raise ValueError('Некорректное описание файла.')
                targets.append(_checked(self.base, name))
            if not targets or len(set(targets)) != len(targets):
                raise ValueError('Некорректный набор файлов.')
            with self._locks(targets):
                self._rollback(targets)
        self.cleanup()


@contextmanager
def restore_staging(base: Path, profile: str, include_global: bool):
    marker = _checked(base, 'control/' + MARKER)
    if marker.exists():
        raise RestorePending('Сначала завершите предыдущее восстановление. Перезапустите приложение.')
    stage = Path(tempfile.mkdtemp(prefix='auth_restore_', dir=_checked(base, 'backups')))
    transaction = RestoreTransaction(base, {
        'profile': profile, 'folder': stage.name, 'id': _identity(stage)[:2],
        'phase': 'discard', 'global': include_global,
    })
    try:
        transaction._record('discard')
    except Exception:
        stage.rmdir()
        raise
    try:
        yield transaction
    except Exception as exc:
        transaction.cleanup()
        raise RuntimeError('Восстановление отменено. Исходные файлы профиля сохранены.') from exc
    else:
        transaction.cleanup()
