
from yara_app.ttbot.models import ControlStore


def test_store_seeds_and_loads_messages(tmp_path, monkeypatch):
    monkeypatch.setattr('yara_app.ttbot.models.MESSAGE_POOL_FILE', tmp_path / 'message_pool.txt')
    store = ControlStore()
    messages = store.load_messages()
    assert isinstance(messages, list)
    assert len(messages) >= 20
