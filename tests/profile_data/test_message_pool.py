import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from yara_app import project_adapter
from yara_app.config import MessageSelector
from yara_app.project_adapter import ProjectAdapter
from yara_app.ttbot.models import ControlStore


def test_message_pool_has_many_items(tmp_path, monkeypatch):
    pool = tmp_path / 'message_pool.txt'
    monkeypatch.setattr('yara_app.ttbot.models.MESSAGE_POOL_FILE', pool)
    messages = [f'Тест {i}' for i in range(150)]
    pool.write_text('\n'.join([*messages, '', '# comment', messages[0]]), encoding='utf-8')
    assert ControlStore().load_messages() == messages


def test_message_selector_cycles_without_loss():
    selector = MessageSelector(['a', 'b', 'c'])
    seen = {selector.next(), selector.next(), selector.next()}
    assert seen == {'a', 'b', 'c'}


def test_message_selector_avoids_immediate_repeat_after_refill(monkeypatch):
    monkeypatch.setattr('random.shuffle', lambda items: None)
    selector = MessageSelector(['a', 'b'])
    first_cycle = [selector.next(), selector.next()]
    second_cycle_first = selector.next()
    assert first_cycle == ['a', 'b']
    assert second_cycle_first == 'a'
    assert second_cycle_first != first_cycle[-1]


def test_simultaneous_drafts_and_save_keep_all_backups(tmp_path, monkeypatch):
    pool = ProjectAdapter(tmp_path)
    pool.message_pool_path.write_text('old\n', encoding='utf8')
    revision = pool.get_message_pool_snapshot()['revision']
    folder = tmp_path / 'backups/message_pool'
    drafts = [f'draft {i}' for i in range(5)]
    start = threading.Barrier(len(drafts) + 1, timeout=5)
    original = time.strftime
    monkeypatch.setattr(time, 'strftime', lambda fmt, *args: '20261220_121314' if fmt == '%Y%m%d_%H%M%S'
                        else original(fmt, *args))
    lstat = Path.lstat

    def competing_lookup(path):
        try:
            return lstat(path)
        except FileNotFoundError:
            if path.parent == folder and path.suffix == '.txt':
                time.sleep(0.02)  # Slow directory lookup while several requests need the same name.
            raise

    def write(draft):
        adapter = ProjectAdapter(tmp_path)
        start.wait()
        if draft is None:
            adapter.save_message_pool_text_raw('new', expected_revision=revision, backup=True)
        else:
            adapter.create_message_pool_backup(draft)

    monkeypatch.setattr(Path, 'lstat', competing_lookup)
    with ThreadPoolExecutor(max_workers=start.parties) as executor:
        list(executor.map(write, [*drafts, None]))
    assert sorted(p.read_text('utf8') for p in folder.glob('*.txt')) == sorted([*drafts, 'old\n'])
    assert pool.get_message_pool_text() == 'new\n'


def test_backup_failure_keeps_original_and_leaves_no_partial_file(tmp_path, monkeypatch):
    adapter = ProjectAdapter(tmp_path)
    adapter.ensure_runtime_files()
    adapter.message_pool_path.write_text('original\n', encoding='utf8')

    def disk_full(_):
        raise OSError('disk full')

    monkeypatch.setattr(os, 'fsync', disk_full)
    with pytest.raises(OSError, match='disk full'):
        adapter.save_message_pool_text_raw('new', backup=True)
    assert adapter.get_message_pool_text() == 'original\n'
    assert not list((tmp_path / 'backups/message_pool').iterdir())


def test_initialization_and_editor_save_do_not_reset_the_pool(tmp_path, monkeypatch):
    setup = ProjectAdapter(tmp_path)
    editor = ProjectAdapter(tmp_path)
    revision = editor.get_message_pool_snapshot()['revision']
    creating = threading.Event()
    saving = threading.Event()
    atomic_write = project_adapter.atomic_write_text
    writes = []

    def hold_initialization(path, text, **kwargs):
        if path == setup.message_pool_path:
            writes.append(text)
            if text == setup.DEFAULT_MESSAGE_POOL:
                creating.set()
                assert saving.wait(timeout=5)
        atomic_write(path, text, **kwargs)

    monkeypatch.setattr(project_adapter, 'atomic_write_text', hold_initialization)
    monkeypatch.setattr('yara_app.profile_management.atomic_write_text', hold_initialization)
    with ThreadPoolExecutor(max_workers=1) as executor:
        initializing = executor.submit(setup.ensure_runtime_files)
        assert creating.wait(timeout=5)
        saving.set()
        editor.save_message_pool_text_raw('edited', expected_revision=revision, backup=True)
        initializing.result(timeout=5)
    assert writes == [setup.DEFAULT_MESSAGE_POOL, 'edited\n']
    assert editor.get_message_pool_text() == 'edited\n'
    backup, = (tmp_path / 'backups/message_pool').glob('*.txt')
    assert backup.read_text('utf8') == setup.DEFAULT_MESSAGE_POOL


def test_busy_backup_retries_before_replacing_shared_text(tmp_path, monkeypatch):
    adapter = ProjectAdapter(tmp_path)
    adapter.message_pool_path.write_text('before\n', encoding='utf8')
    folder = tmp_path / 'backups/message_pool'
    replace = os.replace
    attempts = []

    def busy_once(src, dst):
        if Path(dst).parent == folder:
            attempts.append(Path(dst))
            assert not Path(dst).exists()
            assert adapter.get_message_pool_snapshot()['text'] == 'before\n'
            if len(attempts) == 1:
                raise PermissionError('busy')
        return replace(src, dst)

    monkeypatch.setattr(os, 'replace', busy_once)
    saved = adapter.save_message_pool_text_raw('after', backup=True)
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert attempts[0].read_text('utf8') == 'before\n'
    assert adapter.get_message_pool_snapshot()['revision'] == saved['revision']


def test_only_a_missing_pool_uses_the_default_text(tmp_path, monkeypatch):
    adapter = ProjectAdapter(tmp_path)
    assert adapter.get_message_pool_snapshot()['text'] == adapter.DEFAULT_MESSAGE_POOL
    adapter.message_pool_path.write_text('original\n', encoding='utf8')
    exists, read = Path.exists, Path.read_text

    def denied(path, *args, **kwargs):
        if path == adapter.message_pool_path:
            raise PermissionError('busy')
        return read(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, 'exists', lambda path: path != adapter.message_pool_path and exists(path))
        patch.setattr(Path, 'read_text', denied)
        patch.setattr(time, 'sleep', lambda _: None)
        with pytest.raises(PermissionError):
            adapter.get_message_pool_snapshot()
        with pytest.raises(PermissionError):
            adapter.save_message_pool_text_raw('new', backup=True)
    assert adapter.get_message_pool_text() == 'original\n'


def test_classic_line_endings_round_trip_and_keep_revision(tmp_path):
    pool = ProjectAdapter(tmp_path)
    saved = pool.save_message_pool_text_raw('\ufeff# header\rПривет\rПривет\r\rМир')
    current = pool.get_message_pool_snapshot()
    assert current['text'] == '# header\nПривет\nПривет\n\nМир\n'
    assert current['stats']['sample'] == ['Привет', 'Мир']
    assert current['stats']['duplicates'] == 1
    assert saved['revision'] == current['revision']
    pool.save_message_pool_text_raw('Новый текст', expected_revision=saved['revision'])
    assert pool.get_message_pool_text() == 'Новый текст\n'


def test_normalization_and_stats_use_the_same_message_boundaries(tmp_path):
    from yara_app.profile_settings import message_pool_stats, shared_message_lines

    raw = '\ufeff# header\rhello\u2028hello\r# note\n\nworld'
    normalized = ProjectAdapter(tmp_path).normalize_message_pool_text(raw)
    assert normalized == '# header\nhello\n# note\nworld\n'
    assert shared_message_lines(raw) == shared_message_lines(normalized) == ['hello', 'world']
    stats = message_pool_stats(raw)
    assert (stats['raw_lines'], stats['comment_lines'], stats['blank_lines'], stats['duplicates']) == (6, 2, 1, 1)
