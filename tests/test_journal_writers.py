"""Only temporary applications, fake drivers and offline log sinks."""
from __future__ import annotations

import io
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from yara_app.auth_flow import record_session_validation
from yara_app.interactive_login import InteractiveLogin, LoginSession
from yara_app.journal_writer import append_event
from yara_app.project_adapter import ProjectAdapter, WorkerStatus
from yara_app.redaction import RedactingFormatter, redact_secrets
from yara_app.runtime_paths import SafeConsoleHandler
from yara_app.telegram_control_bot import TelegramControlBot


@pytest.fixture
def adapter(tmp_path, monkeypatch):
    app = ProjectAdapter(tmp_path)
    app.ensure_runtime_files()
    app.profiles_path.write_text(json.dumps({key: [{'name': 'demo', 'url': '@demo'}]
                                            for key in ('alpha', 'beta')}), encoding='utf-8')
    app.update_control_state({'active_profile': 'alpha', 'paused': False})
    monkeypatch.setattr(app, 'get_worker_status', lambda: WorkerStatus(running=False, pid=None))
    return app


def test_chrome_log_uses_displayed_profile_without_exposing_errors(adapter, monkeypatch):
    monkeypatch.setattr('yara_app.project_adapter.find_google_chrome', lambda: Path('dummy.exe'))
    monkeypatch.setattr('yara_app.project_adapter.chrome_profile_running', lambda _p: False)
    monkeypatch.setattr('yara_app.project_adapter.subprocess.Popen', lambda *_a, **_kw: None)

    def verify(_p):
        raise RuntimeError('private exception')

    monkeypatch.setattr('yara_app.project_adapter.verify_chrome_session', verify)
    adapter.begin_dedicated_login('beta')
    with pytest.raises(RuntimeError, match='private exception'):
        adapter.finish_dedicated_login('beta')
    adapter.cancel_dedicated_login('beta')
    alpha = adapter.log_files('alpha')['auth_debug']
    assert not alpha.exists() or alpha.stat().st_size == 0
    data = adapter.log_files('beta')['auth_debug'].read_text(encoding='utf-8')
    assert len(data.splitlines()) == 3 and '[WARNING]' in data and 'отменён' in data
    assert 'private' not in data and 'beta' not in data


@pytest.mark.parametrize('channel', ['desktop', 'telegram'])
def test_interactive_login_records_only_final_safe_status(adapter, channel, monkeypatch):
    login = InteractiveLogin(adapter, lambda *_: None, lambda *_: True, channel=channel)

    def fail():
        raise RuntimeError('private exception')

    monkeypatch.setattr(adapter, 'get_worker_status', fail)
    session = LoginSession('private session', 'beta', 123456789, 'password')
    session.inbox.put('private password')
    login._run(session)
    data = adapter.log_files('beta')['auth_debug'].read_text(encoding='utf-8')
    assert len(data.splitlines()) == 2 and '[WARNING]' in data
    assert '123456789' not in data and 'private' not in data


def test_validation_events_use_existing_auth_source_and_hide_reason(adapter):
    state = adapter._bot_profile_root('beta') / 'state'
    for result in (True, False, None):
        record_session_validation(state, valid=result, source='worker', reason='private reason')
    data = adapter.log_files('beta')['auth_debug'].read_text(encoding='utf-8')
    assert len(data.splitlines()) == 3 and '✅' in data and data.count('[WARNING]') == 2
    assert 'private' not in data


def test_enqueue_cancel_and_login_hold_are_visible_without_runner_logging(adapter, monkeypatch):
    queue = adapter.worker_queue()
    profile = next(p for p in adapter.get_profiles() if p.key == 'beta')
    monkeypatch.setattr(queue, 'needs_login', lambda _key: True)
    monkeypatch.setattr(queue, '_report_failed', lambda *_: None)
    monkeypatch.setattr(adapter, '_start_worker_profile', lambda *_a, **_kw: pytest.fail('unexpected launch'))
    queue.enqueue_locked(profile)
    queue.enqueue_locked(profile)
    queue.run()
    assert queue.cancel('beta') == 1
    data = adapter.log_files()['worker_queue'].read_text(encoding='utf-8')
    assert data.count('добавлен') == 1 and 'Нужен вход' in data and 'Отменено' in data
    assert 'demo' not in data


def test_telegram_logger_does_not_reuse_another_project_or_log_traceback(tmp_path):
    def logger(name):
        bot = SimpleNamespace(adapter=SimpleNamespace(telegram_log_path=tmp_path / name))
        return TelegramControlBot._configure_logger(bot)

    first = logger('first.log')
    second = logger('second.log')
    first.info('alpha')
    try:
        raise RuntimeError('private exception')
    except RuntimeError:
        second.exception('beta')
    assert 'beta' not in (tmp_path / 'first.log').read_text(encoding='utf-8')
    lines = (tmp_path / 'second.log').read_text(encoding='utf-8').splitlines()
    assert len(lines) == 1 and lines[0].endswith('[ERROR] beta')


def test_console_redacts_before_encoding_fallback(capsys):
    stream = io.TextIOWrapper(io.BytesIO(), encoding='cp1251')
    handler = SafeConsoleHandler(stream)
    handler.setFormatter(RedactingFormatter('%(message)s'))
    handler.emit(logging.LogRecord('temp', logging.INFO, 'test', 1, 'Запуск ✅ password=%s', ('private',), None))
    result = stream.buffer.getvalue().decode('cp1251')
    assert 'Запуск ?' in result and 'private' not in result and not capsys.readouterr().err


@pytest.mark.parametrize('field', ['Cookie: sid=private; more=private', 'Authorization: Bearer private',
                                   'password="private words"', 'token=private', '{"password": "private"}'])
def test_redaction_does_not_drop_following_line(field):
    value = redact_secrets(field + '\nsecond line')
    assert 'private' not in value and value.endswith('second line')


def test_log_rotation_concurrent_writes_and_failures(tmp_path, monkeypatch):
    path = tmp_path / 'subdir' / 'log'
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda number: append_event(path, f'строка {number}\nподробности'), range(40)))
    lines = path.read_text(encoding='utf-8').splitlines()
    assert len(lines) == 40 and len(set(lines)) == 40
    monkeypatch.setattr('yara_app.journal_writer._ROTATE_BYTES', 30)
    append_event(path, 'new')
    assert path.with_name('log.1').read_text(encoding='utf-8').splitlines() == lines
    assert path.read_text(encoding='utf-8').endswith('[INFO] new\n')
    append_event(path / 'not-a-directory', 'не влияет на работу')


def test_locked_journal_does_not_break_queue_actions(adapter, monkeypatch):
    queue = adapter.worker_queue()
    profile = next(p for p in adapter.get_profiles() if p.key == 'beta')

    def busy(*_args, **_kwargs):
        raise TimeoutError('busy')

    monkeypatch.setattr('yara_app.journal_writer.file_lock', busy)
    assert queue.enqueue_locked(profile) == 1
    assert queue.cancel('beta') == 1
    assert queue.read()['waiting'] == []
