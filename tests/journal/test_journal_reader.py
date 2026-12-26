"""Use disposable files and deterministic changes between journal page reads."""
import os
from contextlib import contextmanager
from pathlib import Path

import pytest

from yara_app import journal_reader
from yara_app.journal_watch import revision_for


@pytest.fixture
def opened_pages(monkeypatch):
    seen = []
    original = journal_reader.journal_page

    def tracked(path, *args, **kwargs):
        seen.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(journal_reader, 'journal_page', tracked)
    return seen


def test_common_source_never_opens_profile_settings(journal, monkeypatch):
    adapter, read = journal
    monkeypatch.setattr(adapter, '_read_json', lambda *_: pytest.fail('unexpected settings read'))
    assert read('name=worker_queue')['name'] == 'worker_queue'


def test_current_detail_pages_skip_summary_and_refresh_after_append(journal, opened_pages):
    adapter, read = journal
    files = adapter.log_files('alpha')
    detail = files['worker_stdout']
    stamp = '20.12.2026 10:11:12 [INFO] '
    rows = [stamp + f'[phase:target_open_chat] finish 19.3ms ok=True target=demo{i} method=list run=1234abcd'
            for i in range(80)]
    rows.append(stamp + '#1234abcd · Готово адресатов · 80')
    detail.write_text('\n'.join(rows) + '\n', encoding='utf8')
    files['log'].write_text(stamp + 'Текст сводки', encoding='utf8')
    query = 'name=worker_stdout&profile_key=alpha&include_filters=1&lines=40'
    head = read(query)
    previous = read(query + '&before=' + head['older'])
    assert [row['text'] for row in previous['raw_lines'] + head['raw_lines']] == rows[-80:]
    with detail.open('a', encoding='utf8') as stream:
        stream.write(stamp + '#1234abcd · Новый этап\n')
    refreshed = read(query)
    assert refreshed['revision'] != head['revision'] and refreshed['lines'][-1]['text'].endswith('Новый этап')
    assert opened_pages == [detail] * 3


def test_legacy_mirrors_reuse_the_same_page_without_hiding_an_extra_event(journal, opened_pages):
    adapter, read = journal
    files = adapter.log_files('alpha')
    summary, detail = files['log'], files['worker_stdout']
    line = '20.12.2026 10:11:12 [INFO] Проверяем чат\n'
    summary.write_text(line, encoding='utf8')
    os.utime(summary, (100, 100))
    detail.write_text(line, encoding='utf8')
    query = 'name=log&profile_key=alpha&newest=1'
    result = read(query)
    assert result['name'] == 'log' and result['revision'] == revision_for(summary)
    assert not result['alternate'] and opened_pages == [summary, detail]
    detail.write_text(line * 2, encoding='utf8')
    result = read(query)
    assert result['name'] == 'worker_stdout' and result['revision'] == revision_for(detail)
    assert [row.get('mirrored', False) for row in result['lines']] == [False, True]
    assert opened_pages == [summary, detail] * 2


@pytest.mark.parametrize('replacement', [b'old\nkept\n', b'old\nkept\nnew\n', b'old\nkept\nnew\nextra\n'])
def test_rewrite_of_only_the_displayed_tail_resets_older_cursor(tmp_path, replacement):
    path = tmp_path / 'events.log'
    path.write_bytes(b'old\nkept\nend\n')
    head = journal_reader.journal_page(path, 1)
    assert head.lines == ['end'] and head.older
    path.write_bytes(replacement)
    updated = journal_reader.journal_page(path, 1, head.older)
    assert updated.reset
    assert updated.lines == [replacement.decode().splitlines()[-1]]


def test_deeper_cursor_is_bound_to_the_initial_tail_but_accepts_appends(tmp_path):
    path = tmp_path / 'events.log'
    data = b'first\nsecond\n' + b'x' * 300 + b'\nlast\n'
    path.write_bytes(data)
    head = journal_reader.journal_page(path, 1)
    with path.open('ab') as stream:
        stream.write(b'append\n')
    middle = journal_reader.journal_page(path, 1, head.older)
    assert not middle.reset and middle.lines == ['x' * 300]
    path.write_bytes(data.replace(b'last', b'next') + b'append\n')
    updated = journal_reader.journal_page(path, 1, middle.older)
    assert updated.reset and updated.lines == ['append']


def test_same_size_rewrite_outside_cursor_samples_starts_a_new_page(tmp_path):
    path = tmp_path / 'events.log'
    data = b'first\n' + b'x' * 400 + b'old' + b'x' * 400 + b'\n'
    path.write_bytes(data)
    head = journal_reader.journal_page(path, 1)
    path.write_bytes(data.replace(b'old', b'new'))
    os.utime(path, (head.modified_at + 10, head.modified_at + 10))
    changed = journal_reader.journal_page(path, 1, head.older)
    assert changed.reset and 'new' in changed.lines[0]


@pytest.mark.parametrize('scroll', [False, True])
def test_rotation_during_page_read_reopens_current_file(tmp_path, monkeypatch, scroll):
    path = tmp_path / 'events.log'
    path.write_bytes(b'old\nkept\nend\n')
    before = journal_reader.journal_page(path, 1).older if scroll else ''
    replacement = tmp_path / 'replacement.log'
    replacement.write_bytes(b'new\n')
    original = Path.open

    @contextmanager
    def rotate_after_read(source, *args, **kwargs):
        with original(source, *args, **kwargs) as stream:
            yield stream
        if source == path and replacement.exists():
            replacement.replace(path)

    monkeypatch.setattr(Path, 'open', rotate_after_read)
    page = journal_reader.journal_page(path, 1, before)
    assert page.lines == ['new'] and not page.older
    assert page.reset is scroll


@pytest.mark.parametrize('scroll', [False, True])
def test_clear_during_read_reopens_the_latest_page_once(tmp_path, monkeypatch, scroll):
    path = tmp_path / 'events.log'
    path.write_bytes(b'old\nkept\nend\n')
    before = journal_reader.journal_page(path, 1).older if scroll else ''
    original = journal_reader.os.fstat
    reads = []

    def clear_after_stat(fd):
        stat = original(fd)
        if not reads:
            path.write_bytes(b'new\n')
        reads.append(stat.st_size)
        return stat

    monkeypatch.setattr(journal_reader.os, 'fstat', clear_after_stat)
    page = journal_reader.journal_page(path, 1, before)
    assert page.lines == ['new'] and not page.older
    assert page.reset is scroll
    assert reads == [13, 4]


@pytest.mark.parametrize('prefix', ['2026-12-20 07:15:03 [INFO] ', '20.12.2026 07:15:03 [INFO] ', ''])
def test_page_preserves_timestamps_and_masks_the_entire_message(tmp_path, prefix):
    path = tmp_path / 'events.log'
    rows = [prefix + message for message in (
        'Попытка 1', 'password: private text', 'sid_guard=private', '123456:private' + 'x' * 24,
        '08:05:02 token=private', 'Завершено',
    )]
    path.write_bytes(('\ufeff' + '\r\n\ufeff'.join(rows) + '\r\n').encode())
    page = journal_reader.journal_page(path, 10)
    assert page.lines == [journal_reader.redact_secrets(row) for row in rows]
    assert 'private' not in '\n'.join(page.lines)
