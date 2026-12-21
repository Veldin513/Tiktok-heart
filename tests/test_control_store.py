
from yara_app.ttbot.models import ControlStore


def test_store_seeds_and_loads_messages(tmp_path, monkeypatch):
    monkeypatch.setattr('yara_app.ttbot.models.MESSAGE_POOL_FILE', tmp_path / 'message_pool.txt')
    store = ControlStore()
    messages = store.load_messages()
    assert isinstance(messages, list)
    assert len(messages) >= 20


def test_direct_worker_never_adds_example_or_sends_after_settings_loss(tmp_path, monkeypatch):
    from yara_app.ttbot import models

    for key, name in [('CONTROL_DIR', ''), ('MESSAGE_POOL_FILE', 'messages.txt'),
                      ('CONTROL_STATE_FILE', 'control_state.json'), ('PROFILES_FILE', 'profiles.json')]:
        monkeypatch.setattr(models, key, tmp_path / name)
    store = ControlStore()
    assert not any(store.load_profiles().values())
    assert not store.load_state().paused
    models.PROFILES_FILE.write_text('{"alpha":[{"name":"friend"}]}')
    models.CONTROL_STATE_FILE.unlink()
    restored = ControlStore().load_state()
    assert restored.paused and restored.dry_run
