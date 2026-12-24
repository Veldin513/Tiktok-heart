"""A new display name must not let an uncertain attempt run twice."""
from __future__ import annotations

import json
import time

import pytest

from yara_app import tiktok_checker as worker
from yara_app.project_adapter import ProjectAdapter, WorkerStatus
from yara_app.ttbot.models import safe_name_key


@pytest.fixture
def app(tmp_path, monkeypatch):
    adapter = ProjectAdapter(tmp_path)
    adapter.ensure_runtime_files()
    adapter._write_json(adapter.profiles_path, {'alpha': [], 'beta': []})
    monkeypatch.setattr(adapter, 'get_worker_status', lambda: WorkerStatus(running=False, pid=None))
    return adapter


@pytest.mark.parametrize('replace', [False, True])
@pytest.mark.parametrize('mode', ['unknown', 'reviewed', 'cooldown'])
def test_new_name_preserves_same_handle_protection(app, replace, mode, monkeypatch):
    first = app.add_target('alpha', 'Старое имя', '@Alice')
    root = app._get_profile_state_dir('alpha')
    root.mkdir(exist_ok=True, parents=True)
    key = safe_name_key(first['name'])
    guard = root / 'target_send_guards' / (key + '.json')
    if mode == 'cooldown':
        (root / f'last_send_{key}.txt').write_text(str(time.time()))
    else:
        guard.parent.mkdir(exist_ok=True)
        guard.write_text(json.dumps({'status': 'unconfirmed'}))
        if mode == 'reviewed':
            revision = app.get_target_state(first['name'], 'alpha')['guard_revision']
            app.confirm_visible_message(first['name'], 'alpha', revision)
    old = app.get_target_state(first['name'], 'alpha')
    if replace:
        app.update_target_recipient('alpha', 0, '@other', expected_name=first['name'], expected_url=first['url'])
    else:
        app.remove_target('alpha', 0, expected_name=first['name'], expected_url=first['url'])
    other = app.add_target('beta', 'Новое имя', '@alice')
    assert app.get_target_state(other['name'], 'beta')['ready']
    second = app.add_target('alpha', 'Новое имя', '@alice')
    state = app.get_target_state(second['name'], 'alpha')
    assert not state['ready']
    monkeypatch.setattr(worker, 'TARGET_GUARD_DIR', root / 'target_send_guards')
    monkeypatch.setattr(worker, 'store', worker.StateStore(root, cooldown_hours=12))
    monkeypatch.setattr(worker, '_append_run_history', lambda *_a, **_kw: None)
    monkeypatch.delenv('WORKER_FORCE_SEND_ON_BOOT', raising=False)
    monkeypatch.setattr(worker.sys, 'argv', ['worker.py', 'alpha'])
    target = worker.Target(second['name'], second['url'])
    assert not worker.ready_targets_for_run([target], worker.RunSummary('alpha', 1))
    worker.sys.argv.append('--startup-cooldown')
    if mode == 'cooldown':
        assert state['last_send_at'] == old['last_send_at']
        assert worker.ready_targets_for_run([target], worker.RunSummary('alpha', 1)) == [target]
    else:
        assert not worker.ready_targets_for_run([target], worker.RunSummary('alpha', 1))
        assert not worker.acquire_target_send_guard(target.name)[0]
    assert state['delivery_unconfirmed'] == (mode == 'unknown')
    assert state['reviewed_pause'] == (mode == 'reviewed')
    if mode == 'unknown':
        with pytest.raises(ValueError):
            app.reset_target_cooldown(second['name'], 'alpha', reviewed_guard=old['guard_revision'])
        app.reset_target_cooldown(second['name'], 'alpha', reviewed_guard=state['guard_revision'])
        assert app.get_target_state(second['name'], 'alpha')['ready']
    else:
        assert state['next_send_at'] == pytest.approx(old['next_send_at'], abs=1, rel=0)


def test_corrupt_hold_blocks_only_the_same_account(app):
    target = app.add_target('alpha', 'Старое имя', '@Alice')
    app.remove_target('alpha', 0, expected_name=target['name'], expected_url=target['url'])
    path = app._recipient_hold_path('alpha', target)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{')
    app.add_target('alpha', 'Другой', '@other')
    app.update_target_recipient('alpha', 0, '@alice', expected_name='Другой',
                                expected_url='https://www.tiktok.com/@other')
    assert app.get_target_state('alice', 'alpha')['delivery_unconfirmed']
    app.add_target('alpha', 'Другой', '@other')
    assert app.get_target_state('Другой', 'alpha')['ready']


def test_storage_failure_leaves_original_recipient_and_guard_in_place(app, monkeypatch):
    first = app.add_target('alpha', 'Alice', '@alice')
    guard = app._get_profile_state_dir('alpha') / 'target_send_guards' / (safe_name_key('Alice') + '.json')
    guard.parent.mkdir(parents=True, exist_ok=True)
    guard.write_text('{"status":"unconfirmed"}')
    before = app.profiles_path.read_bytes()
    def fail(*_args):
        raise OSError('disk full')
    monkeypatch.setattr('yara_app.profile_management.atomic_write_text', fail)
    with pytest.raises(OSError):
        app.remove_target('alpha', 0, expected_name='Alice', expected_url=first['url'])
    assert app.profiles_path.read_bytes() == before and guard.exists()


def test_verified_send_keeps_short_guard_even_after_reset_and_new_alias(app, monkeypatch):
    first = app.add_target('alpha', 'Старое имя', '@alice')
    root = app._get_profile_state_dir('alpha')
    guard = root / 'target_send_guards' / (safe_name_key(first['name']) + '.json')
    guard.parent.mkdir(parents=True, exist_ok=True)
    sent = time.time() - 3
    guard.write_text(json.dumps({'status': 'sent', 'sent_at': sent}))
    app.remove_target('alpha', 0, expected_name=first['name'], expected_url=first['url'])
    app.add_target('alpha', 'Alice', '@alice')
    assert not app.get_target_state('Alice', 'alpha')['ready']
    monkeypatch.setattr(worker, 'TARGET_GUARD_DIR', guard.parent)
    ok, detail = worker.acquire_target_send_guard('Alice')
    assert not ok and detail['reason'] == 'recent_guard'
    assert detail['age_seconds'] >= 3
