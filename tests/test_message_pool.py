from yara_app.config import MessageSelector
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
