import json
from pathlib import Path

import pytest

from yara_app.project_adapter import ProjectAdapter
from yara_app.ttbot import models
from yara_app.ttbot.models import ControlStore, StateStore


def test_state_store_roundtrip(tmp_path: Path):
    store = StateStore(tmp_path, cooldown_hours=12)
    target = 'бµ‰Кі.бµђвЃ±вЃїбµ‰'
    assert store.get_cooldown_status(target).allowed is True
    store.mark_sent_now(target)
    assert store.get_cooldown_status(target).allowed is False
    streak = store.update_streak_stats(target)
    assert streak.current_count >= 1


def test_same_day_does_not_replace_an_unchanged_counter(tmp_path, monkeypatch):
    store = StateStore(tmp_path, cooldown_hours=12)
    assert store.update_streak_stats('alice').is_new_day
    monkeypatch.setattr(models, 'atomic_write_text', lambda *_: pytest.fail('redundant write'))
    repeat = store.update_streak_stats('alice')
    assert repeat.current_count == 1 and not repeat.is_new_day


@pytest.mark.parametrize('masked', [True, False])
def test_unreadable_counter_never_falls_back_to_old_data_or_gets_overwritten(tmp_path, monkeypatch, masked):
    adapter = ProjectAdapter(tmp_path)
    store = StateStore(adapter._get_profile_state_dir('alpha'), cooldown_hours=12)
    _, current, _, old = store.get_target_files('alice')
    current.write_text('321|2025-03-10')
    old.write_text('3|2025-02-01')
    read = Path.read_text
    exists = Path.exists

    def denied(path, *args, **kwargs):
        if path == current:
            raise PermissionError('synthetic file in use')
        return read(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'read_text', denied)
    monkeypatch.setattr(Path, 'exists', lambda path: False if masked and path == current else exists(path))
    assert adapter.get_target_state('alice', 'alpha')['streak_count'] is None
    assert store.get_streak_count('alice') is None
    with pytest.raises(PermissionError):
        store.update_streak_stats('alice')
    with pytest.raises(PermissionError):
        adapter.set_target_streak('alice', 7, 'alpha')
    assert read(current) == '321|2025-03-10' and read(old) == '3|2025-02-01'


def test_invalid_counter_stays_unknown_until_manually_corrected(tmp_path):
    adapter = ProjectAdapter(tmp_path)
    store = StateStore(adapter._get_profile_state_dir('alpha'), cooldown_hours=12)
    _, current, _, old = store.get_target_files('alice')
    current.write_text('bad|2025-03-10')
    old.write_text('4|2024-12-01')
    assert adapter.get_target_state('alice', 'alpha')['streak_count'] is None
    assert store.get_streak_count('alice') is None
    with pytest.raises(ValueError):
        store.update_streak_stats('alice')
    assert current.read_text() == 'bad|2025-03-10'
    adapter.set_target_streak('alice', 18, 'alpha')
    assert current.read_text() == '18|2025-03-10'
    assert store.get_streak_count('alice') == 18


@pytest.fixture
def worker_adapter(tmp_path, monkeypatch):
    adapter = ProjectAdapter(tmp_path)
    monkeypatch.setattr(models, 'CONTROL_DIR', adapter.control_dir)
    monkeypatch.setattr(models, 'MESSAGE_POOL_FILE', adapter.message_pool_path)
    monkeypatch.setattr(models, 'CONTROL_STATE_FILE', adapter.control_state_path)
    monkeypatch.setattr(models, 'PROFILES_FILE', adapter.profiles_path)
    return adapter


def test_store_seeds_and_loads_messages(worker_adapter):
    messages = ControlStore().load_messages()
    assert isinstance(messages, list)
    assert len(messages) >= 20


@pytest.mark.parametrize('legacy', [False, True])
@pytest.mark.parametrize('targets', [[], [{'name': 'active'}]])
def test_archive_is_not_a_fallback_after_settings_loss(worker_adapter, legacy, targets):
    adapter = worker_adapter
    records = {'default': {'archived': True, 'enabled': True, 'targets': [{'name': 'hidden'}]},
               'next': {'targets': targets}}
    if legacy:
        records = [dict(record, key=key) for key, record in records.items()]
    adapter.profiles_path.write_text(json.dumps(records))
    assert adapter._read_active_profile_name_quick() == adapter._active_profile_name() == 'next'
    assert adapter.get_control_state()['paused'] == bool(targets)
    adapter.control_state_path.unlink()
    store = ControlStore()
    assert store.load_state().active_profile == 'next'
    assert store.load_state().paused == bool(targets)
    assert store.load_profiles() == {'next': targets}
    with pytest.raises(ValueError):
        store.ensure_profile('default')
    with pytest.raises(ValueError):
        store.load_messages('default')


def test_direct_worker_never_adds_example_or_sends_after_settings_loss(worker_adapter):
    store = ControlStore()
    assert not any(store.load_profiles().values())
    assert not store.load_state().paused
    models.PROFILES_FILE.write_text('{"alpha":[{"name":"friend"}]}')
    models.CONTROL_STATE_FILE.unlink()
    restored = ControlStore().load_state()
    assert restored.paused and restored.dry_run
