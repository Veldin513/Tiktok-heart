from __future__ import annotations

import json
import os
import urllib.error
from pathlib import Path

import pytest

from yara_app.project_adapter import ProjectAdapter
from yara_app.telegram_control_bot import TelegramControlBot


def write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def setup_project(tmp_path: Path) -> ProjectAdapter:
    (tmp_path / 'tiktok_checker.py').write_text('print("ok")\n', encoding='utf-8')
    (tmp_path / 'telegram_control_bot.py').write_text('print("tg")\n', encoding='utf-8')
    write_json(tmp_path / 'control' / 'profiles.json', {'alpha': []})
    write_json(tmp_path / 'control' / 'control_state.json', {'active_profile': 'alpha'})
    write_json(tmp_path / 'control' / 'telegram_bot_v2.json', {'token': 'abc123', 'allowed_chat_ids': [12345]})
    return ProjectAdapter(tmp_path)


def test_start_telegram_bot_reuses_live_lock_pid(tmp_path: Path, monkeypatch) -> None:
    adapter = setup_project(tmp_path)
    adapter._write_pid_file(adapter.telegram_lock_path, 999)
    monkeypatch.setattr(ProjectAdapter, '_pid_exists', lambda self, pid: pid == 999)
    monkeypatch.setattr(adapter, '_pid_matches_script', lambda pid, script: pid == 999)

    popen_called = {'value': False}

    def fake_popen(*args, **kwargs):  # noqa: ARG001
        popen_called['value'] = True
        raise AssertionError('Popen should not be called when lock PID is alive')

    monkeypatch.setattr('yara_app.project_adapter.subprocess.Popen', fake_popen)

    status = adapter.start_telegram_bot()

    assert status.running is True
    assert status.pid == 999
    assert popen_called['value'] is False


def test_stop_telegram_bot_terminates_all_detected_instances(tmp_path: Path, monkeypatch) -> None:
    adapter = setup_project(tmp_path)
    adapter.update_control_state({'telegram_bot_pid': 111, 'telegram_bot_started_at': 1.0})
    adapter._write_pid_file(adapter.telegram_lock_path, 222)

    def fake_discover_running_script_pids(self, script, fallback=None):
        del self, script, fallback
        return [111, 222]

    monkeypatch.setattr(ProjectAdapter, '_discover_running_script_pids', fake_discover_running_script_pids)
    monkeypatch.setattr(ProjectAdapter, '_pid_exists', lambda self, pid: pid in {111, 222})

    terminated: list[int] = []

    def fake_terminate(self, pid: int, *, label: str, timeout: float = 8.0) -> None:  # noqa: ARG002
        terminated.append(pid)

    monkeypatch.setattr(ProjectAdapter, '_terminate_pid', fake_terminate)

    status = adapter.stop_telegram_bot()

    assert status.running is False
    assert terminated == [111, 222]
    assert adapter._read_pid_file(adapter.telegram_lock_path) is None
    state = adapter.get_control_state()
    assert state['telegram_bot_pid'] is None


def test_telegram_bot_refuses_duplicate_lock_owner(tmp_path: Path, monkeypatch) -> None:
    adapter = setup_project(tmp_path)
    adapter._write_pid_file(adapter.telegram_lock_path, 555)

    bot = TelegramControlBot(tmp_path)
    monkeypatch.setattr(bot.adapter, '_pid_exists', lambda pid: pid == 555)
    monkeypatch.setattr(bot.adapter, '_pid_matches_script', lambda pid, script: pid == 555)

    assert bot._acquire_instance_lock() is False


def test_telegram_stale_pid_cannot_stop_another_program_or_block_a_new_bot(tmp_path, monkeypatch):
    adapter = setup_project(tmp_path)
    adapter.update_control_state({'telegram_bot_pid': os.getpid()})
    adapter._write_pid_file(adapter.telegram_lock_path, os.getpid())
    monkeypatch.setattr(adapter, '_terminate_pid', lambda *_a, **_kw: pytest.fail('unrelated process'))
    assert not adapter.get_telegram_bot_status().running
    assert not adapter.stop_telegram_bot().running
    adapter._write_pid_file(adapter.telegram_lock_path, os.getppid() + 100)
    bot = TelegramControlBot(tmp_path)
    monkeypatch.setattr(bot.adapter, '_pid_exists', lambda pid: True)
    monkeypatch.setattr(bot.adapter, '_pid_matches_script', lambda pid, script: False)
    assert bot._acquire_instance_lock()
    bot._release_instance_lock()


def test_failed_stop_keeps_bot_visible_for_retry(tmp_path, monkeypatch):
    adapter = setup_project(tmp_path)
    adapter.update_control_state({'telegram_bot_pid': 222})
    adapter._write_pid_file(adapter.telegram_lock_path, 222)
    monkeypatch.setattr(adapter, '_discover_running_script_pids', lambda *_a: [222])
    monkeypatch.setattr(adapter, '_pid_matches_script', lambda *_a, **_kw: True)
    def failed(*_a, **_kw):
        raise RuntimeError('busy')
    monkeypatch.setattr(adapter, '_terminate_pid', failed)
    with pytest.raises(RuntimeError, match='busy'):
        adapter.stop_telegram_bot()
    assert adapter._read_pid_file(adapter.telegram_lock_path) == 222
    assert adapter.get_telegram_bot_status().pid == 222


def test_telegram_bot_stops_on_http_409_conflict(tmp_path: Path, monkeypatch) -> None:
    setup_project(tmp_path)
    bot = TelegramControlBot(tmp_path)

    released = {"value": False}

    monkeypatch.setattr(bot, '_acquire_instance_lock', lambda: True)
    monkeypatch.setattr(bot.api, 'send_message', lambda *_a, **_kw: pytest.fail('unexpected message on startup'))
    monkeypatch.setattr(bot, '_release_instance_lock', lambda: released.__setitem__("value", True))
    monkeypatch.setattr('yara_app.telegram_control_bot.atexit.register', lambda fn: (fn, None)[1])
    monkeypatch.setattr('yara_app.telegram_control_bot.time.sleep', lambda seconds: None)

    error = urllib.error.HTTPError('https://api.telegram.org', 409, 'Conflict', {}, None)
    monkeypatch.setattr(bot.api, 'get_updates', lambda offset, timeout: (_ for _ in ()).throw(error))

    bot.run_forever()

    assert released['value'] is True


@pytest.fixture
def offline_bot(tmp_path, monkeypatch):
    setup_project(tmp_path)
    bot = TelegramControlBot(tmp_path)
    monkeypatch.setattr('yara_app.telegram_control_bot.atexit.register', lambda *_: None)
    monkeypatch.setattr(bot.api, 'send_message', lambda *_a, **_kw: pytest.fail('unexpected Telegram send'))
    monkeypatch.setattr(bot.api, 'edit_message_text', lambda *_a, **_kw: pytest.fail('unexpected Telegram edit'))
    monkeypatch.setattr('yara_app.telegram_control_bot.time.sleep', lambda _seconds: None)
    return bot


def command(number, text):
    return {'update_id': number, 'message': {'chat': {'id': 12345, 'type': 'private'}, 'text': text}}


def simulate(offline_bot, monkeypatch, batches):
    calls, processed = [], []
    iterator = iter(batches)

    def poll(offset, timeout):
        calls.append((offset, timeout))
        item = next(iterator, None)
        if item is None:
            pytest.fail('bot kept polling after a terminal error')
        if isinstance(item, BaseException):
            raise item
        return item

    monkeypatch.setattr(offline_bot.api, 'get_updates', poll)
    monkeypatch.setattr(offline_bot, 'process_update', lambda event: processed.append(event['message']['text']))
    offline_bot.run_forever()
    assert not offline_bot._lock_acquired
    return calls, processed


def http_error(code):
    return urllib.error.HTTPError('https://localhost.invalid', code, 'test', {}, None)


def test_reconnect_coalesces_all_backlog_pages_and_deduplicates_live_actions(offline_bot, monkeypatch):
    bot = offline_bot
    calls, processed = simulate(bot, monkeypatch, [
        [], [command(5, 'before')],
        urllib.error.URLError('fake-test-only'), urllib.error.URLError('fake-test-only'),
        [command(i, '/revoke 12') for i in range(6, 106)], [command(106, 'old-action')],
        [command(107, 'new'), command(107, 'duplicate')], [command(106, 'old-action')],
        http_error(409),
    ])
    assert processed == ['before', '/start', 'new']
    assert calls[3:6] == [(6, 0), (6, 0), (106, 0)]
    assert calls[-1][0] == bot.offset == 108
    restarted = TelegramControlBot(bot.adapter.base_dir)
    assert restarted.offset == 108
    text = bot.adapter.telegram_log_path.read_text(encoding='utf8')
    assert text.count('Нет связи с Telegram') == 1
    assert text.count('Связь с Telegram восстановлена') == 1
    assert 'fake-test-only' not in text


@pytest.mark.parametrize('code', [401, 404, 409])
def test_permanent_polling_failure_stops_once_with_explanation(offline_bot, monkeypatch, code):
    bot = offline_bot
    calls, events = simulate(bot, monkeypatch, [http_error(code)])
    assert calls == [(None, 0)] and not events
    text = bot.adapter.telegram_log_path.read_text(encoding='utf8')
    assert ('другой экземпляр' if code == 409 else 'токен') in text.lower()
    assert 'новая попытка' not in text.lower() and 'abc123' not in text


def test_recovered_polling_without_updates_has_no_duplicate_actions_or_backoff(offline_bot, monkeypatch):
    waits = []
    monkeypatch.setattr('yara_app.telegram_control_bot.time.sleep', waits.append)
    calls, actions = simulate(offline_bot, monkeypatch, [
        [], http_error(503), http_error(502), [], [command(1, 'live')], http_error(503), [], http_error(409),
    ])
    assert waits == [2, 4, 2]
    assert actions == ['live']
    assert [timeout for _, timeout in calls] == [0, 50, 0, 0, 50, 50, 0, 50]


def test_offset_write_retried_without_replaying_the_command(offline_bot, monkeypatch):
    bot = offline_bot
    original = bot._save_state
    writes = []

    def interrupted():
        writes.append(bot.offset)
        if len(writes) == 1:
            raise PermissionError('synthetic file in use')
        original()

    monkeypatch.setattr(bot, '_save_state', interrupted)
    _, processed = simulate(bot, monkeypatch, [[], [command(10, 'first')], [], http_error(409)])
    assert writes == [11, 11]
    assert processed == ['first']
    assert TelegramControlBot(bot.adapter.base_dir).offset == 11


def test_repeated_outage_records_only_state_changes_and_never_uses_another_pid(offline_bot, monkeypatch):
    from yara_app import telegram_errors

    bot = offline_bot
    states = []
    original = telegram_errors.atomic_write_text

    def write(path, text):
        states.append(json.loads(text))
        original(path, text)

    def verify(_delay):
        issue = telegram_errors.polling_issue(bot.adapter, bot.instance_pid)
        assert issue and issue['title'] == 'Нет связи с Telegram'
        assert telegram_errors.polling_issue(bot.adapter, None) is None
        assert telegram_errors.polling_issue(bot.adapter, bot.instance_pid + 1) is None

    monkeypatch.setattr(telegram_errors, 'atomic_write_text', write)
    monkeypatch.setattr('yara_app.telegram_control_bot.time.sleep', verify)
    simulate(bot, monkeypatch, [[], *[urllib.error.URLError('fake-outage')] * 8, [], [], http_error(401)])
    assert [s['reason'] for s in states] == ['offline', 'token']
    assert all(set(s) <= {'pid', 'reason', 'configured_at'} for s in states)
    assert 'токен' in telegram_errors.polling_issue(bot.adapter, None)['title']
    config = bot.adapter.telegram_config_path
    updated = config.stat().st_mtime_ns + 1_000_000_000
    os.utime(config, ns=(updated, updated))
    assert telegram_errors.polling_issue(bot.adapter, None) is None


def test_old_update_after_connection_is_restored_cannot_send_a_second_menu(offline_bot, monkeypatch):
    _, actions = simulate(offline_bot, monkeypatch, [
        [], [command(7, 'one')], http_error(503), [command(7, 'one')], http_error(409),
    ])
    assert actions == ['one']


def test_reconnection_through_api_skips_old_access_change_and_handles_next_command(tmp_path, monkeypatch):
    import io

    adapter = setup_project(tmp_path)
    bot = TelegramControlBot(tmp_path)
    monkeypatch.setattr('yara_app.telegram_control_bot.atexit.register', lambda *_: None)
    monkeypatch.setattr('yara_app.telegram_control_bot.time.sleep', lambda _: None)
    monkeypatch.setattr(bot, '_change_access', lambda *_a, **_kw: pytest.fail('unexpected role change'))
    batches = iter([
        [], urllib.error.URLError('fake-outage'),
        [command(11, '/user 99999'), command(12, '/user 99999')],
        [command(13, '/id')], http_error(409),
    ])
    sent = []

    def request(req, **_kwargs):
        method = req.full_url.rsplit('/', 1)[-1]
        if method == 'getUpdates':
            result = next(batches, None)
            if result is None:
                pytest.fail('unexpected poll')
            if isinstance(result, BaseException):
                raise result
        else:
            assert method == 'sendMessage'
            sent.append(json.loads(req.data))
            result = {'message_id': len(sent)}
        return io.BytesIO(json.dumps({'ok': True, 'result': result}).encode())

    monkeypatch.setattr('yara_app.telegram_control_bot.urllib.request.urlopen', request)
    bot.run_forever()
    assert len(sent) == 2 and 'пропущены' in sent[0]['text']
    assert '99999' not in str(sent) and 'inline_keyboard' in sent[0]['reply_markup']
    assert 'Ваш Telegram ID' in sent[1]['text'] and 'пропущены' not in sent[1]['text']
    assert '99999' not in adapter.telegram_config_path.read_text(encoding='utf8')
    assert bot.offset == 14


@pytest.mark.parametrize('startup', [True, False])
def test_old_poll_cannot_process_or_advance_state_for_a_replacement_bot(offline_bot, monkeypatch, startup):
    bot = offline_bot
    before = bot.state_path.read_bytes() if bot.state_path.exists() else None
    polls = []
    sent = []
    monkeypatch.setattr(bot.api, 'send_message', lambda *args: sent.append(args))
    monkeypatch.setattr(bot, '_change_access', lambda *_args: pytest.fail('old bot changed access'))

    def poll(offset, timeout):
        polls.append(timeout)
        if not startup and len(polls) == 1:
            return []
        if len(polls) > (1 if startup else 2):
            raise http_error(409)
        write_json(bot.adapter.telegram_config_path, {'token': 'only-test-replacement', 'allowed_chat_ids': [12345]})
        return [command(1000, '/id')]

    monkeypatch.setattr(bot.api, 'get_updates', poll)
    bot.run_forever()
    assert not sent and not bot._lock_acquired
    assert (bot.state_path.read_bytes() if bot.state_path.exists() else None) == before
    assert TelegramControlBot(bot.adapter.base_dir).offset is None
    text = bot.adapter.telegram_log_path.read_text(encoding='utf8')
    assert 'подключение' in text.lower() and 'only-test-replacement' not in text
