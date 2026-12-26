"""Simulate broken browser connections without opening TikTok or contacting Telegram."""
from __future__ import annotations

import json
import logging
import sys
import time
from contextlib import ExitStack, nullcontext
from types import SimpleNamespace

import pytest

from scripts import start_worker_once as starter
from tests import BROWSERS
from yara_app import tiktok_checker as worker
from yara_app import tiktok_messenger as messenger
from yara_app.diagnostic_service import DiagnosticService, _attempt_details
from yara_app.notifications import report_text
from yara_app.project_adapter import ProjectAdapter, WorkerBusyError, WorkerStatus
from yara_app.run_activity import profile_activity

_WAIT_FOR_INTERNET = worker.wait_for_internet


_open_browser = worker.open_logged_in_work_browser
_require_work_session = worker.require_work_session


class OfflinePage:
    def __init__(self, fail_at):
        self.fail_at = fail_at
        self.first = self.keyboard = self
        self.text = ''
        self.clicks = 0

    def locator(self, selector):
        return self

    def wait_for(self, **kwargs):
        if self.fail_at == 'wait':
            raise TimeoutError('editor unavailable')

    def inner_text(self, **kwargs):
        return self.text

    def click(self, **kwargs):
        if self.text:
            self.clicks += 1
            if self.fail_at == 'click':
                raise ConnectionResetError('browser closed')

    def wait_for_timeout(self, _ms):
        raise ConnectionResetError('no receipt')

    def insert_text(self, text):
        self.text = text
        if self.fail_at == 'insert':
            raise ConnectionResetError('editor disconnected')

    def fill(self, text, *, timeout):
        self.text = text

    def count(self):
        return 1

    def is_enabled(self):
        return True


@pytest.fixture
def offline(tmp_path, monkeypatch):
    adapter = ProjectAdapter(tmp_path)
    adapter.ensure_runtime_files()
    profiles = {key: [{'name': 'alice', 'url': '@alice'}] for key in ('alpha', 'beta')}
    adapter._write_json(adapter.profiles_path, profiles)
    adapter.update_control_state({'active_profile': 'alpha', 'paused': False, 'dry_run': False})
    profile = adapter._bot_profile_root('alpha')
    artifacts = profile / 'artifacts'
    artifacts.mkdir(parents=True, exist_ok=True)
    state = SimpleNamespace(paused=False, stop_requested=False, dry_run=False, last_run_pid=None)
    page = OfflinePage('ack')
    messages = []
    launches = []

    def report(_adapter, summary, **kwargs):
        messages.append(report_text(summary, **kwargs))
        return {'ok': True, 'sent_count': 1}

    def launch(key):
        launches.append(key)
        return WorkerStatus(running=True, pid=123)

    monkeypatch.setattr(adapter, 'start_profile_worker', launch)
    monkeypatch.setattr(adapter, 'get_worker_status', lambda: WorkerStatus(running=False, pid=None))
    monkeypatch.setattr(adapter, 'resume_worker_queue', lambda: True)
    monkeypatch.setattr(adapter.scheduler, 'reanchor_from_queue', lambda: {})
    monkeypatch.setattr(starter, 'notify_worker_result', report)
    monkeypatch.setattr(worker, 'auth_coord_adapter', adapter)
    monkeypatch.setattr(worker, 'notify_worker_result', report)
    monkeypatch.setattr(worker, 'ACTIVE_PROFILE', 'alpha')
    monkeypatch.setattr(worker, 'RUN_ID', None)
    monkeypatch.setattr(worker.sys, 'argv', ['worker.py', 'alpha'])
    monkeypatch.setattr(worker, 'PATHS', SimpleNamespace(artifacts_dir=artifacts, state_dir=profile / 'state'))
    monkeypatch.setattr(worker, 'TARGET_GUARD_DIR', profile / 'state/target_send_guards')
    monkeypatch.setattr(worker, 'RUN_STATE_FILE', artifacts / 'run_state.json')
    monkeypatch.setattr(worker, 'RUN_HISTORY_FILE', artifacts / 'run_history.jsonl')
    monkeypatch.setattr(worker, 'store', worker.StateStore(profile / 'state', cooldown_hours=12))
    monkeypatch.setattr(worker, 'run_lock', SimpleNamespace(acquire=lambda: True, release=lambda: None))
    monkeypatch.setattr(worker.atexit, 'register', lambda *_: None)
    monkeypatch.setattr(worker, 'control_store', SimpleNamespace(load_state=lambda: state,
                        update_state=lambda **kw: vars(state).update(kw), load_profiles=lambda: profiles))
    monkeypatch.setattr(worker, 'sync_playwright', nullcontext)
    monkeypatch.setattr(worker, 'open_logged_in_work_browser', lambda _: (True, object(), page))
    monkeypatch.setattr(worker, 'wait_for_internet', lambda: True)
    monkeypatch.setattr(worker, 'safe_close_context', lambda *_: None)
    monkeypatch.setattr(worker, 'open_messages', lambda _: None)
    monkeypatch.setattr(worker, 'open_chat_by_list', lambda *_: True)
    monkeypatch.setattr(worker, 'require_work_session', lambda _: None)
    monkeypatch.setattr(worker, 'message_selector', SimpleNamespace(next=lambda: 'hello'))
    monkeypatch.setattr(worker, 'capture_notice', lambda *_: None)
    for module in (worker, messenger):
        monkeypatch.setattr(module, 'explicitly_logged_out', lambda _: False)
    monkeypatch.setattr(messenger, 'dismiss_chat_notice', lambda _: None)
    monkeypatch.setattr(messenger, 'attach_delivery_tracker', lambda _: SimpleNamespace(
        begin=lambda _: None, end=lambda: None, receipt=None, rejection=None))
    return adapter, page, messages, launches


@pytest.mark.parametrize('stage', ['wait', 'insert'])
def test_disconnect_before_submit_is_not_an_uncertain_send(offline, stage):
    adapter, page, messages, launches = offline
    page.fail_at = stage
    worker.check_tiktok_streak()
    assert page.clicks == 0 and not page.text
    assert adapter.queue_snapshot('alpha')['ready_count'] == 1
    current = adapter.get_current_run_snapshot('alpha')
    row, = profile_activity(adapter, 'alpha')['runs']
    assert current['outcome'] == row['outcome']
    assert row['outcome']['code'] == 'failed'
    assert current['summary']['results'][0]['reason'] == 'send_not_attempted'
    assert 'проверьте чат' not in messages[0].lower()
    assert starter.start_scheduled(adapter, adapter.get_control_state()) == 0
    assert launches == ['alpha']


@pytest.mark.parametrize('stage', ['click', 'ack'])
def test_disconnect_after_submit_survives_restart_and_profile_switch(offline, stage, caplog):
    adapter, page, messages, launches = offline
    page.fail_at = stage
    worker.check_tiktok_streak()
    assert page.clicks == 1
    current = adapter.get_current_run_snapshot('alpha')
    row, = profile_activity(adapter, 'alpha')['runs']
    assert current['outcome'] == row['outcome']
    assert row['outcome']['code'] == 'unknown'
    assert 'чат' in _attempt_details(current, current['outcome'])
    assert 'требует проверки' in messages[0]
    assert adapter.queue_snapshot('alpha')['unconfirmed_count'] == 1
    assert adapter.queue_snapshot('beta')['ready_count'] == 1
    original = adapter.get_control_state()
    assert starter.start_scheduled(adapter, original, boot_request=True) == 0
    assert not launches
    assert 'предыдущ' in messages[-1].lower() and 'пропущен' in messages[-1].lower()
    adapter.update_control_state({'active_profile': 'beta'})
    assert starter.start_scheduled(adapter, original) == 0
    assert starter.start_scheduled(adapter, adapter.get_control_state()) == 0
    assert launches == ['beta']
    adapter.update_control_state({'active_profile': 'alpha'})
    with caplog.at_level(logging.INFO):
        worker.check_tiktok_streak()
    assert 'Все адресаты на паузе' not in caplog.text
    assert page.clicks == 1
    retry, first = profile_activity(adapter, 'alpha')['runs']
    assert first['run_id'] == row['run_id'] and first['run_id'] != retry['run_id']
    latest = adapter.get_current_run_snapshot('alpha')
    assert latest['outcome'] == retry['outcome']
    assert retry['outcome']['code'] == 'skipped'
    for text in [retry['reason'], _attempt_details(latest, latest['outcome']), messages[-1]]:
        assert 'предыдущ' in text.lower() and 'чат' in text.lower()


@pytest.mark.parametrize('fallback', [False, True])
def test_gateway_timeout_keeps_uncertain_delivery_blocked_across_restart(offline, monkeypatch, fallback):
    from tests.worker.fixtures import request, response
    from yara_app.delivery import DeliveryTracker

    adapter, page, messages, launches = offline
    tracker = DeliveryTracker(SimpleNamespace(on=lambda *_: None))
    monkeypatch.setattr(messenger, 'attach_delivery_tracker', lambda _: tracker)
    monkeypatch.setattr(adapter, 'get_telegram_bot_status', lambda: WorkerStatus(running=False, pid=None))
    monkeypatch.setattr(worker.time, 'sleep', lambda _seconds: None)
    elapsed = 0
    monkeypatch.setattr(messenger, 'time', SimpleNamespace(monotonic=lambda: elapsed))
    post = SimpleNamespace(method='POST', url='https://test.tiktok.com/send', post_data_buffer=request(),
                           response=lambda: SimpleNamespace(status=504))

    def advance(_ms):
        nonlocal elapsed
        if not elapsed:
            tracker._request(post)
            tracker._finished(post)
        elif fallback:
            tracker.observe_request(request(sequence=2), 'websocket:retry')
            tracker.observe_response(response(sequence=2), 'websocket:retry')
        elapsed += 10

    monkeypatch.setattr(page, 'wait_for_timeout', advance)
    worker.check_tiktok_streak()
    assert page.clicks == 1
    current = adapter.get_profile_overview('alpha', compact=True)['run']
    row, = profile_activity(adapter, 'alpha')['runs']
    diagnostic = _attempt(adapter)
    expected = 'accepted' if fallback else 'unknown'
    assert current['outcome']['code'] == row['outcome']['code'] == diagnostic['outcome'] == expected
    assert len(messages) == 1
    assert ('TikTok подтвердил отправку' if fallback else 'требует проверки') in messages[0]
    restarted = ProjectAdapter(adapter.base_dir)
    assert restarted.queue_snapshot('alpha')['unconfirmed_count'] == int(not fallback)
    assert restarted.queue_snapshot('alpha')['ready_count'] == 0
    assert starter.start_scheduled(adapter, adapter.get_control_state()) == 0
    assert not launches


@pytest.mark.parametrize('trigger', ['button', 'enter'])
@pytest.mark.parametrize('flag', ['stop_requested', 'paused', 'dry_run'])
def test_change_during_composition_blocks_both_submit_paths(offline, monkeypatch, trigger, flag):
    adapter, page, messages, _ = offline
    state = worker.control_store.load_state()
    keys = []

    def final_button_lookup():
        assert page.text == 'hello'
        setattr(state, flag, True)
        return int(trigger == 'button')

    monkeypatch.setattr(page, 'count', final_button_lookup)
    monkeypatch.setattr(page, 'press', keys.append, raising=False)
    worker.check_tiktok_streak()
    assert not keys and page.clicks == 0 and not page.text
    assert not worker.target_guard_path('alice').exists()
    assert worker.store.get_last_send_at('alice') is None
    home = adapter.get_current_run_snapshot('alpha')
    row, = profile_activity(adapter, 'alpha')['runs']
    assert home['summary']['results'][0]['reason'] == flag
    assert home['outcome'] == row['outcome']
    assert row['outcome']['code'] == ('skipped' if flag == 'dry_run' else 'stopped')
    assert len(messages) == 1 and 'требует проверки' not in messages[0]


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows file sharing semantics')
@pytest.mark.parametrize('stop', [False, True])
def test_busy_guard_does_not_change_the_reason_or_allow_a_retry(offline, monkeypatch, stop, caplog):
    adapter, page, messages, _ = offline
    with ExitStack() as stack:
        def before_click():
            stack.enter_context(worker.target_guard_path('alice').open('rb'))
            worker.control_store.load_state().stop_requested = stop
            return stop

        monkeypatch.setattr(page, 'is_enabled', before_click)
        with caplog.at_level(logging.WARNING, logger=worker.logger.name):
            worker.check_tiktok_streak()

    assert page.clicks == 0 and not page.text
    home = adapter.get_current_run_snapshot('alpha')
    row, = profile_activity(adapter, 'alpha')['runs']
    reason = 'stop_requested' if stop else 'send_not_attempted'
    assert home['summary']['results'][0]['reason'] == reason
    assert home['outcome'] == row['outcome']
    assert worker.store.get_last_send_at('alice') is None
    assert ProjectAdapter(adapter.base_dir).queue_snapshot('alpha')['unconfirmed_count'] == 1
    assert len(messages) == 1
    assert 'временную отметку' in caplog.text


@pytest.mark.parametrize('retry', ['accepted', 'pending', 'none'])
def test_final_editor_cleanup_cannot_hide_a_late_browser_retry(offline, monkeypatch, retry):
    from tests.worker.fixtures import request, response
    from yara_app.delivery import DeliveryTracker

    adapter, page, messages, launches = offline
    tracker = DeliveryTracker(SimpleNamespace(on=lambda *_: None))
    monkeypatch.setattr(messenger, 'attach_delivery_tracker', lambda _: tracker)
    clock = iter([0, 0, 16])
    monkeypatch.setattr(messenger, 'time', SimpleNamespace(monotonic=lambda: next(clock, 16)))
    monkeypatch.setattr(worker.time, 'sleep', lambda _seconds: None)

    def rejected(_ms):
        tracker.observe_request(request(), 'http:first')
        tracker.observe_response(response(status=1), 'http:first')
        assert tracker.rejection

    def cleanup(text, *, timeout):
        page.text = text
        if retry != 'none':
            tracker.observe_request(request(sequence=2), 'websocket:retry')
        if retry == 'accepted':
            tracker.observe_response(response(sequence=2), 'websocket:retry')

    monkeypatch.setattr(page, 'wait_for_timeout', rejected)
    monkeypatch.setattr(page, 'fill', cleanup)
    worker.check_tiktok_streak()
    assert page.clicks == 1 and not page.text
    home = adapter.get_current_run_snapshot('alpha')
    row, = profile_activity(adapter, 'alpha')['runs']
    assert home['outcome'] == row['outcome']
    assert row['outcome']['code'] == {'accepted': 'accepted', 'pending': 'unknown', 'none': 'rejected'}[retry]
    assert len(messages) == 1
    assert worker.target_delivery_unconfirmed('alice') == (retry == 'pending')
    assert (worker.store.get_last_send_at('alice') is not None) == (retry == 'accepted')
    if retry != 'none':
        assert starter.start_scheduled(adapter, adapter.get_control_state()) == 0
        assert not launches


@pytest.mark.parametrize('when', ['click', 'wait', 'deadline'])
def test_ack_received_just_before_disconnect_or_deadline_is_preserved(offline, monkeypatch, when):
    adapter, page, messages, launches = offline
    tracker = SimpleNamespace(begin=lambda _: None, end=lambda: None, receipt=None, rejection=None)
    monkeypatch.setattr(worker.time, 'sleep', lambda _seconds: None)
    monkeypatch.setattr(messenger, 'attach_delivery_tracker', lambda _: tracker)
    original_click = page.click

    def finish(*_args):
        tracker.receipt = worker.SendReceipt('987654', 'client-test', 'http')
        if when != 'deadline':
            raise ConnectionResetError('connection closed after confirmation')

    def click(**kwargs):
        original_click(**kwargs)
        if page.clicks and when == 'click':
            finish()

    monkeypatch.setattr(page, 'click', click)
    monkeypatch.setattr(page, 'wait_for_timeout', finish)
    if when == 'deadline':
        clock = iter([0, 0, 16])
        monkeypatch.setattr(messenger, 'time', SimpleNamespace(monotonic=lambda: next(clock, 16)))
    worker.check_tiktok_streak()
    assert page.clicks == 1
    current = adapter.get_current_run_snapshot('alpha')
    row, = profile_activity(adapter, 'alpha')['runs']
    assert current['outcome'] == row['outcome']
    assert current['summary']['results'][0]['confirmation'] == 'server_ack'
    assert adapter.queue_snapshot('alpha')['unconfirmed_count'] == 0
    assert 'TikTok подтвердил отправку' in messages[0]
    assert starter.start_scheduled(adapter, adapter.get_control_state()) == 0
    assert not launches


def test_manual_review_pauses_only_the_displayed_attempt_without_faking_receipt(offline, monkeypatch):
    from app_shell.server import AppShellHandler

    adapter, page, messages, launches = offline
    worker.check_tiktok_streak()
    before = adapter.get_target_state('alice', 'alpha')
    assert before['can_review_delivery']
    handler = object.__new__(AppShellHandler)
    handler.adapter = adapter
    replies = []
    handler._send_json = lambda payload: replies.append(payload['data'])
    request = {'profile_key': 'alpha', 'target_name': 'alice', 'profile_url': '@alice',
               'action': 'confirm_visible', 'reviewed_guard': before['guard_revision']}
    for invalid in [{'profile_key': 'beta'}, {'profile_url': '@other'}, {'reviewed_guard': 'old'}, {'reviewed_guard': ''}]:
        with pytest.raises(ValueError):
            handler._dispatch_command("/api/target-action", {**request, **invalid})
    with monkeypatch.context() as patch:
        patch.setattr(adapter, 'get_worker_status', lambda: WorkerStatus(running=True, pid=123))
        with pytest.raises(WorkerBusyError, match='окончания'):
            handler._dispatch_command("/api/target-action", request)
    assert not replies
    handler._dispatch_command("/api/target-action", request)
    with pytest.raises(ValueError):
        handler._dispatch_command("/api/target-action", request)
    with pytest.raises(ValueError):
        adapter.reset_target_cooldown('alice', 'alpha', reviewed_guard=before['guard_revision'])
    after = adapter.get_target_state('alice', 'alpha')
    assert after['reviewed_pause'] and not after['ready'] and not after['delivery_unconfirmed']
    assert after['streak_count'] == 0 and after['last_send_at'] is None
    assert adapter.get_current_run_snapshot('alpha')['outcome']['code'] == 'unknown'
    assert adapter.get_target_state('alice', 'beta')['ready']
    assert adapter.log_files('alpha')['log'].read_text(encoding='utf-8').count('Пользователь нашёл') == 1
    until = replies[0]['until']
    assert until == after['next_send_at']
    monkeypatch.setattr(worker.time, 'time', lambda: until - 2)
    for mode in ('--telegram-manual', '--startup-cooldown'):
        monkeypatch.setattr(worker.sys, 'argv', ['worker.py', 'alpha', mode])
        assert not worker.ready_targets_for_run([worker.Target('alice')], worker.RunSummary('alpha', 1))
        assert not worker.acquire_target_send_guard('alice')[0]
    assert not adapter.get_target_state('alice', 'alpha')['ready']
    monkeypatch.setattr(worker.time, 'time', lambda: until + 2)
    assert adapter.get_target_state('alice', 'alpha')['ready']
    assert worker.ready_targets_for_run([worker.Target('alice')], worker.RunSummary('alpha', 1))
    assert worker.acquire_target_send_guard('alice')[0]
    assert page.clicks == 1 and not launches and len(messages) == 1


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows file replacement semantics')
@pytest.mark.parametrize('locked,expected', [
    ('time', 'local_state_write_failed'),
    ('guard', 'guard_write_failed'),
    ('stats', 'streak_write_failed'),
])
def test_windows_busy_file_after_receipt_keeps_one_attempt_and_recovers(offline, monkeypatch, locked, expected):
    adapter, _page, messages, launches = offline
    timestamp, stats, _, _ = worker.store.get_target_files('alice')
    timestamp.write_text('1000')
    stats.write_text('7|2020-01-01')
    attempts = []
    with ExitStack() as stack:
        def accept(*_args):
            attempts.append('alice')
            path = {'time': timestamp, 'guard': worker.target_guard_path('alice'), 'stats': stats}[locked]
            # Hold the real temporary file open across the worker's atomic replacement.
            stack.enter_context(path.open('rb'))
            return worker.SendReceipt('123', 'client-2', 'websocket')

        monkeypatch.setattr(worker, 'send_message', accept)
        worker.check_tiktok_streak()

    restarted = ProjectAdapter(adapter.base_dir)
    monkeypatch.setattr(restarted, 'get_worker_status', lambda: WorkerStatus(running=False, pid=None))
    first = restarted.get_current_run_snapshot('alpha')
    row, = profile_activity(restarted, 'alpha')['runs']
    assert first['outcome'] == row['outcome'] and first['reason'] == expected
    assert row['outcome']['confirmed_count'] == 1
    assert len(messages) == 1 and row['outcome']['warning'] in messages[0]
    state = restarted.get_target_state('alice', 'alpha')
    assert not state['ready'] and state['streak_count'] == (8 if locked == 'guard' else 7)
    if locked == 'stats':
        assert not state['delivery_unconfirmed']
        assert stats.read_text() == '7|2020-01-01'
        restarted.set_target_streak('alice', 8, 'alpha')
        assert restarted.get_target_state('alice', 'alpha')['streak_count'] == 8
        # A corrected count already includes today's confirmed send.
        assert worker.store.update_streak_stats('alice').current_count == 8
    else:
        assert state['can_review_delivery']
        assert (timestamp.read_text() == '1000') == (locked == 'time')
        restarted.confirm_visible_message('alice', 'alpha', state['guard_revision'])
        assert restarted.get_target_state('alice', 'alpha')['reviewed_pause']
    assert not restarted.get_target_state('alice', 'alpha')['ready']
    assert restarted.get_current_run_snapshot('alpha')['outcome'] == first['outcome']
    assert starter.start_scheduled(adapter, adapter.get_control_state()) == 0
    assert not launches and attempts == ['alice']
    assert len(messages) == 1 and len(profile_activity(restarted, 'alpha')['runs']) == 1


def test_failed_guard_refresh_cannot_mask_uncertain_delivery(offline, monkeypatch):
    adapter, _, messages, _ = offline
    write = worker.atomic_write_text

    def busy(path, *args, **kwargs):
        if path == worker.target_guard_path('alice'):
            raise PermissionError('busy')
        return write(path, *args, **kwargs)

    monkeypatch.setattr(worker, 'atomic_write_text', busy)
    worker.check_tiktok_streak()
    assert adapter.get_current_run_snapshot('alpha')['outcome']['code'] == 'unknown'
    assert adapter.queue_snapshot('alpha')['unconfirmed_count'] == 1
    assert 'требует проверки' in messages[0]


def test_previous_block_does_not_hide_another_recipients_receipt(offline, monkeypatch):
    adapter, page, messages, _ = offline
    worker.check_tiktok_streak()
    worker.control_store.load_profiles()['alpha'].append({'name': 'bob', 'url': '@bob'})
    attempts = []

    def accepted(_page, _text, _before_submit):
        attempts.append('submit')
        return worker.SendReceipt('123', 'client-2', 'websocket')

    monkeypatch.setattr(worker, 'send_message', accepted)
    monkeypatch.setattr(worker.time, 'sleep', lambda _seconds: None)
    worker.check_tiktok_streak()
    assert attempts == ['submit'] and page.clicks == 1
    current = adapter.get_current_run_snapshot('alpha')
    latest, original = profile_activity(adapter, 'alpha')['runs']
    assert original['outcome']['code'] == 'unknown'
    assert current['outcome'] == latest['outcome']
    assert latest['outcome']['code'] == 'partial'
    assert latest['outcome']['confirmed_count'] == 1
    assert {item['target']: item.get('reason') for item in current['summary']['results']}['alice'] == 'previous_unconfirmed'
    assert worker.target_delivery_unconfirmed('alice')
    assert worker.store.get_last_send_at('alice') is None
    assert worker.store.get_last_send_at('bob') is not None
    assert 'Предыдущая отправка' in messages[-1] and 'Подтверждено TikTok: 1' in messages[-1]



def _attempt(adapter):
    report = DiagnosticService(adapter).collect('alpha', include_schedule=False)
    return next(check for check in report['checks'] if check['key'] == 'delivery')


def _simulate(offline, monkeypatch, case):
    adapter, page, messages, _ = offline
    state = worker.control_store.load_state()
    monkeypatch.setattr(adapter, 'get_telegram_bot_status', lambda: WorkerStatus(running=False, pid=None))
    monkeypatch.setattr(worker.time, 'sleep', lambda _seconds: None)
    if case == 'cooldown':
        worker.store.mark_sent_now('alice')
    elif case in ('stop_requested', 'paused', 'dry_run'):
        def open_chat(*args):
            setattr(state, case, True)
            return True
        monkeypatch.setattr(worker, 'open_chat_by_list', open_chat)
    elif case in ('local_state_write_failed', 'guard_write_failed', 'guard_and_streak_write_failed', 'streak_write_failed'):
        monkeypatch.setattr(worker, 'send_message', lambda *_: worker.SendReceipt('123', 'client-2', 'websocket'))
        write = worker.atomic_write_text

        def busy(path, *args, **kwargs):
            if case == 'local_state_write_failed' or path in ('alice', worker.target_guard_path('alice')):
                raise PermissionError('synthetic file in use')
            return write(path, *args, **kwargs)

        if case.startswith('guard_'):
            monkeypatch.setattr(worker, 'atomic_write_text', busy)
        if case != 'guard_write_failed':
            method = 'mark_sent_now' if case == 'local_state_write_failed' else 'update_streak_stats'
            monkeypatch.setattr(worker.store, method, busy)
    elif case in ('send_rejected', 'partial'):
        if case == 'partial':
            worker.control_store.load_profiles()['alpha'].append({'name': 'bob', 'url': '@bob'})
        replies = [worker.SendReceipt('123', 'client-2', 'websocket')] if case == 'partial' else []

        def send(*args):
            if replies:
                return replies.pop()
            raise worker.DeliveryRejected('test refusal')
        monkeypatch.setattr(worker, 'send_message', send)
    elif case != 'delivery_unconfirmed':
        pytest.fail('unexpected case')
    worker.check_tiktok_streak()
    assert page.clicks == int(case == 'delivery_unconfirmed')
    return adapter, messages


@pytest.mark.parametrize(('case', 'code', 'detail', 'title'), [
    ('local_state_write_failed', 'accepted', 'время отправки', 'TikTok подтвердил'),
    ('guard_write_failed', 'accepted', 'отметку', 'TikTok подтвердил'),
    ('guard_and_streak_write_failed', 'accepted', 'отметку о приёме и счётчик', 'TikTok подтвердил'),
    ('streak_write_failed', 'accepted', 'счётчик серии', 'TikTok подтвердил'),
    ('stop_requested', 'stopped', 'пользовател', 'Отправка остановлена'),
    ('paused', 'stopped', 'пауза', 'Отправка остановлена'),
    ('dry_run', 'skipped', 'проверка без отправки', 'Проверочный запуск'),
    ('cooldown', 'skipped', 'пауза', ''),
    ('delivery_unconfirmed', 'unknown', 'проверьте чат', 'требует проверки'),
    ('send_rejected', 'rejected', 'отклонил', 'TikTok отклонил'),
    ('partial', 'partial', '1 из 2', 'Отправлено не всё'),
])
def test_one_attempt_agrees_across_worker_desktop_history_and_report(offline, monkeypatch, case, code, detail, title):
    adapter, messages = _simulate(offline, monkeypatch, case)
    home = adapter.get_profile_overview('alpha', compact=True)['run']
    row, = profile_activity(adapter, 'alpha')['runs']
    finished, = (event for event in adapter.get_run_history('alpha') if event['event'] == 'run_finished')
    diagnostic = _attempt(adapter)
    assert diagnostic['outcome'] == home['outcome']['code'] == row['outcome']['code'] == code
    assert row['outcome'] == finished['outcome'] == home['outcome']
    assert home['run_id'] == row['run_id'] == finished['run_id']
    assert home['dry_run'] == row['check'] == (case == 'dry_run')
    assert detail in diagnostic['details'].lower()
    assert home['reason'] == finished['reason'] == ('send_rejected' if case == 'partial' else case)
    assert row['at'] == home['completed_at'] == diagnostic['attempt_at']
    if title:
        message, = messages
        assert title in message.splitlines()[0]
        assert time.strftime('%d.%m.%Y %H:%M:%S', time.localtime(row['at'])) in message
        assert message.count('Перед повтором') <= 1
        assert message.count('TikTok не подтвердил доставку') <= 1
    else:
        assert not messages
    if case.endswith('_write_failed'):
        saved, = (event for event in adapter.get_run_history('alpha') if event.get('phase') == 'target_save_state')
        assert saved['ok'] is False
        warning = home['outcome']['warning']
        assert home['outcome']['kind'] == 'warn'
        assert warning in diagnostic['details'] and message.count(warning) == 1
        assert warning in row['targets'][0]['label'] and len(row['targets']) == 1
        restarted = ProjectAdapter(adapter.base_dir)
        state = restarted.get_target_state('alice', 'alpha')
        assert not state['ready']
        assert state['delivery_unconfirmed'] == (case != 'streak_write_failed')
        assert (state['last_send_at'] is None) == (case == 'local_state_write_failed')
        assert (state['streak_count'] == 1) == (case == 'guard_write_failed')
        assert not worker.acquire_target_send_guard('alice')[0]
    # The independent summary is the recovery source if the state file is lost.
    worker.RUN_STATE_FILE.unlink()
    fallback = ProjectAdapter(adapter.base_dir).get_current_run_snapshot('alpha')
    assert fallback['outcome'] == row['outcome'] and fallback['reason'] == home['reason']
    assert fallback['completed_at'] == row['at']


@pytest.mark.parametrize('running', [True, False])
def test_expired_login_leaves_telegram_controller_alone(offline, monkeypatch, running):
    adapter, page, messages, _ = offline
    monkeypatch.setattr(adapter, 'get_telegram_bot_status', lambda: WorkerStatus(running=running, pid=123 if running else None))
    for method in ('start_telegram_bot', 'stop_telegram_bot'):
        monkeypatch.setattr(adapter, method, lambda *_a, **_kw: pytest.fail('changed bot state on expired login'))
    monkeypatch.setattr(worker, 'open_logged_in_work_browser', lambda _: (False, None, None))
    worker.check_tiktok_streak()
    assert page.clicks == 0
    assert len(messages) == 1
    assert adapter.get_profile_overview('alpha', compact=True)['run']['reason'] == 'auth_failed'


def test_stop_during_network_retry_keeps_stop_reason_and_never_opens_browser(offline, monkeypatch):
    adapter, _, messages, _ = offline
    attempts = []
    state = worker.control_store.load_state()

    def offline_request(*args, **kwargs):
        attempts.append(True)
        raise ConnectionError('test network down')

    monkeypatch.setattr(worker, 'wait_for_internet', _WAIT_FOR_INTERNET)
    monkeypatch.setattr(worker.urllib.request, 'urlopen', offline_request)
    monkeypatch.setattr(worker.time, 'sleep', lambda _: setattr(state, 'stop_requested', True))
    monkeypatch.setattr(worker, 'sync_playwright', lambda: pytest.fail('unexpected browser launch'))
    worker.check_tiktok_streak()
    assert len(attempts) == 1
    run = adapter.get_current_run_snapshot('alpha')
    row, = profile_activity(adapter, 'alpha')['runs']
    assert run['reason'] == 'stop_requested' and row['outcome']['code'] == 'stopped'
    network, = (event for event in adapter.get_run_history('alpha') if event.get('phase') == 'internet_check')
    assert network['ok'] is False
    assert 'остановлена' in messages[0] and 'соединения' not in messages[0]


def test_queue_attempt_without_worker_files_is_visible_in_diagnostics(offline):
    adapter, *_ = offline
    now = time.time()
    job = {'profile': 'alpha', 'status': 'interrupted', 'run_id': 'a' * 32,
           'started_at': now - 2, 'finished_at': now, 'dry_run': False}
    adapter.worker_queue().save({'history': [job], 'waiting': [], 'current': None, 'awaiting_login': []})
    current = adapter.get_current_run_snapshot('alpha')
    row, = profile_activity(adapter, 'alpha')['runs']
    assert row['outcome'] == current['outcome']
    diagnostic = _attempt(adapter)
    assert diagnostic['outcome'] == 'unknown'
    assert 'без сохранённого итога' in diagnostic['details']



@pytest.mark.parametrize('blocked', ['run_state.json', 'run_summary.json', 'both'])
def test_unwritable_terminal_file_does_not_leave_attempt_running(offline, monkeypatch, blocked):
    write = worker.atomic_write_text

    def busy(path, content):
        if (path.name == blocked or blocked == 'both' and path.name in {'run_state.json', 'run_summary.json'}) \
                and '"completed_at"' in content:
            raise OSError('test occupied file')
        write(path, content)

    monkeypatch.setattr(worker, 'atomic_write_text', busy)
    adapter, messages = _simulate(offline, monkeypatch, 'partial')
    row, = profile_activity(adapter, 'alpha')['runs']
    home = adapter.get_profile_overview('alpha', compact=True)['run']
    assert home['is_active'] is False
    assert row['outcome'] == home['outcome']
    assert home['outcome']['code'] == 'partial'
    assert home['outcome']['confirmed_count'] == 1
    assert row['at'] == home['completed_at'] and '1 из 2' in _attempt(adapter)['details']
    assert len(messages) == 1 and 'Подтверждено TikTok: 1' in messages[0]


def test_worker_runtime_matches_profile_data_root():
    assert worker.auth_coord_adapter.base_dir == worker.PATHS.artifacts_dir.parents[2]


def test_checked_chat_is_not_counted_as_a_cooldown_skip(offline, monkeypatch):
    from yara_app.runtime_paths import worker_detail_logger

    adapter, page, messages, _ = offline
    worker.control_store.load_profiles()['alpha'].append({'name': 'bob', 'url': '@bob'})
    worker.store.mark_sent_now('bob')
    worker.control_store.load_state().dry_run = True
    path = adapter.log_files('alpha')['worker_stdout']
    monkeypatch.delenv('YARA_WORKER_CAPTURED', raising=False)
    monkeypatch.setattr(worker, 'detail_logger', worker_detail_logger(path))
    monkeypatch.setattr(worker.time, 'sleep', lambda _seconds: None)
    worker.check_tiktok_streak()
    assert not page.clicks and not page.text and len(messages) == 1
    assert 'Проверено чатов: 1 из 2' in messages[0] and 'Подтверждено TikTok' not in messages[0]
    assert 'принято 0 · проверено 1 · пропусков 1 · ошибок 0' in path.read_text('utf8')
    run = adapter.get_current_run_snapshot('alpha')
    reasons = {item['target']: item.get('reason') for item in run['summary']['results']}
    assert reasons == {'alice': 'dry_run', 'bob': 'cooldown'}
    assert worker.store.get_last_send_at('alice') is None


def test_stop_inside_chat_does_not_count_an_extra_skipped_recipient(offline, monkeypatch):
    worker.control_store.load_profiles()['alpha'].append({'name': 'bob', 'url': '@bob'})
    adapter, messages = _simulate(offline, monkeypatch, 'stop_requested')
    home = adapter.get_current_run_snapshot('alpha')
    row, = profile_activity(adapter, 'alpha')['runs']
    assert home['skipped_count'] == len(row['targets']) == 1
    assert home['total_targets'] == 2 and row['targets'][0]['name'] == 'alice'
    assert len(messages) == 1 and messages[0].count('остановлен пользователем') == 1



@pytest.mark.parametrize(('case', 'expected', 'theme', 'width'), [
    ('guard_write_failed', 'TikTok принял сообщение', 'dark', 1280),
    ('local_state_write_failed', 'TikTok принял сообщение', 'light', 980),
    ('stop_requested', 'Отправка остановлена', 'dark', 980),
    ('cooldown', 'Пропущено', 'light', 1280),
    ('delivery_unconfirmed', 'Не удалось подтвердить отправку', 'dark', 1280),
    ('partial', 'Отправлено не всё', 'light', 980),
    ('interrupted', 'Не удалось подтвердить отправку', 'dark', 980),
])
def test_real_attempt_display_without_duplicate_entries(offline, monkeypatch, case, expected, theme, width):
    from tests.support.desktop import desktop_page

    browsers = BROWSERS
    if not browsers.exists():
        pytest.skip('local Chromium not installed')
    monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(browsers))
    if case == 'interrupted':
        adapter, _, messages, _ = offline
        artifacts = adapter._bot_profile_root('alpha') / 'artifacts'
        artifacts.mkdir(exist_ok=True, parents=True)
        started = {'profile_name': 'alpha', 'run_id': 'a' * 32, 'timestamp': time.time(), 'total_targets': 1}
        (artifacts / 'run_state.json').write_text(json.dumps({**started, 'status': 'running'}), encoding='utf8')
        (artifacts / 'run_history.jsonl').write_text(json.dumps({**started, 'event': 'run_started'}), encoding='utf8')
        monkeypatch.setattr(adapter, 'get_telegram_bot_status', lambda: WorkerStatus(running=False, pid=None))
    else:
        adapter, messages = _simulate(offline, monkeypatch, case)
    monkeypatch.setattr(adapter, 'list_google_chrome_profiles', lambda: [])
    monkeypatch.setattr(adapter, 'get_worker_schedule_status_cached', lambda **kwargs: {'enabled': False})
    overview = adapter.get_profile_overview('alpha', compact=True)
    history = profile_activity(adapter, 'alpha')
    report = DiagnosticService(adapter).collect('alpha', include_schedule=False)
    diagnostics = adapter.diagnostics()
    row, = history['runs']
    technical, = diagnostics['recent_attempts']
    assert technical['outcome'] == row['outcome'] and technical['at'] == row['at']
    with desktop_page() as (page, calls, diag):
        page.set_default_timeout(4500)
        page.set_viewport_size({'width': width, 'height': 720})
        page.emulate_media(reduced_motion='reduce')
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        page.evaluate('theme => { state.autoRefresh = false; applyTheme(theme); }', theme)
        diag.update(recent_attempts=diagnostics['recent_attempts'], run_history=diagnostics['run_history'])
        page.route('**/api/profile-overview?**', lambda r: r.fulfill(json={'ok': True, 'data': overview}))
        page.route('**/api/run-activity?**', lambda r: r.fulfill(json={'ok': True, 'data': history}))
        page.route('**/api/checks?**', lambda r: r.fulfill(json={'ok': True, 'data': report}))
        page.evaluate('refresh({full:true})')
        page.wait_for_selector('#home-last-result[data-run="' + row['run_id'] + '"]')
        assert expected in page.inner_text('#home-last-result')
        assert page.locator('#home-earlier .prior-run').count() == 0
        assert 'Запустить' in page.text_content('#launch-selected')
        assert page.get_attribute('#home-current-state', 'data-running') == 'false'
        assert bool(page.text_content('#home-notification')) == bool(messages)
        when = page.evaluate('at => formatDate(at)', row['at'])
        assert when in page.inner_text('#home-last-meta')
        if case == 'partial':
            assert '1 из 2' in page.inner_text('#home-last-meta')
        if case.endswith('_write_failed'):
            warning = row['outcome']['warning']
            assert warning in page.inner_text('#home-last-meta')
        page.click('#home-last-result')
        page.wait_for_selector('.run-entry[open]')
        if case.endswith('_write_failed'):
            page.select_option('#runs-filter', 'problem')
            assert page.locator('.run-entry').count() == 1
            assert page.inner_text('.run-body').count(warning) == 1
        for _ in range(2):
            page.evaluate('loadLogs()')
            assert page.locator('.run-entry').count() == 1
            assert expected in page.inner_text('.run-entry summary')
            assert when in page.inner_text('.run-body')
            assert page.locator('.run-target').count() == len(row['targets'])
            if row['reason']:
                assert page.inner_text('.run-body').count(row['reason']) == 1
        page.click('[data-view="diagnostics"]')
        card = page.locator('[data-check-key="delivery"]')
        card.wait_for()
        assert row['outcome']['label'] in card.inner_text() and when in card.inner_text()
        assert page.locator('#run-history .history-item').count() == 1
        assert row['outcome']['label'] in page.text_content('#run-history')
        assert not any(method == 'POST' for method, *_ in calls)



@pytest.mark.parametrize(('case', 'expected'), [
    ('guard_write_failed', 'Не удалось сохранить отметку'),
    ('stop_requested', 'Запуск остановлен до отправки сообщения.'),
    ('cooldown', 'Пауза между отправками.'),
    ('delivery_unconfirmed', 'TikTok не подтвердил доставку.'),
    ('partial', 'TikTok отклонил отправку.'),
    ('dry_run', 'Проверка без отправки завершена.'),
])
def test_worker_journal_keeps_a_single_readable_result_for_each_recipient(offline, monkeypatch, case, expected):
    from yara_app.journal_writer import JournalHandler

    adapter = offline[0]
    path = adapter.log_files('alpha')['log']
    logger = logging.Logger('test-attempt', logging.INFO)
    logger.addHandler(JournalHandler(path))
    monkeypatch.setattr(worker, 'logger', logger)
    _simulate(offline, monkeypatch, case)
    before = path.read_text(encoding='utf8')
    assert before.count(expected) == 1
    assert 'test refusal' not in before and 'stop_requested' not in before
    if case == 'partial':
        assert before.count('TikTok принял сообщение') == 1
        assert before.count('Итог запуска.') == 1
    if case == 'cooldown':
        assert 'Все адресаты на паузе' not in before
    for _ in range(2):
        adapter.get_profile_overview('alpha', compact=True)
        profile_activity(adapter, 'alpha')
        _attempt(adapter)
    assert path.read_text(encoding='utf8') == before


@pytest.mark.parametrize(('stage', 'error'), [
    ('before_chat', 'Нет подключения к сети'),
    ('after_chat', 'Нет подключения к сети'),
    ('service_error', 'HTTP 503'),
    ('connection_reset', 'Не удалось открыть сообщения TikTok'),
    ('refresh_503', 'HTTP 503'),
    ('refresh_reset', 'Не удалось обновить сообщения'),
    ('refresh_alert', 'Не удалось обновить сообщения'),
    ('refresh_pending', 'Не удалось дождаться обновления'),
])
def test_dry_run_rejects_unavailable_inbox_then_recovers(offline, monkeypatch, stage, error):
    from tests.worker.fixtures import seed_inbox
    from yara_app.journal_writer import JournalHandler

    if not BROWSERS.exists():
        pytest.skip('local Chromium not installed')
    from playwright.sync_api import sync_playwright

    adapter, _, messages, launches = offline
    journal = adapter.log_files('alpha')['log']
    logger = logging.Logger('test-offline-check', logging.INFO)
    logger.addHandler(JournalHandler(journal))
    monkeypatch.setattr(worker, 'logger', logger)
    worker.control_store.load_state().dry_run = True
    adapter.update_control_state({'dry_run': True})
    monkeypatch.setattr(adapter, 'get_telegram_bot_status', lambda: WorkerStatus(False, None))
    monkeypatch.setattr(worker, 'require_work_session', _require_work_session)
    monkeypatch.setattr(worker, 'detect_captcha', lambda *_a, **_kw: {'found': False})
    monkeypatch.setattr(worker, 'is_logged_in', lambda tab: tab.locator('#rows').is_visible())
    monkeypatch.setattr(worker, 'send_message', lambda *_a, **_kw: pytest.fail('unexpected submission'))
    monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(BROWSERS))

    refresh = stage.startswith('refresh_')
    online = refresh or stage in ('service_error', 'connection_reset')
    monkeypatch.setattr(messenger, 'MESSAGES_URL', 'https://inbox.invalid/messages')

    pending = []

    def service(route):
        if route.request.url == 'https://inbox.invalid/api/messages/list?example=private-value':
            if not messages and stage == 'refresh_pending':
                pending.append(route)
                return
            if not messages and stage == 'refresh_reset':
                return route.abort('connectionreset')
            return route.fulfill(status=503 if not messages and stage == 'refresh_503' else 200, json={})
        if route.request.url != messenger.MESSAGES_URL:
            return route.abort()
        if not messages and stage == 'connection_reset':
            return route.abort('connectionreset')
        status = 503 if not messages and stage == 'service_error' else 200
        route.fulfill(status=status, content_type='text/html', body='<main></main>')

    def inbox(tab):
        if online:
            assert tab.evaluate('navigator.onLine') is True
            messenger.goto_inbox(tab, timeout=3000)
        seed_inbox(tab, title='alice', handle='alice')
        if not messages and stage == 'before_chat':
            tab.context.set_offline(True)

    def chat(tab, *args):
        opened = messenger.open_chat_by_list(tab, *args)
        if not messages and stage == 'after_chat':
            tab.context.set_offline(True)
        if refresh:
            assert opened and tab.evaluate('navigator.onLine')
            if stage == 'refresh_pending' and not messages:
                with tab.expect_request('**/api/messages/list?*'):
                    tab.evaluate("""() => { void fetch('/api/messages/list?example=private-value').catch(() => null); }""")
                return opened
            status = tab.evaluate('''async () => {
                const thread = document.querySelector('#thread');
                thread.insertAdjacentHTML('beforeend', '<p>Failed to load messages</p>' +
                    '<div hidden role="alert">Network error</div>' +
                    '<div style="opacity:0" role="status">Network error</div>' +
                    '<div role="log"><p role="status">Failed to load messages</p></div>');
                await fetch('/api/avatar').catch(() => null);
                await fetch('https://unrelated.invalid/api/messages/list').catch(() => null);
                return fetch('/api/messages/list?example=private-value').then(r => r.status).catch(() => 0);
            }''')
            if not messages and stage == 'refresh_alert':
                tab.evaluate('''() => document.querySelector('#thread').insertAdjacentHTML(
                    'beforeend', '<div role="alert">Не удалось загрузить сообщения. Повторите попытку.</div>')''')
            expected = {'refresh_reset': 0, 'refresh_503': 503, 'refresh_alert': 200}
            assert status == (200 if messages else expected[stage])
        return opened

    monkeypatch.setattr(worker, 'open_messages', inbox)
    monkeypatch.setattr(worker, 'open_chat_by_list', chat)
    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(headless=True, args=['--disable-background-networking'])
        page = browser.new_page()
        page.route('**/*', service)
        monkeypatch.setattr(worker, 'open_logged_in_work_browser', lambda _: (True, object(), page))
        worker.check_tiktok_streak()
        assert adapter.get_current_run_snapshot('alpha')['reason'] == 'inbox_unavailable'
        if not online:
            assert page.evaluate('navigator.onLine') is False
            assert page.evaluate('window.opened') == int(stage == 'after_chat')
        first, = profile_activity(adapter, 'alpha')['runs']
        diagnosis = _attempt(adapter)
        assert first['outcome']['code'] == diagnosis['outcome'] == 'failed'
        assert 'сообщен' in first['reason'] and 'соединение' in diagnosis['details']
        assert error in messages[0] and 'Проверено чатов' not in messages[0]
        assert not (worker.PATHS.state_dir / 'session_import_required.json').exists()
        assert adapter.queue_snapshot('alpha')['ready_count'] == 1

        if pending:
            pending[0].abort('connectionreset')
        if online and not refresh:
            # A reset can still be navigating to Chromium's error document.
            page.close()
            page = browser.new_page()
            page.route('**/*', service)
        else:
            page.context.set_offline(False)
        worker.check_tiktok_streak()
        assert page.evaluate('[navigator.onLine, window.opened]') == [True, 1]
        browser.close()

    latest, previous = profile_activity(adapter, 'alpha')['runs']
    diagnosis = _attempt(adapter)
    assert previous['outcome'] == first['outcome']
    assert latest['outcome']['code'] == diagnosis['outcome'] == 'skipped'
    assert 'без отправки' in diagnosis['details']
    assert adapter.get_current_run_snapshot('alpha')['reason'] == 'dry_run'
    assert len(messages) == 2 and 'Проверено чатов: 1 из 1' in messages[1]
    log = journal.read_text(encoding='utf8')
    assert log.count(error) == log.count('Проверка без отправки завершена.') == 1
    assert 'private-value' not in log + str(messages) + str(first)
    assert not launches and worker.store.get_last_send_at('alice') is None
    assert not worker.target_guard_path('alice').exists()


@pytest.mark.parametrize('stage', ['refresh', 'offline', 'notice'])
def test_outage_after_typing_releases_unused_guard(offline, monkeypatch, stage):
    from tests.worker.fixtures import seed_inbox

    if not BROWSERS.exists():
        pytest.skip('local Chromium not installed')
    from playwright.sync_api import sync_playwright

    adapter, _, messages, launches = offline
    monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(BROWSERS))
    monkeypatch.setattr(messenger, 'MESSAGES_URL', 'https://inbox.invalid/messages')

    def service(route):
        if route.request.url == messenger.MESSAGES_URL:
            return route.fulfill(status=200, content_type='text/html', body='<main></main>')
        if route.request.url == 'https://inbox.invalid/api/conversation/history':
            return route.fulfill(status=503, json={})
        return route.abort()

    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(headless=True, args=['--disable-background-networking'])
        tab = browser.new_page()
        tab.route('**/*', service)
        tab.goto(messenger.MESSAGES_URL)
        seed_inbox(tab, title='alice', handle='alice')
        assert messenger.open_chat_by_list(tab, 'alice')
        tab.evaluate("""() => {
            window.attempts = 0;
            document.addEventListener('keydown', e => { if (e.key === 'Enter') window.attempts++; });
        }""")
        original = tab.keyboard.insert_text
        typed = []

        def insert(value):
            original(value)
            typed.append(value)
            if stage == 'refresh':
                tab.evaluate("fetch('/api/conversation/history').then(r => r.status)")
            elif stage == 'offline':
                tab.context.set_offline(True)
            else:
                tab.evaluate("""document.querySelector('#thread').insertAdjacentHTML(
                    'beforeend', '<div role="status">Failed to load messages.</div>')""")

        monkeypatch.setattr(tab.keyboard, 'insert_text', insert)
        monkeypatch.setattr(worker, 'open_logged_in_work_browser', lambda _: (True, object(), tab))
        worker.check_tiktok_streak()
        assert typed == ['hello'] and tab.evaluate('window.attempts') == 0
        assert tab.locator(messenger.EDITOR_SELECTOR).text_content() == ''
        assert adapter.get_current_run_snapshot('alpha')['reason'] == 'inbox_unavailable'
        assert not worker.target_guard_path('alice').exists()
        assert adapter.queue_snapshot('alpha')['ready_count'] == 1
        assert len(messages) == 1 and not launches
        browser.close()


@pytest.mark.parametrize('fault', [503, 429, 'disconnect'])
def test_unavailable_inbox_preserves_existing_login_and_reports_service_failure(offline, monkeypatch, fault):
    adapter, _, messages, _ = offline
    state = worker.PATHS.state_dir
    state.mkdir(parents=True, exist_ok=True)
    validation = state / 'session_validation.json'
    validation.write_text('{"valid":true,"checked_at":10}')
    worker.PATHS.user_data_dir = state.parent / 'browser/user_data'
    monkeypatch.setattr(worker, 'AUTH_BACKOFF_FILE', state / 'auth_backoff.json')
    monkeypatch.setattr(worker, 'open_logged_in_work_browser', _open_browser)
    monkeypatch.setattr(worker, 'attach_delivery_tracker', lambda _: None)
    monkeypatch.setattr(worker, 'detect_captcha', lambda *_a, **_kw: {'found': False})
    monkeypatch.setattr(worker, 'wait_for_authenticated_page', lambda _: False)
    monkeypatch.setattr(worker, 'explicitly_logged_out', lambda _: True)
    closed = []

    def goto(*args, **kwargs):
        if fault == 'disconnect':
            raise ConnectionError('transport failure private-trace')
        return SimpleNamespace(status=fault)

    context = SimpleNamespace(pages=[SimpleNamespace(goto=goto)])
    monkeypatch.setattr(worker, 'init_work_browser', lambda *_: context)
    monkeypatch.setattr(worker, 'safe_close_context', lambda *_: closed.append(True))
    worker.check_tiktok_streak()
    current = adapter.get_current_run_snapshot('alpha')
    row, = profile_activity(adapter, 'alpha')['runs']
    assert current['reason'] == 'inbox_unavailable'
    assert current['outcome'] == row['outcome'] and row['outcome']['code'] == 'failed'
    assert all('сообщен' in text.lower() and 'войдите' not in text.lower()
               for text in [row['reason'], _attempt_details(current, current['outcome']), messages[-1]])
    probe = worker.run_browser_self_test()
    assert not probe['ok'] and 'сообщен' in probe['error']
    assert not (state / 'session_import_required.json').exists()
    assert validation.read_text() == '{"valid":true,"checked_at":10}'
    assert closed == [True, True] and worker.store.get_last_send_at('alice') is None
    assert 'private-trace' not in str(probe) + str(current) + worker.RUN_HISTORY_FILE.read_text(encoding='utf8')


def test_disconnection_between_recipients_reports_partial_then_only_retries_unsent(offline, monkeypatch):
    adapter, _, messages, _ = offline
    worker.control_store.load_profiles()['alpha'].append({'name': 'bob', 'url': '@bob'})
    calls = []
    attempts = []

    def inbox(*args, **kwargs):
        calls.append(True)
        if len(calls) == 2:
            raise ConnectionError('private-trace')
        return SimpleNamespace(status=200)

    def accepted(*args):
        attempts.append(True)
        return worker.SendReceipt(str(len(attempts)), 'client-2', 'websocket')

    monkeypatch.setattr(worker, 'open_messages', lambda _: messenger.goto_inbox(SimpleNamespace(goto=inbox)))
    monkeypatch.setattr(worker, 'send_message', accepted)
    monkeypatch.setattr(worker.time, 'sleep', lambda _seconds: None)
    worker.check_tiktok_streak()
    row, = profile_activity(adapter, 'alpha')['runs']
    assert row['outcome']['code'] == 'partial'
    assert 'сообщен' in row['reason'] and 'сообщен' in messages[-1]
    assert 'не отправлялись' not in messages[-1]
    assert worker.store.get_last_send_at('alice') and worker.store.get_last_send_at('bob') is None
    worker.check_tiktok_streak()
    assert len(attempts) == 2 and worker.store.get_last_send_at('bob')
    assert not worker.target_delivery_unconfirmed('bob')


@pytest.mark.parametrize('case', ['cooldown', 'dry_run', 'partial', 'delivery_unconfirmed', 'local_state_write_failed'])
def test_whole_attempt_when_history_is_busy(offline, monkeypatch, case):
    from yara_app.journal_feed import journal_feed

    def busy(*_args):
        raise PermissionError('synthetic history lock')

    monkeypatch.setattr(worker, 'append_run_event', busy)
    adapter, messages = _simulate(offline, monkeypatch, case)
    assert not adapter.get_run_history('alpha')
    home = adapter.get_profile_overview('alpha', compact=True)
    saved = home['run']
    row, = profile_activity(adapter, 'alpha')['runs']
    diagnostic = _attempt(adapter)
    assert row['run_id'] == saved['run_id']
    assert diagnostic['outcome'] == saved['outcome']['code']
    assert row['outcome'] == saved['outcome']
    assert row['check'] == saved['dry_run'] == (case == 'dry_run')
    assert row['at'] == diagnostic['attempt_at'] == saved['completed_at']
    assert row['targets'] and home['history_revision'] != 'empty'
    runs = [entry['run'] for entry in journal_feed(adapter, 'alpha')['entries'] if entry['source'] == 'runs']
    assert runs == [row]
    assert len(messages) == (0 if case == 'cooldown' else 1)
    if messages:
        assert time.strftime('%d.%m.%Y %H:%M:%S', time.localtime(row['at'])) in messages[0]
    assert not adapter.get_run_history('alpha')


def test_locked_history_is_recovered_before_the_next_run(offline, monkeypatch):
    from yara_app.run_history import append_run_event

    path = worker.RUN_HISTORY_FILE
    path.mkdir(parents=True, exist_ok=True)
    adapter, messages = _simulate(offline, monkeypatch, 'partial')
    original, = profile_activity(adapter, 'alpha')['runs']
    assert original['outcome']['code'] == 'partial'
    assert len(original['targets']) == 2 and len(messages) == 1
    pending = path.with_name(path.name + '.pending')
    assert pending.stat().st_size
    path.rmdir()
    next_run = {'profile_name': 'alpha', 'status': 'skipped', 'reason': 'cooldown',
                'run_id': 'f' * 32, 'completed_at': original['at'] + 10}
    for name in ('run_state.json', 'run_summary.json'):
        path.with_name(name).write_text(json.dumps(next_run))
    append_run_event(path, {'event': 'run_finished', **next_run})
    assert not pending.stat().st_size
    newest, restored = profile_activity(adapter, 'alpha')['runs']
    assert newest['run_id'] == next_run['run_id']
    assert restored['run_id'] == original['run_id'] and restored['outcome'] == original['outcome']
    assert restored['targets'] == original['targets'] and restored['reports'] == original['reports']
    assert len(messages) == 1


def test_rejected_send_total_is_not_a_second_diagnostic_error(offline, monkeypatch):
    from yara_app.runtime_paths import worker_detail_logger

    adapter = offline[0]
    path = adapter.log_files('alpha')['worker_stdout']
    monkeypatch.delenv('YARA_WORKER_CAPTURED', raising=False)
    monkeypatch.setattr(worker, 'detail_logger', worker_detail_logger(path))
    _simulate(offline, monkeypatch, 'send_rejected')
    lines = [line for line in path.read_text('utf8').splitlines() if '[ERROR]' in line]
    assert len(lines) == 2, lines
    assert adapter.diagnostics()['health']['log_summary']['worker']['errors'] == 1, lines
