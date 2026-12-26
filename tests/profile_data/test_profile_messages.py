from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from yara_app.fileio import read_json
from yara_app.project_adapter import ProjectAdapter
from yara_app.ttbot import models


@pytest.fixture
def adapter(tmp_path):
    adapter = ProjectAdapter(tmp_path)
    adapter.ensure_runtime_files()
    adapter.profiles_path.write_text(json.dumps({'alpha': [{'name': 'alice'}],
        'beta': {'targets': [{'name': 'bob'}], 'future_setting': 42}}))
    adapter.message_pool_path.write_text('Shared one\nShared two\n', encoding='utf-8')
    return adapter


def test_utf8_signature_does_not_turn_first_comment_into_a_message(adapter, monkeypatch):
    adapter.message_pool_path.write_text('# Note\nHello\nHello\n', encoding='utf-8-sig')
    monkeypatch.setattr(models, 'PROFILES_FILE', adapter.profiles_path)
    monkeypatch.setattr(models, 'MESSAGE_POOL_FILE', adapter.message_pool_path)
    store = object.__new__(models.ControlStore)
    assert store.load_messages('alpha') == ['Hello']
    assert adapter.get_profile_messages('alpha')['text'] == 'Hello'
    assert adapter.get_message_pool_stats()['count'] == 1
    snapshot = adapter.get_message_pool_snapshot()
    assert snapshot['stats']['comment_lines'] == 1
    assert snapshot['text'].startswith('# Note')


def test_profile_text_reaches_worker_without_changing_other_profiles(adapter, monkeypatch):
    original_pool = adapter.message_pool_path.read_bytes()
    beta = read_json(adapter.profiles_path)['beta']
    current = adapter.get_profile_messages('alpha')
    monkeypatch.setattr(adapter, 'get_profile_worker_status', lambda key: SimpleNamespace(running=False))
    with patch.object(adapter, '_read_json', wraps=adapter._read_json) as reads:
        adapter.save_profile_messages('alpha', 'Personal\nPersonal\nSecond', expected_revision=current['revision'])
    assert sum(call.args[0] == adapter.profiles_path for call in reads.call_args_list) == 1
    assert adapter.get_profile_messages('alpha')['text'] == 'Personal\nSecond'
    assert adapter.get_profile_messages('beta')['text'] == 'Shared one\nShared two'
    assert adapter.message_pool_path.read_bytes() == original_pool
    assert read_json(adapter.profiles_path)['beta'] == beta
    monkeypatch.setattr(models, 'PROFILES_FILE', adapter.profiles_path)
    monkeypatch.setattr(models, 'MESSAGE_POOL_FILE', adapter.message_pool_path)
    store = object.__new__(models.ControlStore)
    assert store.load_messages('alpha') == ['Personal', 'Second']
    assert store.load_messages('beta') == ['Shared one', 'Shared two']
    assert store.load_profiles()['alpha'] == [{'name': 'alice'}]


def test_stale_edit_cannot_overwrite_new_text_and_restore_shared_is_explicit(adapter):
    old = adapter.get_profile_messages('beta')['revision']
    fresh = adapter.save_profile_messages('beta', 'New text', expected_revision=old)
    with pytest.raises(ValueError, match='уже изменены'):
        adapter.save_profile_messages('beta', 'Stale text', expected_revision=old)
    adapter.save_profile_messages('beta', use_shared=True, expected_revision=fresh['revision'])
    assert adapter.get_profile_messages('beta')['source'] == 'shared'
    assert read_json(adapter.profiles_path)['beta']['future_setting'] == 42


def test_running_profile_cannot_be_edited(adapter, monkeypatch):
    original = adapter.profiles_path.read_bytes()
    monkeypatch.setattr(adapter, 'get_profile_worker_status', lambda key: SimpleNamespace(running=True))
    with pytest.raises(RuntimeError):
        adapter.save_profile_messages('alpha', 'Changed')
    assert adapter.profiles_path.read_bytes() == original


def test_remove_checks_exact_recipient_and_preserves_history(adapter):
    history = adapter._bot_profile_root('alpha') / 'artifacts/run_history.jsonl'
    history.parent.mkdir(parents=True, exist_ok=True)
    history.write_text('{"event":"run_finished"}\n')
    with pytest.raises(ValueError, match='уже изменён'):
        adapter.remove_target('alpha', 0, expected_name='wrong')
    adapter.remove_target('alpha', 0, expected_name='alice')
    assert read_json(adapter.profiles_path)['alpha']['targets'] == []
    assert history.read_text() == '{"event":"run_finished"}\n'


def test_profile_message_change_cancels_only_its_waiting_job(adapter):
    queue = adapter.worker_queue()
    profiles = {p.key: p for p in adapter.get_profiles()}
    queue.enqueue_locked(profiles['alpha'])
    queue.enqueue_locked(profiles['beta'])
    adapter.save_profile_messages('alpha', 'Different text')
    assert [job['profile'] for job in queue.read()['waiting']] == ['beta']


@pytest.mark.parametrize('personal', [True, False])
def test_no_change_keeps_queued_profile_and_avoids_rewrite(adapter, personal):
    if personal:
        adapter.save_profile_messages('alpha', 'Hello')
    before = adapter.get_profile_messages('alpha')
    queue = adapter.worker_queue()
    queue.enqueue_locked(next(p for p in adapter.get_profiles() if p.key == 'alpha'))
    saved = [(path, path.stat().st_mtime_ns, path.read_bytes()) for path in (queue.path, adapter.profiles_path)]
    result = adapter.save_profile_messages('alpha', ' Hello \nHello\n# comment', use_shared=not personal,
                                           expected_revision=before['revision'])
    assert result == {**before, 'cancelled_jobs': 0}
    assert [job['profile'] for job in queue.read()['waiting']] == ['alpha']
    for path, stamp, content in saved:
        assert path.stat().st_mtime_ns == stamp and path.read_bytes() == content


def test_changing_text_without_any_jobs_does_not_create_queue_file(adapter):
    path = adapter.worker_queue().path
    assert not path.exists()
    adapter.save_profile_messages('beta', 'Changed')
    assert not path.exists()


def test_personal_profile_ignores_locked_shared_messages_in_worker_and_editor(adapter, monkeypatch):
    adapter.save_profile_messages('alpha', 'My text')
    monkeypatch.setattr(models, 'PROFILES_FILE', adapter.profiles_path)
    monkeypatch.setattr(models, 'MESSAGE_POOL_FILE', adapter.message_pool_path)

    def inaccessible(*_):
        raise PermissionError('occupied')

    monkeypatch.setattr(adapter, 'get_message_pool_text', inaccessible)
    monkeypatch.setattr(models, 'read_text', inaccessible)
    assert adapter.get_profile_messages('alpha')['text'] == 'My text'
    store = object.__new__(models.ControlStore)
    assert store.load_messages('alpha') == ['My text']
    with pytest.raises(PermissionError):
        store.load_messages('beta')
    with pytest.raises(PermissionError):
        adapter.get_profile_messages('beta')
    previous = adapter.profiles_path.read_bytes()
    with pytest.raises(PermissionError):
        adapter.save_profile_messages('alpha', use_shared=True)
    assert adapter.profiles_path.read_bytes() == previous


@pytest.mark.parametrize('file', ['PROFILES_FILE', 'CONTROL_STATE_FILE', 'MESSAGE_POOL_FILE'])
def test_worker_start_cannot_replace_inaccessible_local_files(adapter, monkeypatch, file):
    from pathlib import Path

    monkeypatch.setattr(models, 'CONTROL_DIR', adapter.control_dir)
    monkeypatch.setattr(models, 'PROFILES_FILE', adapter.profiles_path)
    monkeypatch.setattr(models, 'CONTROL_STATE_FILE', adapter.control_state_path)
    monkeypatch.setattr(models, 'MESSAGE_POOL_FILE', adapter.message_pool_path)
    path = getattr(models, file)
    original = b'private original'
    path.write_bytes(original)
    old_stat, old_exists, old_lstat = Path.stat, Path.exists, Path.lstat

    def occupied(p, *args, **kwargs):
        if p == path:
            raise PermissionError('busy')
        return old_stat(p, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, 'stat', occupied)
        patch.setattr(Path, 'exists', lambda p: False if p == path else old_exists(p))
        patch.setattr(Path, 'lstat', lambda p: occupied(p) if p == path else old_lstat(p))
        with pytest.raises(PermissionError):
            models.ControlStore()
    assert path.read_bytes() == original


@pytest.mark.parametrize('shared', ['', '  \n # Notes\n\n', '\ufeff# Just a comment'])
def test_empty_shared_set_never_replaces_personal_messages_or_cancels_job(adapter, shared):
    personal = adapter.save_profile_messages('alpha', 'Keep me')
    adapter.message_pool_path.write_text(shared, encoding='utf8')
    queue = adapter.worker_queue()
    queue.enqueue_locked(next(p for p in adapter.get_profiles() if p.key == 'alpha'))
    before = [path.read_bytes() for path in (queue.path, adapter.profiles_path)]
    with pytest.raises(ValueError, match='общем наборе'):
        adapter.save_profile_messages('alpha', use_shared=True, expected_revision=personal['revision'])
    assert before == [path.read_bytes() for path in (queue.path, adapter.profiles_path)]


def test_switch_to_shared_rechecks_both_texts_before_writing(adapter):
    personal = adapter.save_profile_messages('alpha', 'Keep me')
    shared = adapter.get_message_pool_snapshot()
    adapter.save_message_pool_text_raw('Replacement')
    with pytest.raises(ValueError, match='Общий набор изменился'):
        adapter.save_profile_messages('alpha', use_shared=True, expected_revision=personal['revision'],
                                      expected_shared_revision=shared['revision'])
    assert adapter.get_profile_messages('alpha') == {k: v for k, v in personal.items() if k != 'cancelled_jobs'}
    result = adapter.save_profile_messages('alpha', use_shared=True, expected_revision=personal['revision'],
                                           expected_shared_revision=adapter.get_message_pool_snapshot()['revision'])
    assert result['text'] == 'Replacement' and result['source'] == 'shared'


@pytest.mark.parametrize('versioned', [False, True])
def test_unchanged_shared_save_preserves_timestamp_and_avoids_backup(adapter, versioned):
    snapshot = adapter.get_message_pool_snapshot()
    before = adapter.message_pool_path.stat().st_mtime_ns
    options = {'expected_revision': snapshot['revision'], 'backup': True} if versioned else {}
    with patch('yara_app.profile_management.atomic_write_text') as write:
        result = adapter.save_message_pool_text_raw(snapshot['text'].rstrip('\n'), **options)
    write.assert_not_called()
    assert result['revision'] == snapshot['revision']
    assert adapter.message_pool_path.stat().st_mtime_ns == before
    assert not list((adapter.base_dir / 'backups/message_pool').glob('*.txt'))


@pytest.mark.parametrize('operation', ['personal', 'shared', 'remove'])
def test_queue_write_failure_marks_saved_profile_and_blocks_stale_job(adapter, monkeypatch, operation):
    if operation == 'shared':
        adapter.save_profile_messages('alpha', 'Old personal')
    queue = adapter.worker_queue()
    queue.enqueue_locked(next(p for p in adapter.get_profiles() if p.key == 'alpha'))
    old = queue.read()['waiting'][0]

    def locked(*_):
        raise PermissionError('private-path')

    monkeypatch.setattr(type(queue), 'save', locked)
    if operation == 'remove':
        result = adapter.remove_target('alpha', 0, expected_name='alice')
        assert result['removed'] and not read_json(adapter.profiles_path)['alpha']['targets']
    else:
        result = adapter.save_profile_messages('alpha', 'Updated', use_shared=operation == 'shared')
        assert adapter.get_profile_messages('alpha')['source'] == operation
    assert result['queue_update_failed'] and 'cancelled_jobs' not in result
    assert 'private-path' not in str(result)
    assert queue.read()['waiting'] == [old]
    with pytest.raises(ValueError, match='Текст|получателя'):
        queue._validate(old)
