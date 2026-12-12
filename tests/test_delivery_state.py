from __future__ import annotations

import json
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

import yara_app.tiktok_checker as checker
from yara_app.delivery import DeliveryRejected, DeliveryUnconfirmed, SendNotAttempted, SendReceipt
from yara_app.project_adapter import ProjectAdapter
from yara_app.ttbot.models import RunSummary, Target, safe_name_key


@pytest.fixture
def dispatch(tmp_path, monkeypatch):
    state = tmp_path / 'state'
    state.mkdir()
    writes = []
    notifications = []
    monkeypatch.setattr(checker, 'PATHS', SimpleNamespace(state_dir=state))
    monkeypatch.setattr(checker, 'TARGET_GUARD_DIR', state / 'target_send_guards')
    monkeypatch.setattr(checker, '_write_run_state', lambda **_k: None)
    monkeypatch.setattr(checker, '_append_run_history', lambda *_a, **_k: None)
    monkeypatch.setattr(checker, 'timed_phase', lambda *_a, **_k: nullcontext())
    monkeypatch.setattr(checker, 'open_messages', lambda _p: None)
    monkeypatch.setattr(checker, 'require_work_session', lambda _p: None)
    monkeypatch.setattr(checker, 'open_chat_by_list', lambda *_a: True)
    monkeypatch.setattr(checker, 'explicitly_logged_out', lambda _p: False)
    monkeypatch.setattr(checker, 'control_store', SimpleNamespace(load_state=lambda: SimpleNamespace(dry_run=False)))
    monkeypatch.setattr(checker, 'message_selector', SimpleNamespace(next=lambda: 'hello'))
    monkeypatch.setattr(checker.time, 'sleep', lambda _s: None)
    monkeypatch.setattr(checker, 'store', SimpleNamespace(
        get_cooldown_status=lambda _n: SimpleNamespace(allowed=True),
        mark_sent_now=lambda _n: writes.append('cooldown'),
        update_streak_stats=lambda _n: writes.append('streak') or SimpleNamespace(current_count=1, is_new_day=True),
        get_streak_count=lambda _n: 0,
    ))
    monkeypatch.setattr(checker, 'tg', SimpleNamespace(send_target_success=lambda **_k: notifications.append('success')))
    return writes, notifications


@pytest.mark.parametrize('outcome', [None, DeliveryUnconfirmed('no ack'), DeliveryRejected('rejected')])
def test_no_receipt_cannot_advance_timer_streak_or_success(dispatch, monkeypatch, outcome):
    writes, notifications = dispatch
    def send(*_a):
        if isinstance(outcome, Exception):
            raise outcome
        return outcome
    monkeypatch.setattr(checker, 'send_message', send)
    summary = RunSummary('test', 1)
    checker.process_target(object(), Target('alice'), summary)
    assert writes == notifications == []
    assert summary.success_count == 0
    assert summary.failed_count == 1


def test_real_receipt_is_required_before_advancing_state(dispatch, monkeypatch):
    writes, notifications = dispatch
    monkeypatch.setattr(checker, 'send_message', lambda *_a: SendReceipt('123456', 'client-1', 'websocket'))
    summary = RunSummary('test', 1)
    checker.process_target(object(), Target('alice'), summary)
    assert writes == ['cooldown', 'streak']
    assert notifications == []  # Worker reports once, after the browser closes.
    assert summary.to_dict()['results'][0]['confirmation'] == 'server_ack'


@pytest.mark.parametrize('confirmed', [True, False])
def test_telegram_manual_send_ignores_cooldown_but_changes_state_only_after_ack(dispatch, monkeypatch, confirmed):
    writes, _notifications = dispatch
    monkeypatch.setattr(checker.sys, 'argv', ['tiktok_checker.py', 'test', '--telegram-manual'])
    monkeypatch.delenv('WORKER_FORCE_SEND_ON_BOOT', raising=False)
    monkeypatch.setattr(checker.store, 'get_cooldown_status', lambda _n: SimpleNamespace(
        allowed=False, hours_passed=0.1, seconds_left=42840))
    monkeypatch.setattr(checker, 'send_message', lambda *_a: SendReceipt('123456', 'client-1', 'websocket') if confirmed else None)
    target = Target('alice')
    summary = RunSummary('test', 1)
    assert checker.ready_targets_for_run([target], summary) == [target]
    assert writes == []
    checker.process_target(object(), target, summary)
    assert writes == (['cooldown', 'streak'] if confirmed else [])
    assert summary.success_count == int(confirmed)


def test_telegram_manual_send_cannot_bypass_unknown_delivery(dispatch, monkeypatch):
    monkeypatch.setattr(checker.sys, 'argv', ['tiktok_checker.py', 'test', '--telegram-manual'])
    assert checker.acquire_target_send_guard('alice')[0]
    summary = RunSummary('test', 1)
    assert checker.ready_targets_for_run([Target('alice')], summary) == []
    assert summary.results[0].reason == 'delivery_unconfirmed'


def test_telegram_manual_send_cannot_repeat_recent_confirmed_send(dispatch, monkeypatch):
    monkeypatch.setattr(checker.sys, 'argv', ['tiktok_checker.py', 'test', '--telegram-manual'])
    monkeypatch.setattr(checker.store, 'get_cooldown_status', lambda _n: SimpleNamespace(
        allowed=False, hours_passed=0.1, seconds_left=42840))
    assert checker.acquire_target_send_guard('alice')[0]
    checker.mark_target_guard_sent('alice')
    monkeypatch.setattr(checker, 'send_message', lambda *_a: pytest.fail('duplicate sent'))
    summary = RunSummary('test', 1)
    checker.process_target(object(), Target('alice'), summary)
    assert summary.success_count == 0
    assert dispatch[0] == []


@pytest.mark.parametrize('screenshot_fails', [False, True])
def test_modal_error_is_preserved_with_optional_screenshot(dispatch, tmp_path, monkeypatch, screenshot_fails):
    artifacts = tmp_path / 'artifacts'
    monkeypatch.setattr(checker.PATHS, 'artifacts_dir', artifacts, raising=False)
    original = 'Всплывающее окно перекрывает чат. Отправка не начиналась. sessionid=secret'
    def blocked(*_a):
        raise SendNotAttempted(original)
    monkeypatch.setattr(checker, 'open_chat_by_list', blocked)
    monkeypatch.setattr(checker, 'send_message', lambda *_a: pytest.fail('message sent despite modal'))
    class Preview:
        def set_content(self, html, **kwargs):
            assert 'Network error' in html

        def screenshot(self, **kwargs):
            if screenshot_fails:
                raise RuntimeError('preview closed')
            return b'\x89PNG\r\n\x1a\nimage'

        def close(self):
            pass

    dialog = SimpleNamespace(count=lambda: 1, locator=lambda *_a: SimpleNamespace(count=lambda: 0),
                             inner_text=lambda **_kw: 'Network error')
    browser = SimpleNamespace(new_page=lambda **_kw: Preview())
    page = SimpleNamespace(locator=lambda *_a: dialog, context=SimpleNamespace(browser=browser),
                           screenshot=lambda **_kw: pytest.fail('private page captured'))
    summary = RunSummary('test', 1)
    checker.process_target(page, Target('alice'), summary)
    dialog.inner_text = lambda **_kw: 'Network error\nprivate chat'
    assert checker.capture_notice(page, 'chat_blocked') is None
    result = summary.to_dict()['results'][0]
    assert result['reason'] == 'chat_blocked'
    assert 'Всплывающее окно' in result['error']
    assert 'secret' not in result['error']
    assert bool(result['screenshot_path']) is not screenshot_fails
    assert dispatch[0] == []


def test_unknown_send_stays_blocked_after_guard_ttl_and_can_be_reviewed(dispatch, tmp_path, monkeypatch):
    monkeypatch.setattr(checker, 'send_message', lambda *_a: None)
    checker.process_target(object(), Target('alice'), RunSummary('test', 1))
    path = checker.target_guard_path('alice')
    data = json.loads(path.read_text())
    data['started_at'] = 1
    path.write_text(json.dumps(data))
    assert checker.acquire_target_send_guard('alice')[0] is False
    summary = RunSummary('test', 1)
    assert checker.ready_targets_for_run([Target('alice')], summary) == []
    assert summary.results[0].reason == 'delivery_unconfirmed'


def test_adapter_exposes_unknown_delivery_and_explicit_review_clears_only_guard(tmp_path):
    adapter = ProjectAdapter(tmp_path)
    state = adapter._get_profile_state_dir('alpha')
    guard = state / 'target_send_guards' / f'{safe_name_key("alice")}.json'
    guard.parent.mkdir(parents=True)
    guard.write_text(json.dumps({'status': 'unconfirmed'}))
    assert adapter.get_target_state('alice', 'alpha')['delivery_unconfirmed'] is True
    assert adapter.get_target_state('alice', 'alpha')['ready'] is False
    with pytest.raises(ValueError, match='проверьте чат'):
        adapter.reset_target_cooldown('alice', 'alpha')
    revision = adapter.get_target_state('alice', 'alpha')['guard_revision']
    assert adapter.reset_target_cooldown('alice', 'alpha', reviewed_guard=revision) == (1, str(guard))
    assert not guard.exists()


def test_dry_run_does_not_count_as_a_sent_message(dispatch, monkeypatch):
    monkeypatch.setattr(checker, 'control_store', SimpleNamespace(load_state=lambda: SimpleNamespace(dry_run=True)))
    monkeypatch.setattr(checker, 'send_message', lambda *_a: pytest.fail('dry run must not send'))
    summary = RunSummary('test', 1)
    checker.process_target(object(), Target('alice'), summary)
    assert summary.success_count == 0
    assert summary.skipped_count == 1


def test_dm_list_receives_unique_identity_before_profile_fallback(dispatch, monkeypatch):
    checked = []
    monkeypatch.setattr(checker, 'open_chat_by_list', lambda _page, name, url: checked.append((name, url)) or True)
    monkeypatch.setattr(checker, 'open_chat_by_profile', lambda *_a: pytest.fail('verified DM list must be preferred'))
    monkeypatch.setattr(checker, 'send_message', lambda *_a: SendReceipt('123', 'client-1', 'websocket'))
    checker.process_target(object(), Target('alice', 'https://www.tiktok.com/@unique-alice'), RunSummary('test', 1))
    assert checked == [('alice', 'https://www.tiktok.com/@unique-alice')]


def test_unverified_dm_list_falls_back_to_configured_profile(dispatch, monkeypatch):
    monkeypatch.setattr(checker, 'open_chat_by_list', lambda *_a: False)
    opened = []
    monkeypatch.setattr(checker, 'open_chat_by_profile', lambda _page, url: opened.append(url) or True)
    monkeypatch.setattr(checker, 'send_message', lambda *_a: SendReceipt('123', 'client-1', 'websocket'))
    checker.process_target(object(), Target('alice', 'https://www.tiktok.com/@unique-alice'), RunSummary('test', 1))
    assert opened == ['https://www.tiktok.com/@unique-alice']


def test_blocked_chat_does_not_send_or_navigate_around_modal(dispatch, monkeypatch):
    def blocked(*_a):
        raise SendNotAttempted('TikTok modal requires manual action')
    monkeypatch.setattr(checker, 'open_chat_by_list', blocked)
    monkeypatch.setattr(checker, 'open_chat_by_profile', lambda *_a: pytest.fail('do not navigate around a blocking modal'))
    monkeypatch.setattr(checker, 'send_message', lambda *_a: pytest.fail('blocked chat must not send'))
    summary = RunSummary('test', 1)
    checker.process_target(object(), Target('alice', 'https://www.tiktok.com/@alice'), summary)
    assert summary.results[0].reason == 'chat_blocked'


@pytest.mark.parametrize('exception', [checker.AuthSessionUnavailable, checker.AuthCheckInconclusive])
def test_auth_error_is_not_hidden_as_a_missing_chat(dispatch, monkeypatch, exception):
    def fail(*_args):
        raise exception('session check failed')
    monkeypatch.setattr(checker, 'open_chat_by_list', fail)
    with pytest.raises(exception):
        checker.process_target(object(), Target('alice'), RunSummary('test', 1))


def test_unexpected_send_error_remains_blocked_after_restart(dispatch, monkeypatch):
    def fail(*_args):
        raise RuntimeError('connection closed after click')
    monkeypatch.setattr(checker, 'send_message', fail)
    checker.process_target(object(), Target('alice'), RunSummary('test', 1))
    assert checker.target_delivery_unconfirmed('alice')
    assert not checker.acquire_target_send_guard('alice')[0]


def test_confirmed_send_with_failed_cooldown_write_keeps_no_retry_guard(dispatch, monkeypatch):
    monkeypatch.setattr(checker, 'send_message', lambda *_a: SendReceipt('123', 'client-1', 'websocket'))
    def fail(*_args):
        raise PermissionError('disk busy')
    monkeypatch.setattr(checker.store, 'mark_sent_now', fail)
    summary = RunSummary('test', 1)
    checker.process_target(object(), Target('alice'), summary)
    assert summary.success_count == 1 and summary.failed_count == 0
    assert summary.results[0].reason == 'local_state_write_failed'
    assert checker.target_delivery_unconfirmed('alice')


def test_target_processing_does_not_contact_telegram_while_browser_is_open(dispatch, monkeypatch):
    monkeypatch.setattr(checker, 'send_message', lambda *_a: SendReceipt('123', 'client-1', 'websocket'))
    def fail(**_kwargs):
        raise OSError('Telegram unavailable')
    monkeypatch.setattr(checker.tg, 'send_target_success', fail)
    summary = RunSummary('test', 1)
    checker.process_target(object(), Target('alice'), summary)
    assert summary.success_count == 1 and summary.failed_count == 0


@pytest.mark.parametrize('bad', ['{', '[]', '{}', '{"status":"sent","started_at":"nan"}'])
def test_incomplete_guard_blocks_and_old_review_cannot_unlock_new_attempt(tmp_path, monkeypatch, bad):
    adapter = ProjectAdapter(tmp_path)
    folder = adapter._get_profile_state_dir('alpha') / 'target_send_guards'
    folder.mkdir(parents=True)
    monkeypatch.setattr(checker, 'TARGET_GUARD_DIR', folder)
    guard = checker.target_guard_path('alice')
    guard.write_text(bad)
    state = adapter.get_target_state('alice', 'alpha')
    assert not state['ready'] and state['delivery_unconfirmed']
    assert checker.target_delivery_unconfirmed('alice')
    assert checker.acquire_target_send_guard('alice')[1]['reason'] == 'delivery_unconfirmed'
    guard.write_text('{"status":"unconfirmed","started_at":123}')
    with pytest.raises(ValueError, match='проверьте чат'):
        adapter.reset_target_cooldown('alice', 'alpha', reviewed_guard=state['guard_revision'])
    assert guard.exists()


def test_connectivity_uses_tiktok_and_accepts_http_response(monkeypatch):
    def head(request, timeout):
        assert request.full_url == 'https://www.tiktok.com/' and request.get_method() == 'HEAD'
        raise checker.urllib.error.HTTPError(request.full_url, 405, 'Method not allowed', {}, None)
    monkeypatch.setattr(checker.urllib.request, 'urlopen', head)
    assert checker.wait_for_internet()


@pytest.mark.parametrize('flag', ['paused', 'stop_requested', 'dry_run'])
def test_stop_during_navigation_or_original_check_mode_blocks_send(dispatch, monkeypatch, flag):
    state = SimpleNamespace(dry_run=False)
    monkeypatch.setattr(checker.control_store, 'load_state', lambda: state)
    def open_chat(*args):
        if flag != 'dry_run':
            setattr(state, flag, True)
        return True
    monkeypatch.setattr(checker, 'open_chat_by_list', open_chat)
    monkeypatch.setattr(checker, 'send_message', lambda *_a: pytest.fail('must not send'))
    summary = RunSummary('test', 1, dry_run=flag == 'dry_run')
    checker.process_target(object(), Target('alice'), summary)
    assert summary.results[0].reason == flag
    assert checker.final_run_status(summary) == ('skipped' if flag == 'dry_run' else 'stopped')
    assert not checker.target_guard_path('alice').exists()


def test_ack_and_skipped_is_partial():
    summary = RunSummary('test', 2)
    summary.add_result(target='a', success=True, confirmation='server_ack')
    summary.add_result(target='b', success=False, skipped=True, reason='cooldown')
    assert checker.final_run_status(summary) == 'partial'


def test_recent_confirmation_matches_desktop_and_preflight_after_reset(tmp_path, monkeypatch, dispatch):
    adapter = ProjectAdapter(tmp_path)
    folder = adapter._get_profile_state_dir('alpha') / 'target_send_guards'
    monkeypatch.setattr(checker, 'TARGET_GUARD_DIR', folder)
    monkeypatch.setattr(checker, 'TARGET_SEND_GUARD_SECONDS', 300)
    monkeypatch.setenv('TIKTOK_TARGET_GUARD_SECONDS', '300')
    monkeypatch.setattr(checker.time, 'time', lambda: 1000)
    checker.mark_target_guard_sent('alice')
    state = adapter.get_target_state('alice', 'alpha', cooldown_hours=12)
    assert not state['ready'] and state['cooldown_left_s'] == 300
    summary = RunSummary('alpha', 1)
    assert checker.ready_targets_for_run([Target('alice')], summary) == []
    assert summary.results[0].reason == 'recent_guard'
    monkeypatch.setattr(checker.time, 'time', lambda: 1300)
    assert adapter.get_target_state('alice', 'alpha', cooldown_hours=12)['ready']
    assert checker.ready_targets_for_run([Target('alice')], RunSummary('alpha', 1))


@pytest.mark.parametrize('bad', ['not-a-time', 'nan', 'inf', '1e100', '-1'])
def test_bad_send_time_blocks_only_affected_recipient(tmp_path, monkeypatch, bad):
    adapter = ProjectAdapter(tmp_path)
    folder = adapter._get_profile_state_dir('alpha')
    monkeypatch.setattr(checker, 'store', checker.StateStore(folder, cooldown_hours=12))
    monkeypatch.setattr(checker, 'TARGET_GUARD_DIR', folder / 'target_send_guards')
    monkeypatch.setattr(checker, '_append_run_history', lambda *_a, **_kw: None)
    stamp = folder / f'last_send_{safe_name_key("alice")}.txt'
    stamp.write_text(bad)
    state = adapter.get_target_state('alice', 'alpha')
    assert not state['ready'] and state['delivery_unconfirmed']
    summary = RunSummary('alpha', 2)
    ready = checker.ready_targets_for_run([Target('alice'), Target('bob')], summary)
    assert [t.name for t in ready] == ['bob']
    assert summary.results[0].reason == 'delivery_unconfirmed'
    with pytest.raises(ValueError, match='проверьте чат'):
        adapter.reset_target_cooldown('alice', 'alpha')
    adapter.reset_target_cooldown('alice', 'alpha', reviewed_guard=state['guard_revision'])
    assert not stamp.exists()


def test_old_ui_timestamp_and_streak_match_worker(tmp_path):
    adapter = ProjectAdapter(tmp_path)
    target = 'er\u200b.mine'
    folder = adapter._get_profile_state_dir('alpha')
    store = checker.StateStore(folder, cooldown_hours=12)
    paths = adapter._iter_target_state_paths(target, 'alpha')
    assert len(paths['stats']) == 3
    paths['last_send'][2].write_text('123.5')
    paths['stats'][2].write_text('17|2026-01-01')
    state = adapter.get_target_state(target, 'alpha')
    assert store.get_last_send_at(target) == state['last_send_at'] == 123.5
    assert store.get_streak_count(target) == state['streak_count'] == 17
