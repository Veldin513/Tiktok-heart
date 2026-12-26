from __future__ import annotations

import io
import json
import os
import time
import urllib.error
from types import SimpleNamespace

import pytest

from tests.support.project import write_telegram_lock
from yara_app.interactive_login import LoginSession
from yara_app.native_login import LOGIN_PENDING, read_login_attempt
from yara_app.notifications import notify_worker_result
from yara_app.project_adapter import ProjectAdapter, WorkerStatus
from yara_app.telegram_control_bot import TelegramAPI, TelegramControlBot
from yara_app.telegram_errors import TelegramAPIError
from yara_app.telegram_profiles import profile_token
from yara_app.telegram_setup import TelegramSetup
from yara_app.ttbot import models

TOKEN = '123456789:' + 'test_key_' * 5


class FakeAPI:
    def __init__(self):
        self.messages = []
        self.answers = []

    def send_message(self, chat_id, text, reply_markup=None):
        self.messages.append((chat_id, text, reply_markup))
        return {'message_id': len(self.messages)}

    def edit_message_text(self, chat_id, message_id, text, reply_markup=None):
        return self.send_message(chat_id, text, reply_markup)

    def answer_callback(self, query_id, text=None):
        self.answers.append((query_id, text))


def message(user_id, text, username='person'):
    return {'message': {'chat': {'id': user_id, 'type': 'private'},
                        'from': {'id': user_id, 'username': username}, 'text': text}}


def callback(user_id, data):
    return {'callback_query': {'id': 'query', 'data': data,
            'message': {'chat': {'id': user_id, 'type': 'private'}, 'message_id': 1}}}


@pytest.fixture
def bot(tmp_path):
    adapter = ProjectAdapter(tmp_path)
    adapter.ensure_runtime_files()
    adapter.telegram_config_path.write_text(json.dumps({'token': TOKEN, 'allowed_chat_ids': [100, 200, 300],
                                                       'admin_chat_ids': [100]}))
    bot = TelegramControlBot(tmp_path)
    bot.api = FakeAPI()
    bot.process_update(message(200, '/start', 'alice'))
    bot.process_update(message(300, '/start', 'bob'))
    return bot


def start_data(bot, user, key):
    profile = next(p for p in bot.adapter.get_profiles() if p.key == key)
    bot._send_profile_panel(user, profile)
    return button_data(bot, ':start:')


def show_pending_login(bot, key, **data):
    pending = bot.adapter._bot_profile_root(key) / 'browser' / LOGIN_PENDING
    pending.parent.mkdir(parents=True, exist_ok=True)
    pending.write_text(json.dumps(data))
    bot.process_update(callback(200, f'p:{profile_token(key)}:open'))
    return pending


def owned_key(bot, user_id):
    return next(key for key, ids in bot.settings.profile_owners.items() if user_id in ids)


def add_recipient(bot, user_id, username):
    key = owned_key(bot, user_id)
    bot.process_update(callback(user_id, f'p:{profile_token(key)}:target:0'))
    bot.process_update(message(user_id, '@' + username))
    return key


def test_personal_text_is_isolated_and_ownership_rechecked_on_submit(bot):
    alice, bob = owned_key(bot, 200), owned_key(bot, 300)
    before = bot.adapter.get_profile_messages(bob)
    bot.process_update(callback(200, f'p:{profile_token(alice)}:messages'))
    bot.process_update(message(200, 'My own text'))
    assert bot.adapter.get_profile_messages(alice)['text'] == 'My own text'
    assert bot.adapter.get_profile_messages(bob) == before
    bot.process_update(callback(200, f'p:{profile_token(bob)}:messages'))
    assert bot.adapter.get_profile_messages(bob) == before
    bot.process_update(callback(200, f'p:{profile_token(alice)}:messages'))
    config = json.loads(bot.adapter.telegram_config_path.read_text())
    config['allowed_chat_ids'].remove(200)
    bot.adapter.telegram_config_path.write_text(json.dumps(config))
    bot.process_update(message(200, 'No longer allowed'))
    assert bot.adapter.get_profile_messages(alice)['text'] == 'My own text'


def test_duplicate_recipient_hides_launch_but_keeps_correction_buttons(bot, monkeypatch):
    key = add_recipient(bot, 200, 'recipient')
    raw = json.loads(bot.adapter.profiles_path.read_text(encoding='utf-8'))
    raw[key]['targets'].append({'name': 'alias', 'url': '@RECIPIENT'})
    bot.adapter.profiles_path.write_text(json.dumps(raw), encoding='utf-8')
    monkeypatch.setattr(bot.adapter, 'profile_login_confirmed', lambda _key: True)
    bot.adapter.set_active_profile_key(key)
    bot.process_update(callback(200, f'p:{profile_token(key)}:open'))
    assert 'Повторяется' in bot.api.messages[-1][1]
    assert not any(':start:' in b['callback_data'] for b in buttons(bot))
    assert button_data(bot, ':remove:1:')
    bot.process_update(callback(100, 'nav:control'))
    assert not any(b['callback_data'].startswith('act:worker:') for b in buttons(bot))


def test_telegram_delete_is_confirmed_and_old_button_cannot_delete_new_recipient(bot):
    key = add_recipient(bot, 200, 'recipient')
    profile = next(p for p in bot.adapter.get_profiles() if p.key == key)
    bot._send_profile_panel(200, profile)
    buttons = [b for row in bot.api.messages[-1][2]['inline_keyboard'] for b in row]
    remove = next(b['callback_data'] for b in buttons if ':remove:' in b['callback_data'])
    bot.process_update(callback(200, remove))
    delete = bot.api.messages[-1][2]['inline_keyboard'][0][0]['callback_data']
    assert next(p for p in bot.adapter.get_profiles() if p.key == key).raw['targets']
    bot.adapter.update_target_recipient(key, 0, '@different', expected_name='recipient', expected_url='https://www.tiktok.com/@recipient')
    bot.process_update(callback(200, delete))
    assert len(next(p for p in bot.adapter.get_profiles() if p.key == key).raw['targets']) == 1


@pytest.mark.parametrize('interruption', ['cancel', 'reinvite', 'new_prompt'])
def test_delete_confirmation_does_not_survive_interruption(bot, interruption):
    key = add_recipient(bot, 200, 'recipient')
    bot.process_update(callback(200, f'p:{profile_token(key)}:open'))
    remove = button_data(bot, ':remove:')
    bot.process_update(callback(200, remove))
    old = button_data(bot, ':delete:')
    if interruption == 'reinvite':
        bot.process_update(message(100, '/revoke 200'))
        bot.process_update(message(100, '/user 200'))
        assert owned_key(bot, 200) == key
    elif interruption == 'cancel':
        bot.process_update(callback(200, f'p:{profile_token(key)}:open'))
    else:
        bot.process_update(callback(200, remove))
        fresh = button_data(bot, ':delete:')
    before = bot.adapter.profiles_path.read_bytes()
    bot.process_update(callback(200, old))
    assert bot.adapter.profiles_path.read_bytes() == before
    if interruption != 'new_prompt':
        bot.process_update(callback(200, remove))
        fresh = button_data(bot, ':delete:')
    assert len(fresh.encode()) <= 64
    bot.process_update(callback(200, fresh))
    assert not next(p for p in bot.adapter.get_profiles() if p.key == key).raw['targets']


def test_profile_disappearing_after_target_removal_does_not_break_callback(bot, monkeypatch):
    from contextlib import contextmanager

    key = add_recipient(bot, 200, 'recipient')
    bot.process_update(callback(200, f'p:{profile_token(key)}:open'))
    bot.process_update(callback(200, button_data(bot, ':remove:')))
    command = button_data(bot, ':delete:')
    change = bot._local_change

    @contextmanager
    def remove_profile_after_unlock(chat_id):
        with change(chat_id):
            yield
        change_profile_access(bot, key, 'deleted')

    monkeypatch.setattr(bot, '_local_change', remove_profile_after_unlock)
    bot.process_update(callback(200, command))
    assert 'недоступен' in bot.api.messages[-1][1]


def test_each_allowed_user_gets_one_profile_with_id_and_nick(bot):
    active = bot.adapter.get_control_state()['active_profile']
    alice = owned_key(bot, 200)
    bob = owned_key(bot, 300)
    assert alice != bob
    profiles = bot.adapter.get_profiles()
    assert '@alice' in next(p.label for p in profiles if p.key == alice)
    assert '200' in alice and '300' in bob
    bot.process_update(message(200, '/start', 'new_nick'))
    assert len(bot.adapter.get_profiles()) == len(profiles)
    assert owned_key(bot, 200) == alice
    assert bot.adapter.get_control_state()['active_profile'] == active


def test_unapproved_user_gets_id_without_profile_or_authorization(bot):
    before = bot.adapter.profiles_path.read_bytes()
    bot.process_update(message(400, '/start', 'stranger'))
    assert bot.adapter.profiles_path.read_bytes() == before
    assert not bot._authorized(400)
    assert '400' in bot.api.messages[-1][1]


@pytest.mark.parametrize('action', ['open', 'login', 'verify', 'cancel_login', 'start', 'stop', 'target:0', 'streak:0'])
def test_user_cannot_use_any_foreign_profile_button(bot, monkeypatch, action):
    key = owned_key(bot, 300)
    for method in ['begin_dedicated_login', 'finish_dedicated_login', 'cancel_dedicated_login',
                   'start_profile_worker', 'stop_profile_worker', 'add_target', 'set_target_streak']:
        monkeypatch.setattr(bot.adapter, method, lambda *_a, **_k: pytest.fail('foreign action executed'))
    before = bot.adapter.profiles_path.read_bytes()
    bot.process_update(callback(200, f'p:{profile_token(key)}:{action}'))
    assert bot.adapter.profiles_path.read_bytes() == before
    assert 'недоступен' in bot.api.messages[-1][1]


def test_unreadable_streak_is_reported_as_unavailable_in_personal_profile(bot):
    key = add_recipient(bot, 200, 'alice_target')
    profile = next(p for p in bot.adapter.get_profiles() if p.key == key)
    stats = bot.adapter._iter_target_state_paths('alice_target', key)['stats'][0]
    stats.parent.mkdir(exist_ok=True, parents=True)
    stats.write_text('broken|2026-03-10')
    bot._send_profile_panel(200, profile)
    _, text, _ = bot.api.messages[-1]
    assert 'серия недоступна' in text and 'None' not in text
    assert stats.read_text() == 'broken|2026-03-10'


def test_only_own_recipient_and_streak_are_changed(bot):
    alice = add_recipient(bot, 200, 'alice_target')
    bob = add_recipient(bot, 300, 'bob_target')
    profiles = {p.key: p for p in bot.adapter.get_profiles()}
    assert profiles[alice].raw['targets'][0]['url'].endswith('/@alice_target')
    assert profiles[bob].raw['targets'][0]['url'].endswith('/@bob_target')
    bot.process_update(callback(200, 'nav:main'))
    bot.process_update(callback(200, button_data(bot, ':streak:0:')))
    bot.process_update(message(200, '321'))
    assert bot.adapter.get_target_state('alice_target', alice)['streak_count'] == 321
    assert bot.adapter.get_target_state('bob_target', bob)['streak_count'] == 0


@pytest.mark.parametrize('operation', ['login', 'verify', 'cancel_login', 'start', 'stop'])
def test_own_profile_operations_keep_exact_profile_key(bot, monkeypatch, operation):
    key = owned_key(bot, 200)
    if operation == 'start':
        key = add_recipient(bot, 200, 'recipient')
        monkeypatch.setattr(bot.adapter, 'profile_login_confirmed', lambda _key: True)
    method = {'login': 'begin_dedicated_login', 'verify': 'finish_dedicated_login',
              'cancel_login': 'cancel_dedicated_login', 'start': 'start_profile_worker',
              'stop': 'stop_profile_worker'}[operation]
    calls = []
    def action(profile, **options):
        calls.append(profile)
        if operation == 'start':
            assert options == {'ignore_cooldown': True, 'requester_id': 200}
        elif operation in {'verify', 'cancel_login'}:
            assert options == {'expected_revision': read_login_attempt(pending)[1]}
        return SimpleNamespace(running=True) if operation in {'start', 'stop'} else {'ok': True}
    monkeypatch.setattr(bot.adapter, method, action)
    command = f'p:{profile_token(key)}:{operation}'
    if operation == 'start':
        command = start_data(bot, 200, key)
    elif operation in {'verify', 'cancel_login'}:
        pending = show_pending_login(bot, key, mode='active')
        command = button_data(bot, f':{operation}:')
    elif operation == 'stop':
        monkeypatch.setattr(bot.adapter, 'worker_status_from_state', lambda _state: WorkerStatus(running=True, pid=456, started_at=2))
        monkeypatch.setattr(bot.adapter, '_running_worker_profile', lambda _status: key)
        bot.process_update(callback(200, 'nav:main'))
        command = button_data(bot, ':stop:')
    bot.process_update(callback(200, command))
    assert calls == [key]


def test_old_global_control_button_is_denied_to_regular_user(bot, monkeypatch):
    monkeypatch.setattr(bot.adapter, 'start_worker', lambda: pytest.fail('global worker must not start'))
    bot.process_update(callback(200, 'act:worker:toggle'))
    assert 'администратор' in bot.api.messages[-1][1]


def test_admin_can_control_foreign_profile_and_manage_roles(bot, monkeypatch):
    monkeypatch.setattr(bot.adapter, 'profile_login_confirmed', lambda _key: True)
    key = add_recipient(bot, 300, 'recipient')
    calls = []
    monkeypatch.setattr(bot.adapter, 'start_profile_worker', lambda p, **_kw: calls.append(p) or SimpleNamespace(running=True))
    bot.process_update(callback(100, start_data(bot, 100, key)))
    assert calls == [key]
    bot.process_update(message(100, '/user 400', 'admin'))
    bot.process_update(message(400, '/start', 'new_user'))
    assert owned_key(bot, 400)
    bot.process_update(message(100, '/admin 400', 'admin'))
    assert bot._is_admin(400)


def test_regular_user_cannot_grant_roles(bot):
    before = bot.adapter.telegram_config_path.read_bytes()
    bot.process_update(message(200, '/admin 200'))
    assert not bot._is_admin(200)
    config = json.loads(bot.adapter.telegram_config_path.read_text())
    assert config['admin_chat_ids'] == [100]
    assert json.loads(before)['allowed_chat_ids'] == config['allowed_chat_ids']


def test_last_admin_cannot_be_removed(bot):
    bot.process_update(message(100, '/revoke 100', 'admin'))
    assert bot._is_admin(100)
    assert 'последнего' in bot.api.messages[-1][1]


def test_revoked_user_cannot_finish_old_pending_edit(bot):
    key = owned_key(bot, 200)
    bot.process_update(callback(200, f'p:{profile_token(key)}:target:0'))
    TelegramSetup(bot.adapter).change_access(100, 200, 'revoke')
    bot.process_update(message(200, '@unwanted'))
    assert not next(p for p in bot.adapter.get_profiles() if p.key == key).raw['targets']


def test_worker_reads_structured_personal_profiles(bot, monkeypatch):
    key = add_recipient(bot, 200, 'target')
    monkeypatch.setattr(models, 'PROFILES_FILE', bot.adapter.profiles_path)
    result = object.__new__(models.ControlStore).load_profiles()
    assert result[key] == [{'name': 'target', 'url': 'https://www.tiktok.com/@target'}]


def test_profile_worker_does_not_switch_global_profile_or_stop_other_worker(bot, monkeypatch):
    key = owned_key(bot, 200)
    bob = owned_key(bot, 300)
    adapter = bot.adapter
    active = adapter.get_control_state()['active_profile']
    adapter.main_script_path.parent.mkdir(parents=True, exist_ok=True)
    adapter.main_script_path.write_text('# fake worker')
    calls = []
    monkeypatch.setattr(adapter, '_launch_python_process', lambda **kw: calls.append(kw) or WorkerStatus(running=True, pid=123))
    adapter.start_profile_worker(key)
    assert calls[0]['extra_args'] == [key]
    assert adapter.get_control_state()['active_profile'] == active
    monkeypatch.setattr(adapter, 'worker_status_from_state', lambda _state: WorkerStatus(running=True, pid=456))
    monkeypatch.setattr(adapter, '_running_worker_profile', lambda _s: bob)
    monkeypatch.setattr(adapter, 'stop_worker', lambda: pytest.fail('foreign worker stopped'))
    with pytest.raises(RuntimeError):
        adapter.stop_profile_worker(key)
    monkeypatch.setattr('yara_app.worker_queue.WorkerQueue.kick', lambda _self: True)
    queued = adapter.start_profile_worker(key, requester_id=200)
    assert queued.queued and queued.queue_position == 1
    assert not adapter.stop_profile_worker(key).running
    assert not adapter.worker_queue().snapshot()['waiting']


def test_queue_menu_hides_other_profiles_and_scopes_cancel(bot, monkeypatch):
    alice = add_recipient(bot, 200, 'alice_target')
    bob = add_recipient(bot, 300, 'bob_target')
    monkeypatch.setattr('yara_app.worker_queue.WorkerQueue.kick', lambda _self: True)
    monkeypatch.setattr(bot.adapter, 'worker_status_from_state', lambda _state: WorkerStatus(running=True, pid=456))
    monkeypatch.setattr(bot.adapter, '_running_worker_profile', lambda _s: 'default')
    monkeypatch.setattr(bot.adapter, 'profile_login_confirmed', lambda _key: True)
    for user, profile in [(200, alice), (300, bob)]:
        bot.process_update(callback(user, start_data(bot, user, profile)))
        assert 'Ваше место:' in bot.api.messages[-1][1]
    bot.process_update(callback(200, 'nav:queue'))
    assert '200' in bot.api.messages[-1][1] and '300' not in bot.api.messages[-1][1]
    bot.process_update(callback(200, f'q:{profile_token(bob)}:cancel'))
    assert 'недоступен' in bot.api.messages[-1][1]
    assert len(bot.adapter.worker_queue().read()['waiting']) == 2
    bot.process_update(callback(200, 'q:all:cancel'))
    assert 'администратор' in bot.api.messages[-1][1]
    assert len(bot.adapter.worker_queue().read()['waiting']) == 2
    bot.process_update(callback(200, 'nav:queue'))
    bot.process_update(callback(200, button_data(bot, f'q:{profile_token(alice)}:cancel:')))
    assert [j['profile'] for j in bot.adapter.worker_queue().read()['waiting']] == [bob]
    bot.process_update(callback(100, 'nav:queue'))
    assert '300' in bot.api.messages[-1][1]
    bot.process_update(callback(100, 'nav:queue'))
    bot.process_update(callback(100, button_data(bot, 'q:all:cancel:')))
    assert not bot.adapter.worker_queue().read()['waiting']


@pytest.mark.parametrize(('actor', 'confirmed'), [(200, True), (100, False)])
@pytest.mark.parametrize('pending', ['waiting', 'awaiting_login'])
def test_changed_queue_access_offers_cancellation_in_profile_and_queue(bot, monkeypatch, actor, confirmed, pending):
    from yara_app.worker_queue import cancellation_token

    key = add_recipient(bot, 200, 'recipient')
    bot.adapter.save_profile_messages(key, 'Hello')
    bot.adapter.update_control_state({'paused': False, 'stop_requested': False})
    held = [{'id': 'job', 'profile': key, 'label': 'Alice', 'access_changed': True, 'can_resume': False}]
    token = cancellation_token(held)

    def cancel(profile, *, expected_token):
        assert profile == key and expected_token == token
        held.clear()
        return True

    held[0]['position'] = 1
    snapshot = {'waiting': [], 'awaiting_login': [], 'paused': False, 'resume_token': 'resume'}
    snapshot[pending] = held
    queue = SimpleNamespace(cancel=cancel, snapshot=lambda: snapshot)
    monkeypatch.setattr(bot.adapter, 'worker_queue', lambda: queue)
    monkeypatch.setattr(bot.adapter, 'profile_login_confirmed', lambda _key: confirmed)
    command = f'q:{profile_token(key)}:cancel:{token}'
    for route in [f'p:{profile_token(key)}:open', 'nav:queue']:
        bot.process_update(callback(actor, route))
        text = bot.api.messages[-1][1]
        assert 'Права Telegram изменились. Отмените заявку.' in text
        assert 'вход' not in text.lower()
        assert command in [item['callback_data'] for item in buttons(bot)]
        assert not any(part in item['callback_data'] for item in buttons(bot)
                       for part in (':login', ':verify', ':start:', 'q:resume:'))
    bot.process_update(callback(actor, command))
    assert not held and 'Права Telegram изменились' not in bot.api.messages[-1][1]


def test_login_wait_menu_hides_other_users_and_cancels_only_own_job(bot, monkeypatch):
    from yara_app.worker_queue import WorkerQueue

    alice = add_recipient(bot, 200, 'alice_target')
    bob = add_recipient(bot, 300, 'bob_target')
    adapter = bot.adapter
    adapter.update_control_state({'paused': False, 'stop_requested': False})
    monkeypatch.setattr(adapter, 'worker_status_from_state', lambda _state: WorkerStatus(False, None))
    monkeypatch.setattr(WorkerQueue, 'kick', lambda _self: True)
    monkeypatch.setattr(WorkerQueue, '_report_failed', lambda *_args: None)
    for user, key in [(200, alice), (300, bob)]:
        profile = next(p for p in adapter.get_profiles() if p.key == key)
        adapter.worker_queue().enqueue_locked(profile, requester=user)
        marker = adapter._bot_profile_root(key) / 'state' / 'session_import_required.json'
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text('{}')
    WorkerQueue(adapter).run()
    bot.process_update(callback(200, 'nav:queue'))
    text = bot.api.messages[-1][1]
    assert '200' in text and '300' not in text and 'нужен вход' in text
    bot.process_update(callback(200, f'q:{profile_token(bob)}:cancel'))
    assert 'недоступен' in bot.api.messages[-1][1]
    bot.process_update(callback(200, f'p:{profile_token(alice)}:open'))
    assert 'Заявка сохранена' in bot.api.messages[-1][1]
    bot.process_update(callback(200, 'nav:queue'))
    bot.process_update(callback(200, button_data(bot, f'q:{profile_token(alice)}:cancel:')))
    assert [j['profile'] for j in WorkerQueue(adapter).read()['awaiting_login']] == [bob]
    bot.process_update(callback(100, 'nav:queue'))
    bot.process_update(callback(100, button_data(bot, 'q:all:cancel:')))
    assert not WorkerQueue(adapter).read()['awaiting_login']


def test_reports_go_to_admin_and_own_user_only(bot, monkeypatch):
    monkeypatch.delenv('TG_DISABLE_NOTIFICATIONS', raising=False)
    calls = []
    monkeypatch.setattr(TelegramSetup, '_call', lambda self, method, payload, token: calls.append(payload['chat_id']) or {'message_id': 1})
    notify_worker_result(bot.adapter, {'profile_name': owned_key(bot, 200), 'results': []}, status='failed', reason='offline')
    assert calls == [100, 200]


def test_bot_accepts_its_own_windows_python_launcher(bot, monkeypatch):
    adapter = bot.adapter
    write_telegram_lock(adapter, 777)
    monkeypatch.setattr(os, 'getppid', lambda: 777)
    monkeypatch.setattr(adapter, '_pid_exists', lambda _pid: True)
    monkeypatch.setattr(adapter, '_pid_matches_script', lambda pid, script: pid == 777)
    assert bot._acquire_instance_lock()
    bot._release_instance_lock()


def test_status_does_not_overwrite_child_owned_pid_file(bot, monkeypatch):
    adapter = bot.adapter
    adapter.update_control_state({'telegram_bot_pid': 111, 'telegram_bot_started_at': 1})
    write_telegram_lock(adapter, 222)
    monkeypatch.setattr(adapter, '_pid_exists', lambda pid: pid in {111, 222})
    monkeypatch.setattr(adapter, '_discover_running_script_pid', lambda *_a: 222)
    assert adapter.get_telegram_bot_status().running
    assert adapter._read_pid_file(adapter.telegram_lock_path) == 222


def test_merge_into_default_preserves_targets_and_state_and_does_not_recreate_duplicate(bot):
    adapter = bot.adapter
    data = json.loads(adapter.profiles_path.read_text())
    data['default'] = [{'name': 'existing', 'url': 'https://www.tiktok.com/@existing'}]
    adapter.profiles_path.write_text(json.dumps(data))
    state = adapter._get_profile_state_dir('default')
    state.mkdir(parents=True, exist_ok=True)
    saved = state / 'stats_existing.txt'
    saved.write_text('317|2026-10-25')
    previous_key = owned_key(bot, 200)
    TelegramSetup(adapter).bind_existing_profile(200, 'default', 'alice')
    bot.process_update(message(200, '/start', 'alice'))
    profiles = {p.key: p for p in adapter.get_profiles()}
    assert previous_key not in profiles
    assert profiles['default'].raw['targets'] == [{'name': 'existing', 'url': 'https://www.tiktok.com/@existing'}]
    assert profiles['default'].raw['source']['telegram_owner_id'] == 200
    assert 'default' in profiles['default'].label
    assert saved.read_text() == '317|2026-10-25'
    assert owned_key(bot, 200) == 'default'


def test_nonempty_personal_profile_is_not_silently_merged(bot):
    key = add_recipient(bot, 200, 'keep_me')
    before = bot.adapter.profiles_path.read_bytes()
    with pytest.raises(ValueError):
        TelegramSetup(bot.adapter).bind_existing_profile(200, 'default', 'alice')
    assert bot.adapter.profiles_path.read_bytes() == before
    assert key in {p.key for p in bot.adapter.get_profiles()}


def test_startup_menu_is_coalesced_and_old_actions_are_not_replayed(bot, monkeypatch):
    before = len(bot.api.messages)
    monkeypatch.setattr(bot.adapter, 'start_worker', lambda: pytest.fail('old worker command replayed'))
    updates = []
    for index, data in enumerate(['nav:status', 'act:worker:toggle', 'nav:control'], start=1):
        item = callback(200, data)
        item['update_id'] = index
        updates.append(item)
    bot._consume_startup_updates(updates)
    assert len(bot.api.messages) == before + 1
    assert bot.offset == 4


def test_removing_user_in_desktop_also_revokes_profile_binding(bot, monkeypatch):
    adapter = bot.adapter
    monkeypatch.setattr(adapter, 'get_telegram_bot_status', lambda: WorkerStatus(running=False, pid=None))
    TelegramSetup(adapter).save({'admin_chat_ids': [100], 'allowed_chat_ids': [300]})
    config = json.loads(adapter.telegram_config_path.read_text())
    assert 200 not in config['allowed_chat_ids']
    assert all(200 not in ids for ids in config['profile_owners'].values())


def test_disabled_personal_profile_has_no_worker_targets(bot, monkeypatch):
    key = add_recipient(bot, 200, 'target')
    adapter = bot.adapter
    adapter.toggle_profile_key(key)
    monkeypatch.setattr(models, 'PROFILES_FILE', adapter.profiles_path)
    assert object.__new__(models.ControlStore).load_profiles()[key] == []
    with pytest.raises(ValueError):
        adapter.start_profile_worker(key)


def buttons(bot):
    return [button for row in bot.api.messages[-1][2]['inline_keyboard'] for button in row]


def button_data(bot, fragment):
    return next(b['callback_data'] for b in buttons(bot) if fragment in b['callback_data'])


def test_personal_menu_opens_directly_without_repeating_home(bot, monkeypatch):
    key = owned_key(bot, 200)
    prefix = f'p:{profile_token(key)}:'
    monkeypatch.setattr(bot.adapter, 'profile_login_confirmed', lambda _key: True)
    bot.process_update(message(200, '/start', 'alice'))
    menu = {item['callback_data'] for item in buttons(bot)}
    assert prefix + 'target:0' in menu and prefix + 'start' not in menu
    assert not {'nav:main', 'nav:recipients', 'nav:access', 'nav:control'} & menu
    assert {'nav:myid', 'nav:queue'} <= menu
    assert '@alice' in bot.api.messages[-1][1] and '@bob' not in bot.api.messages[-1][1]
    add_recipient(bot, 200, 'first')
    assert button_data(bot, ':start:').startswith(prefix + 'start:')
    bot.process_update(callback(200, button_data(bot, ':add')))
    bot.process_update(message(200, '@second', 'alice'))
    assert '@first' in bot.api.messages[-1][1] and '@second' in bot.api.messages[-1][1]
    assert all(len(item['callback_data'].encode()) <= 64 for item in buttons(bot))
    for action in ['nav:help', 'nav:myid', 'nav:queue', 'nav:status', prefix + 'history']:
        bot.process_update(callback(200, action))
        assert [item['callback_data'] for item in buttons(bot)].count('nav:main') == 1
    bot.process_update(message(200, '/help'))
    assert 'Запустить отправку' in bot.api.messages[-1][1]


def test_telegram_history_has_one_result_per_attempt_and_includes_skips_and_warnings(bot):
    from yara_app.run_activity import profile_activity

    key = owned_key(bot, 200)
    path = bot.adapter._bot_profile_root(key) / 'artifacts' / 'run_history.jsonl'
    path.parent.mkdir(parents=True, exist_ok=True)
    records = [
        {'run_id': 'a', 'event': 'target_result', 'success': True, 'confirmation': 'server_ack', 'target': 'Alice'},
        {'run_id': 'a', 'event': 'target_result', 'success': False, 'reason': 'send_rejected', 'target': 'Bob'},
        {'run_id': 'a', 'event': 'run_finished', 'status': 'partial', 'total_targets': 2, 'success_count': 1},
        {'run_id': 'b', 'event': 'run_skipped', 'reason': 'cooldown'},
        {'run_id': 'b', 'event': 'run_finished', 'status': 'skipped', 'reason': 'cooldown'},
        {'run_id': 'c', 'event': 'target_result', 'target': 'Carol', 'success': True, 'confirmation': 'server_ack',
         'reason': 'guard_write_failed', 'error': 'internal-test-data'},
        {'run_id': 'c', 'event': 'run_finished', 'status': 'success', 'reason': 'guard_write_failed', 'success_count': 1},
        {'run_id': 'd', 'event': 'run_finished', 'status': 'skipped', 'reason': 'dry_run', 'dry_run': True},
        {'run_id': 'e', 'event': 'run_failed', 'reason': 'offline', 'profile_name': 'another'},
    ]
    path.write_text(''.join(json.dumps({'profile_name': key, 'timestamp': 1760000000 + i, **row}) + '\n'
                            for i, row in enumerate(records)), encoding='utf8')
    bot.process_update(callback(200, f'p:{profile_token(key)}:history'))
    text = bot.api.messages[-1][1]
    rows = profile_activity(bot.adapter, key)['runs']
    assert len(rows) == 4
    for row in rows:
        assert row['outcome']['label'] in text
        assert text.count(time.strftime('%d.%m.%Y %H:%M:%S', time.localtime(row['at']))) == 1
    assert text.count('Повтор заблокирован') == text.count('пауза между отправками') == 1
    assert '1 из 2' in text and 'Alice' in text and 'Bob' in text
    assert 'internal-test-data' not in text and 'Не было соединения' not in text


def test_telegram_history_prioritizes_warning_among_many_recipients(bot):
    key = owned_key(bot, 200)
    path = bot.adapter._bot_profile_root(key) / 'artifacts' / 'run_history.jsonl'
    path.parent.mkdir(parents=True, exist_ok=True)
    records = []
    for i in range(6):
        common = {'profile_name': key, 'run_id': str(i), 'timestamp': 1760000000 + i}
        records.extend({**common, 'event': 'target_result', 'target': '🙂' * 160,
                        'success': True, 'confirmation': 'server_ack'} for _ in range(5))
        records.append({**common, 'event': 'target_result', 'target': f'check-{i}', 'success': False,
                        'reason': 'delivery_unconfirmed'})
        records.append({**common, 'event': 'run_finished', 'status': 'partial', 'total_targets': 6,
                        'success_count': 5, 'failed_count': 1})
    path.write_text(''.join(json.dumps(row) + '\n' for row in records))
    bot.process_update(callback(200, f'p:{profile_token(key)}:history'))
    text = bot.api.messages[-1][1]
    assert 'check-5' in text and 'проверьте чат' in text.lower()
    assert len(text.encode('utf-16-le')) <= 3800 * 2
    assert 'журнале приложения' in text


def test_telegram_history_still_displays_legacy_receipt_without_run_id(bot):
    key = owned_key(bot, 200)
    path = bot.adapter._bot_profile_root(key) / 'artifacts' / 'run_history.jsonl'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({'profile_name': key, 'event': 'target_result', 'target': 'Alice',
                                'success': True, 'confirmation': 'server_ack', 'message': 'hello sessionid=only-test'}))
    bot.process_update(callback(200, f'p:{profile_token(key)}:history'))
    text = bot.api.messages[-1][1]
    assert 'Alice' in text and 'hello' in text and 'only-test' not in text


def change_profile_access(bot, key, change):
    if change == 'deleted':
        profiles = json.loads(bot.adapter.profiles_path.read_text('utf8'))
        del profiles[key]
        bot.adapter.profiles_path.write_text(json.dumps(profiles))
    else:
        config = json.loads(bot.adapter.telegram_config_path.read_text('utf8'))
        if change == 'transfer':
            config['profile_owners'][key] = [300]
        else:
            config['admin_chat_ids'] = [300]
        bot.adapter.telegram_config_path.write_text(json.dumps(config))


@pytest.mark.parametrize('point', ['render', 'retry'])
@pytest.mark.parametrize('change', ['transfer', 'deleted', 'demoted'])
def test_history_rechecks_profile_before_delivery(bot, monkeypatch, change, point):
    key = owned_key(bot, 200)
    actor = 100 if change == 'demoted' else 200
    path = bot.adapter._bot_profile_root(key) / 'artifacts' / 'run_history.jsonl'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({'profile_name': key, 'event': 'target_result', 'target': 'private-recipient',
                                'success': True, 'confirmation': 'server_ack', 'message': 'private-message'}))
    changed = []

    def remove_access():
        changed.append(point)
        change_profile_access(bot, key, change)

    render = bot._profile_history_text

    def history(profile):
        text = render(profile)
        assert 'private-recipient' in text
        remove_access()
        return text

    def missing(*_args):
        remove_access()
        raise TelegramAPIError('editMessageText', 400, 'message to edit not found')

    if point == 'render':
        monkeypatch.setattr(bot, '_profile_history_text', history)
    else:
        monkeypatch.setattr(bot.api, 'edit_message_text', missing)
    bot.api.messages.clear()
    bot.process_update(callback(actor, f'p:{profile_token(key)}:history'))
    assert changed == [point]
    assert 'private-' not in str(bot.api.messages)
    assert '⚠' in bot.api.messages[-1][1]


def test_profile_text_preview_cancel_and_stale_return_to_shared(bot):
    key = owned_key(bot, 200)
    prefix = f'p:{profile_token(key)}:'
    bot.adapter.save_profile_messages(key, 'My text')
    bot.process_update(callback(200, prefix + 'messages'))
    assert 'My text' in bot.api.messages[-1][1]
    restore = button_data(bot, ':shared_messages:')
    bot.process_update(callback(200, 'input:cancel'))
    assert button_data(bot, ':history') == prefix + 'history'
    bot.adapter.save_profile_messages(key, 'New text')
    bot.process_update(callback(200, restore))
    assert bot.adapter.get_profile_messages(key)['text'] == 'New text'
    bot.process_update(callback(200, prefix + 'messages'))
    bot.process_update(callback(200, button_data(bot, ':shared_messages:')))
    assert bot.adapter.get_profile_messages(key)['text'] == 'New text'
    bot.process_update(callback(200, button_data(bot, ':shared_apply:')))
    assert bot.adapter.get_profile_messages(key)['source'] == 'shared'


def test_stale_buttons_cannot_change_a_replacement_recipient(bot):
    key = add_recipient(bot, 200, 'first')
    edits = [button_data(bot, action) for action in [':target:0:', ':streak:0:']]
    bot.adapter.update_target_recipient(key, 0, '@second', expected_name='first', expected_url='https://www.tiktok.com/@first')
    for data in edits:
        bot.process_update(callback(200, data))
        assert 200 not in bot.pending_profile_inputs
        assert 'заново' in bot.api.messages[-1][1]


def test_admin_enable_disable_is_idempotent_and_owner_cannot_toggle(bot):
    key = owned_key(bot, 200)
    prefix = f'p:{profile_token(key)}:'
    for action, expected in [('disable', False), ('enable', True)]:
        bot.process_update(callback(200, prefix + action))
        assert next(p.enabled for p in bot.adapter.get_profiles() if p.key == key) is not expected
        for _ in range(2):
            bot.process_update(callback(100, prefix + action))
            assert next(p.enabled for p in bot.adapter.get_profiles() if p.key == key) is expected


def test_old_profile_switch_and_stale_first_recipient_input_are_harmless(bot):
    key = owned_key(bot, 200)
    prefix = f'p:{profile_token(key)}:'
    bot.process_update(callback(200, prefix + 'target:0'))
    bot.adapter.add_target(key, 'existing', '@existing')
    before = bot.adapter.profiles_path.read_bytes()
    bot.process_update(message(200, '@unexpected', 'alice'))
    assert 200 not in bot.pending_profile_inputs
    bot.process_update(callback(100, prefix + 'enabled'))
    assert bot.adapter.profiles_path.read_bytes() == before


def test_admin_refresh_keeps_section_and_explicit_stop_never_starts(bot, monkeypatch):
    bot.process_update(message(100, '/start'))
    menu = {b['callback_data'] for b in buttons(bot)}
    assert {'nav:access', 'nav:control', 'nav:recipients', 'nav:diag', 'nav:messages'} <= menu
    assert 'nav:main' not in menu
    monkeypatch.setattr(bot.adapter, 'render_diagnostics_text', lambda: 'Report')
    for route in ['nav:diag', 'nav:messages', 'nav:control']:
        bot.process_update(callback(100, route))
        callbacks = [b['callback_data'] for b in buttons(bot)]
        assert callbacks.count('nav:main') == 1 and route in callbacks
    monkeypatch.setattr(bot.adapter, 'worker_status_from_state', lambda _state: WorkerStatus(running=False, pid=None))
    monkeypatch.setattr(bot.adapter, 'start_profile_worker', lambda *a, **k: pytest.fail('stop started a run'))
    bot.process_update(callback(100, 'act:worker:toggle'))
    bot.process_update(callback(100, 'act:worker:stop'))
    bot.process_update(callback(100, 'act:pause:on'))
    bot.process_update(callback(100, 'act:pause:on'))
    bot.process_update(callback(100, 'act:pause:toggle'))
    assert bot.adapter.get_control_state()['paused']
    assert not any(b['callback_data'].startswith('act:worker:start') for b in buttons(bot))


def test_stopping_blocks_launch_and_keeps_cancellation_available(bot, monkeypatch):
    adapter = bot.adapter
    key = add_recipient(bot, 200, 'recipient')
    adapter.set_active_profile_key(key)
    monkeypatch.setattr(adapter, 'profile_login_confirmed', lambda _key: True)
    personal = start_data(bot, 200, key)
    bot.process_update(callback(100, 'nav:control'))
    admin = button_data(bot, 'act:worker:start:')
    profile = next(p for p in adapter.get_profiles() if p.key == key)
    adapter.worker_queue().enqueue_locked(profile, requester=200)
    bot.process_update(callback(100, 'nav:queue'))
    resume = button_data(bot, 'q:resume:run')
    monkeypatch.setattr(adapter, 'resume_worker_queue', lambda: pytest.fail('resuming during stop'))
    monkeypatch.setattr(adapter, 'start_profile_worker', lambda *a, **kw: pytest.fail('launch during stop'))
    adapter.update_control_state({'stop_requested': True})
    for user, command in [(200, personal), (100, admin), (100, resume)]:
        bot.process_update(callback(user, command))
        assert 'остановк' in bot.api.messages[-1][1].lower()
    bot.process_update(callback(100, 'nav:queue'))
    assert 'общей паузе' not in bot.api.messages[-1][1]
    assert 'остановк' in bot.api.messages[-1][1].lower()
    assert not any(b['callback_data'].startswith('q:resume:') for b in buttons(bot))
    bot.process_update(callback(100, button_data(bot, 'q:all:cancel:')))
    assert not adapter.worker_queue().read()['waiting']
    for user, route in [(200, 'nav:main'), (100, 'nav:control')]:
        bot.process_update(callback(user, route))
        assert 'остановк' in bot.api.messages[-1][1].lower()
        assert not any(':start:' in b['callback_data'] or ':restart:' in b['callback_data'] for b in buttons(bot))
    adapter.update_control_state({'paused': True})
    bot.process_update(callback(100, 'act:pause:off'))
    assert adapter.get_control_state()['paused']
    assert not any(b['callback_data'] == 'act:pause:off' for b in buttons(bot))


def test_resume_button_checks_exact_waiting_jobs(bot, monkeypatch):
    key = add_recipient(bot, 200, 'recipient')
    profile = next(p for p in bot.adapter.get_profiles() if p.key == key)
    queue = bot.adapter.worker_queue()
    queue.enqueue_locked(profile, requester=200)
    calls = []
    monkeypatch.setattr(bot.adapter, 'resume_worker_queue', lambda: calls.append(True) or True)
    bot.process_update(callback(100, 'nav:queue'))
    old = button_data(bot, 'q:resume:run')
    queue.cancel(key)
    queue.enqueue_locked(profile, requester=200)
    for command in [old, 'q:resume:run']:
        bot.process_update(callback(100, command))
        assert not calls
    bot.process_update(callback(100, 'nav:queue'))
    current = button_data(bot, 'q:resume:run')
    assert len(current.encode()) <= 64
    bot.process_update(callback(100, current))
    assert calls == [True]
    monkeypatch.setattr(bot.adapter, 'worker_status_from_state', lambda _state: WorkerStatus(running=True, pid=456))
    monkeypatch.setattr(bot.adapter, '_running_worker_profile', lambda _worker: 'default')
    bot.process_update(callback(100, current))
    assert calls == [True]


def test_admin_cannot_restart_with_broken_queue_but_can_stop(bot, monkeypatch):
    adapter = bot.adapter
    key = add_recipient(bot, 200, 'recipient')
    adapter.set_active_profile_key(key)
    monkeypatch.setattr(adapter, 'worker_status_from_state', lambda _state: WorkerStatus(running=True, pid=456, started_at=2))
    monkeypatch.setattr(adapter, 'stop_worker', lambda: pytest.fail('stopped before checking queue'))
    bot.process_update(callback(100, 'nav:control'))
    old = button_data(bot, 'act:worker:restart:')
    adapter.worker_queue().path.write_text('{')
    bot.process_update(callback(100, old))
    assert button_data(bot, 'act:worker:stop:')
    assert not any(':restart:' in b['callback_data'] for b in buttons(bot))
    assert 'очередь' in bot.api.messages[-1][1].lower()


def test_admin_restart_does_not_launch_during_incomplete_stop(bot, monkeypatch):
    adapter = bot.adapter
    adapter.set_active_profile_key(add_recipient(bot, 200, 'recipient'))
    worker = WorkerStatus(running=True, pid=456, started_at=2)
    monkeypatch.setattr(adapter, 'worker_status_from_state', lambda _state: worker)
    monkeypatch.setattr(adapter, 'stop_worker', lambda: worker)
    monkeypatch.setattr(adapter, 'start_profile_worker', lambda *a, **kw: pytest.fail('previous launch still active'))
    bot.process_update(callback(100, 'nav:control'))
    bot.process_update(callback(100, button_data(bot, 'act:worker:restart:')))
    assert 'остановк' in bot.api.messages[-1][1].lower()


def test_dry_run_is_named_in_control_and_personal_profile(bot, monkeypatch):
    adapter = bot.adapter
    key = add_recipient(bot, 200, 'recipient')
    adapter.set_active_profile_key(key)
    adapter.update_control_state({'dry_run': True})
    monkeypatch.setattr(adapter, 'profile_login_confirmed', lambda _key: True)
    monkeypatch.setattr(adapter, 'start_profile_worker', lambda *a, **kw: WorkerStatus(running=True, pid=456))
    bot.process_update(callback(100, 'nav:control'))
    assert any('Запустить проверку' in b['text'] for b in buttons(bot))
    bot.process_update(callback(200, start_data(bot, 200, key)))
    assert 'Проверка запущена' in bot.api.messages[-1][1]
    monkeypatch.setattr(adapter, 'worker_status_from_state', lambda _state: WorkerStatus(running=True, pid=456, started_at=2))
    monkeypatch.setattr(adapter, '_running_worker_profile', lambda _s: key)
    for user, route in [(200, 'nav:main'), (100, 'nav:control')]:
        bot.process_update(callback(user, route))
        assert any('Остановить проверку' in b['text'] for b in buttons(bot))


def test_archived_profile_keeps_owner_and_name_but_invalidates_buttons(bot, monkeypatch):
    adapter = bot.adapter
    setup = TelegramSetup(adapter)
    monkeypatch.setattr(adapter, 'get_telegram_bot_status', lambda: WorkerStatus(False, None))
    monkeypatch.setattr(adapter, 'profile_login_confirmed', lambda _key: True)
    monkeypatch.setattr(adapter, 'start_profile_worker', lambda *a, **kw: pytest.fail('stale button'))
    key = add_recipient(bot, 200, 'example')

    def revision(profile):
        return adapter.profile_edit_revision(key, profile.raw['source'])

    original = next(p for p in adapter.get_profiles() if p.key == key)
    renamed = adapter.rename_profile(key, 'Рабочий', revision(original))
    command = start_data(bot, 200, key)
    archived = adapter.archive_profile(key, revision(renamed))
    before = adapter.profiles_path.read_bytes()
    owners = bot.settings.profile_owners
    visible = {k: ids for k, ids in owners.items() if k != key}
    assert setup.save({'profile_owners': visible})['profile_owners'] == owners
    assert setup.save({'profile_owners': owners})['profile_owners'] == owners
    with pytest.raises(ValueError):
        setup.save({'profile_owners': {**owners, key: [300]}})
    bot.process_update(message(200, '/start', 'new_name'))
    assert 'администратору' in bot.api.messages[-1][1]
    assert not bot._login_allowed(200, key)
    bot.process_update(callback(200, command))
    assert adapter.profiles_path.read_bytes() == before

    adapter.restore_profile(key, revision(archived))
    bot.process_update(message(200, '/start', 'new_name'))
    assert owned_key(bot, 200) == key and bot._login_allowed(200, key)
    assert next(p.label for p in adapter.get_profiles() if p.key == key) == 'Рабочий'
    bot.process_update(callback(200, command))
    assert 'устарела' in bot.api.messages[-1][1]
    assert start_data(bot, 200, key) != command


def test_stale_personal_start_after_logout_is_rejected(bot, monkeypatch):
    key = add_recipient(bot, 200, 'recipient')
    monkeypatch.setattr(bot.adapter, 'profile_login_confirmed', lambda _key: True)
    command = start_data(bot, 200, key)
    monkeypatch.setattr(bot.adapter, 'profile_login_confirmed', lambda _key: False)
    monkeypatch.setattr(bot.adapter, 'start_profile_worker', lambda *a, **kw: pytest.fail('logged out'))
    bot.process_update(callback(200, command))
    assert 'вход' in bot.api.messages[-1][1]


def test_cancel_queue_button_cannot_stop_a_job_that_started(bot, monkeypatch):
    key = add_recipient(bot, 200, 'first')
    profile = next(p for p in bot.adapter.get_profiles() if p.key == key)
    bot.adapter.worker_queue().enqueue_locked(profile, requester=200)
    bot.process_update(callback(200, 'nav:main'))
    cancel = next(b['callback_data'] for b in buttons(bot) if 'Убрать из очереди' in b['text'])
    bot.adapter.worker_queue().cancel(key)
    monkeypatch.setattr(bot.adapter, 'stop_profile_worker', lambda *a: pytest.fail('stopped current job'))
    bot.process_update(callback(200, cancel))
    assert 'уже изменилась' in bot.api.messages[-1][1]


def test_current_profile_can_stop_even_if_message_list_is_unreadable(bot, monkeypatch):
    key = owned_key(bot, 200)
    monkeypatch.setattr(bot.adapter, 'worker_status_from_state', lambda _state: WorkerStatus(running=True, pid=456, started_at=2))
    monkeypatch.setattr(bot.adapter, '_running_worker_profile', lambda _status: key)

    def broken(_key):
        raise ValueError('bad input')

    monkeypatch.setattr(bot.adapter, 'get_profile_messages', broken)
    bot.process_update(callback(200, 'nav:main'))
    assert button_data(bot, ':stop').startswith(f'p:{profile_token(key)}:stop:')
    assert 'Не удалось прочитать текст' in bot.api.messages[-1][1]
    bot.process_update(callback(300, 'nav:queue'))
    assert '200' not in bot.api.messages[-1][1]
    assert not any(profile_token(key) in b['callback_data'] for b in buttons(bot))


def test_expired_callback_does_not_break_profile_navigation(bot, monkeypatch):
    def expired(*_args):
        raise TelegramAPIError('answerCallbackQuery', 400, 'Bad Request: query is too old and response timeout expired')
    monkeypatch.setattr(bot.api, 'answer_callback', expired)
    key = owned_key(bot, 200)
    bot.process_update(callback(200, f'p:{profile_token(key)}:open'))
    assert any(item['callback_data'].endswith(':target:0') for item in buttons(bot))
    monkeypatch.setattr(bot.adapter, 'start_profile_worker', lambda *_a: pytest.fail('stale action executed'))
    bot.process_update(callback(200, f'p:{profile_token(key)}:start'))
    assert 'слишком давно' in bot.api.messages[-1][1]


def test_same_menu_refresh_does_not_create_another_message(bot, monkeypatch):
    def unchanged(*_args):
        raise TelegramAPIError('editMessageText', 400, 'Bad Request: message is not modified')
    monkeypatch.setattr(bot.api, 'edit_message_text', unchanged)
    before = len(bot.api.messages)
    bot.process_update(callback(200, 'nav:main'))
    assert len(bot.api.messages) == before


def test_real_http_400_is_parsed_and_secret_is_redacted(monkeypatch):
    def rejected(*_args, **_kwargs):
        body = io.BytesIO(json.dumps({'description': 'Bad Request: query is too old sessionid=private'}).encode())
        raise urllib.error.HTTPError('https://api.telegram.org', 400, 'Bad Request', {}, body)
    monkeypatch.setattr('urllib.request.urlopen', rejected)
    with pytest.raises(TelegramAPIError) as caught:
        TelegramAPI(TOKEN, 5).answer_callback('query')
    assert caught.value.expired_callback
    assert 'private' not in str(caught.value)
    assert 'query is too old' in str(caught.value)


def test_polling_conflict_is_preserved_for_existing_shutdown_handler(monkeypatch):
    def rejected(*_args, **_kwargs):
        raise urllib.error.HTTPError('https://api.telegram.org', 409, 'Conflict', {}, io.BytesIO(b'{}'))
    monkeypatch.setattr('urllib.request.urlopen', rejected)
    with pytest.raises(urllib.error.HTTPError) as caught:
        TelegramAPI(TOKEN, 5).get_updates(None, 0)
    assert caught.value.code == 409


def test_admin_can_add_user_with_buttons_and_confirmation_only(bot):
    bot.process_update(callback(100, 'nav:access'))
    assert any(item['callback_data'] == 'access:add' for item in buttons(bot))
    bot.process_update(callback(100, 'access:add'))
    bot.process_update(message(100, '400', 'admin'))
    assert 400 not in bot.settings.allowed_chat_ids
    confirm = next(item['callback_data'] for item in buttons(bot) if item['callback_data'].startswith('access:confirm:'))
    bot.process_update(callback(100, confirm))
    assert 400 in bot.settings.allowed_chat_ids
    bot.process_update(message(400, '/start', 'new_user'))
    assert owned_key(bot, 400)
    bot.process_update(callback(100, confirm))
    assert 'устарело' in bot.api.messages[-1][1]


def test_access_confirmation_rechecks_admin_role(bot):
    bot.process_update(message(100, '/admin 300', 'admin'))
    bot.process_update(callback(300, 'access:role:200:admin'))
    confirm = next(item['callback_data'] for item in buttons(bot) if item['callback_data'].startswith('access:confirm:'))
    bot.process_update(message(100, '/user 300', 'admin'))
    bot.process_update(callback(300, confirm))
    assert not bot._is_admin(200)


def test_last_admin_is_protected_through_buttons_too(bot):
    bot.process_update(callback(100, 'access:role:100:revoke'))
    confirm = next(item['callback_data'] for item in buttons(bot) if item['callback_data'].startswith('access:confirm:'))
    bot.process_update(callback(100, confirm))
    assert bot._is_admin(100)
    assert 'последнего' in bot.api.messages[-1][1]


@pytest.mark.parametrize('change', ['revoke', 'transfer'])
def test_access_change_while_waiting_for_telegram_ack(bot, monkeypatch, change):
    key = owned_key(bot, 200)
    bot.adapter.save_profile_messages(key, 'private preview')
    setup = TelegramSetup(bot.adapter)
    monkeypatch.setattr(bot.adapter, 'get_telegram_bot_status', lambda: WorkerStatus(running=False, pid=None))
    data = f'p:{profile_token(key)}:messages'
    bot.process_update(callback(200, data))
    assert 200 in bot.pending_profile_inputs
    bot.api.messages.clear()

    def acknowledge(*args):
        if change == 'revoke':
            setup.change_access(100, 200, 'revoke')
        else:
            setup.save({'profile_owners': {**bot.settings.profile_owners, key: [300]}})

    monkeypatch.setattr(bot.api, 'answer_callback', acknowledge)
    bot.process_update(callback(200, data))
    assert 'private preview' not in str(bot.api.messages)
    assert 200 not in bot.pending_profile_inputs


@pytest.mark.parametrize('role', ['revoke', 'admin'])
def test_stale_confirmation_never_restores_or_removes_changed_access(bot, role):
    action = 'admin' if role == 'revoke' else 'revoke'
    bot.process_update(callback(100, f'access:role:200:{action}'))
    confirm = button_data(bot, 'access:confirm:')
    TelegramSetup(bot.adapter).change_access(100, 200, role)
    expected = bot.adapter.telegram_config_path.read_bytes()
    bot.process_update(callback(100, confirm))
    assert bot.adapter.telegram_config_path.read_bytes() == expected
    assert 100 not in bot.access_confirmations
    assert 'устарело' in bot.api.messages[-1][1]


def test_cannot_use_an_old_invitation_to_demote_a_new_admin(bot):
    bot.process_update(callback(100, 'access:add'))
    bot.process_update(message(100, '400'))
    confirm = button_data(bot, 'access:confirm:')
    TelegramSetup(bot.adapter).change_access(100, 400, 'admin')
    bot.process_update(callback(100, confirm))
    assert bot._is_admin(400)
    assert 'устарело' in bot.api.messages[-1][1]


@pytest.mark.parametrize('press_while_demoted', [True, False])
def test_admin_cannot_reuse_confirmation_after_losing_and_regaining_role(bot, press_while_demoted):
    setup = TelegramSetup(bot.adapter)
    setup.change_access(100, 300, 'admin')
    bot.process_update(callback(300, 'access:role:200:admin'))
    confirm = button_data(bot, 'access:confirm:')
    setup.change_access(100, 300, 'user')
    if press_while_demoted:
        bot.process_update(callback(300, confirm))
    setup.change_access(100, 300, 'admin')
    bot.process_update(callback(300, confirm))
    assert not bot._is_admin(200)


@pytest.mark.parametrize('change', ['invite_revoke', 'revoke_reinvite', 'transfer_back'])
def test_old_confirmation_rejected_after_access_changes_back(bot, monkeypatch, change):
    app = bot.adapter
    setup = TelegramSetup(app)
    monkeypatch.setattr(app, 'get_telegram_bot_status', lambda: WorkerStatus(running=False, pid=None))
    if change == 'invite_revoke':
        bot.process_update(callback(100, 'access:add'))
        bot.process_update(message(100, '400'))
        confirm = button_data(bot, 'access:confirm:')
        setup.change_access(100, 400, 'user')
        setup.change_access(100, 400, 'revoke')
    else:
        bot.process_update(callback(100, 'access:role:200:admin'))
        confirm = button_data(bot, 'access:confirm:')
        if change == 'revoke_reinvite':
            setup.save({'allowed_chat_ids': [300]})
            setup.save({'allowed_chat_ids': [200, 300]})
        else:
            owners = bot.settings.profile_owners
            setup.save({'profile_owners': {**owners, owned_key(bot, 200): [300]}})
            setup.save({'profile_owners': owners})
    before = app.telegram_config_path.read_bytes()
    bot.process_update(callback(100, confirm))
    assert app.telegram_config_path.read_bytes() == before
    assert 'устарело' in bot.api.messages[-1][1]


@pytest.mark.parametrize('transfer', [True, False])
def test_confirmation_rechecks_only_affected_assignments(bot, monkeypatch, transfer):
    setup = TelegramSetup(bot.adapter)
    monkeypatch.setattr(bot.adapter, 'get_telegram_bot_status', lambda: WorkerStatus(running=False, pid=None))
    bot.process_update(callback(100, 'access:role:200:admin'))
    confirm = button_data(bot, 'access:confirm:')
    key = owned_key(bot, 200 if transfer else 300)
    setup.save({'profile_owners': {**bot.settings.profile_owners, key: []}})
    bot.process_update(callback(100, confirm))
    assert bot._is_admin(200) is not transfer


def test_access_change_records_expire_on_next_save_and_do_not_block_new_buttons(bot, monkeypatch):
    app = bot.adapter
    setup = TelegramSetup(app)
    monkeypatch.setattr(app, 'get_telegram_bot_status', lambda: WorkerStatus(running=False, pid=None))
    setup.change_access(100, 200, 'revoke')
    setup.change_access(100, 200, 'user')
    bot.process_update(callback(100, 'access:role:200:admin'))
    bot.process_update(callback(100, button_data(bot, 'access:confirm:')))
    assert bot._is_admin(200)
    config = json.loads(app.telegram_config_path.read_text())
    config['access_changed_ns']['200'] = time.time_ns() - 601_000_000_000
    app.telegram_config_path.write_text(json.dumps(config))
    setup.save({'admin_name': 'Owner'})
    assert '200' not in json.loads(app.telegram_config_path.read_text()).get('access_changed_ns', {})


def test_admin_invitation_input_expires_after_demotion_and_return(bot):
    setup = TelegramSetup(bot.adapter)
    setup.change_access(100, 300, 'admin')
    bot.process_update(callback(300, 'access:add'))
    setup.change_access(100, 300, 'user')
    setup.change_access(100, 300, 'admin')
    bot.process_update(message(300, '400'))
    assert 300 not in bot.access_confirmations and 300 not in bot.pending_access_inputs
    assert 'устарел' in bot.api.messages[-1][1]


def test_profile_edit_survives_another_users_access_change(bot):
    key = owned_key(bot, 200)
    bot.process_update(callback(200, f'p:{profile_token(key)}:messages'))
    TelegramSetup(bot.adapter).change_access(100, 300, 'revoke')
    bot.process_update(message(200, 'updated text'))
    assert bot.adapter.get_profile_messages(key)['text'] == 'updated text'


@pytest.mark.parametrize('operation', ['text', 'shared', 'delete'])
def test_pending_profile_edit_expires_after_transfer_and_return(bot, monkeypatch, operation):
    key = add_recipient(bot, 200, 'recipient')
    app = bot.adapter
    app.save_profile_messages(key, 'Mine')
    app.save_message_pool_text_raw('Shared')
    if operation == 'delete':
        bot.process_update(callback(200, button_data(bot, ':remove:')))
        submit = callback(200, button_data(bot, ':delete:'))
    else:
        bot.process_update(callback(200, f'p:{profile_token(key)}:messages'))
        submit = message(200, 'late text')
        if operation == 'shared':
            bot.process_update(callback(200, button_data(bot, ':shared_messages:')))
            submit = callback(200, button_data(bot, ':shared_apply:'))
    setup = TelegramSetup(app)
    monkeypatch.setattr(app, 'get_telegram_bot_status', lambda: WorkerStatus(running=False, pid=None))
    owners = bot.settings.profile_owners
    setup.save({'profile_owners': {**owners, key: [300]}})
    setup.save({'profile_owners': owners})
    before = app.profiles_path.read_bytes()
    bot.process_update(submit)
    assert app.get_profile_messages(key)['text'] == 'Mine'
    assert app.profiles_path.read_bytes() == before
    assert 200 not in bot.pending_profile_inputs
    bot.process_update(callback(200, f'p:{profile_token(key)}:messages'))
    bot.process_update(message(200, 'new text'))
    assert app.get_profile_messages(key)['text'] == 'new text'


def test_owner_change_while_waiting_for_worker_status_cancels_pending_text(bot, monkeypatch):
    key = owned_key(bot, 200)
    setup = TelegramSetup(bot.adapter)
    monkeypatch.setattr(bot.adapter, 'get_telegram_bot_status', lambda: WorkerStatus(running=False, pid=None))
    before = bot.adapter.get_profile_messages(key)
    bot.process_update(callback(200, f'p:{profile_token(key)}:messages'))

    def transfer(profile):
        setup.save({'profile_owners': {**bot.settings.profile_owners, profile: [300]}})
        return WorkerStatus(running=False, pid=None)

    monkeypatch.setattr(bot.adapter, 'get_profile_worker_status', transfer)
    bot.process_update(message(200, 'late personal text'))
    assert bot.adapter.get_profile_messages(key) == before
    assert 200 not in bot.pending_profile_inputs


@pytest.mark.parametrize('data', ['access:add', 'access:role:300:admin', 'access:user:300', 'access:confirm:fake'])
def test_regular_user_cannot_manage_access_via_buttons(bot, data):
    before = bot.adapter.telegram_config_path.read_bytes()
    bot.process_update(callback(200, data))
    assert before == bot.adapter.telegram_config_path.read_bytes()
    assert 'администратор' in bot.api.messages[-1][1]


def test_cancel_or_navigation_stops_old_recipient_input(bot):
    key = owned_key(bot, 200)
    for route in ['input:cancel', 'nav:main', 'nav:help']:
        bot.process_update(callback(200, f'p:{profile_token(key)}:target:0'))
        assert 200 in bot.pending_profile_inputs
        bot.process_update(callback(200, route))
        assert 200 not in bot.pending_profile_inputs
        bot.process_update(message(200, '@not_a_new_recipient'))
        assert not next(p for p in bot.adapter.get_profiles() if p.key == key).raw['targets']


@pytest.mark.parametrize('point', ['render', 'retry'])
def test_private_preview_not_resent_to_former_owner(bot, monkeypatch, point):
    key = owned_key(bot, 200)
    bot.adapter.save_profile_messages(key, 'only-for-current-owner')
    setup = TelegramSetup(bot.adapter)
    monkeypatch.setattr(bot.adapter, 'get_telegram_bot_status', lambda: WorkerStatus(running=False, pid=None))
    original = bot.adapter.get_profile_messages
    calls = []

    def transfer():
        calls.append(point)
        setup.save({'profile_owners': {**bot.settings.profile_owners, key: [300]}})

    def read(*args, **kwargs):
        data = original(*args, **kwargs)
        transfer()
        return data

    def missing(*_args):
        transfer()
        raise TelegramAPIError('editMessageText', 400, 'message to edit not found')

    if point == 'render':
        monkeypatch.setattr(bot.adapter, 'get_profile_messages', read)
    else:
        monkeypatch.setattr(bot.api, 'edit_message_text', missing)
    bot.api.messages.clear()
    bot.process_update(callback(200, f'p:{profile_token(key)}:messages'))
    assert calls == [point]
    assert 'only-for-current-owner' not in str(bot.api.messages)
    assert 200 not in bot.pending_profile_inputs


def test_transfer_during_message_lookup_blocks_return_to_shared_text(bot, monkeypatch):
    key = owned_key(bot, 200)
    bot.adapter.save_profile_messages(key, 'Personal draft')
    bot.process_update(callback(200, f'p:{profile_token(key)}:messages'))
    data = button_data(bot, ':shared_messages:')
    setup = TelegramSetup(bot.adapter)
    monkeypatch.setattr(bot.adapter, 'get_telegram_bot_status', lambda: WorkerStatus(running=False, pid=None))
    original = bot.adapter.get_profile_messages

    def transfer(*args, **kwargs):
        current = original(*args, **kwargs)
        monkeypatch.setattr(bot.adapter, 'get_profile_messages', original)
        setup.save({'profile_owners': {**bot.settings.profile_owners, key: [300]}})
        return current

    monkeypatch.setattr(bot.adapter, 'get_profile_messages', transfer)
    bot.process_update(callback(200, data))
    assert original(key)['text'] == 'Personal draft'
    assert 200 not in bot.pending_profile_inputs


@pytest.mark.parametrize('command', ['/diag', '/status'])
def test_private_command_does_not_return_data_after_admin_demotion(bot, monkeypatch, command):
    def demote(*_args):
        path = bot.adapter.telegram_config_path
        config = json.loads(path.read_text())
        config['admin_chat_ids'] = [300]
        path.write_text(json.dumps(config))
        return 'private-admin-report'

    if command == '/diag':
        monkeypatch.setattr(bot.adapter, 'render_diagnostics_text', demote)
    else:
        monkeypatch.setattr(bot, '_view_status', demote)
    bot.api.messages.clear()
    bot.process_update(message(100, command))
    assert 'private-admin-report' not in str(bot.api.messages)


def test_pending_streak_does_not_replace_a_more_recent_count(bot):
    key = add_recipient(bot, 200, 'target')
    bot.adapter.set_target_streak('target', 7, key)
    bot.process_update(callback(200, button_data(bot, ':streak:0:')))
    bot.adapter.set_target_streak('target', 8, key)
    bot.process_update(message(200, '12'))
    assert bot.adapter.get_target_state('target', key)['streak_count'] == 8
    assert 200 not in bot.pending_profile_inputs
    assert 'изменилась' in bot.api.messages[-1][1]
    bot.process_update(message(200, '12'))
    assert bot.adapter.get_target_state('target', key)['streak_count'] == 8
    bot.process_update(callback(200, f'p:{profile_token(key)}:open'))
    bot.process_update(callback(200, button_data(bot, ':streak:0:')))
    assert '8' in bot.api.messages[-1][1]
    bot.process_update(message(200, '12'))
    assert bot.adapter.get_target_state('target', key)['streak_count'] == 12


def test_failed_input_can_be_corrected_without_reopening_form(bot):
    key = add_recipient(bot, 200, 'target')
    bot.process_update(callback(200, button_data(bot, ':streak:0:')))
    bot.process_update(message(200, 'not a number'))
    assert 200 in bot.pending_profile_inputs
    assert any(item['callback_data'] == 'input:cancel' for item in buttons(bot))
    bot.process_update(message(200, '318'))
    assert bot.adapter.get_target_state('target', key)['streak_count'] == 318


def test_login_button_opens_instructions_before_any_chrome_window(bot, monkeypatch):
    key = owned_key(bot, 200)
    monkeypatch.setattr(bot.adapter, 'begin_dedicated_login', lambda *_a: pytest.fail('Chrome opened by navigation'))
    monkeypatch.setattr(bot.adapter, 'profile_login_confirmed', lambda *_a: True)
    bot.process_update(callback(200, f'p:{profile_token(key)}:open'))
    labels = [item['text'] for item in buttons(bot)]
    assert '🔐 Войти в TikTok' not in labels
    bot.process_update(callback(200, f'p:{profile_token(key)}:login_info'))
    assert 'Как войти' in bot.api.messages[-1][1]
    assert any(item['callback_data'].endswith(':login_qr') for item in buttons(bot))
    assert any(item['callback_data'].endswith(':login_password') for item in buttons(bot))
    assert any(item['callback_data'].endswith(':login') for item in buttons(bot))


def test_old_chrome_open_button_leaves_current_qr_login_intact(bot, monkeypatch):
    key = owned_key(bot, 200)
    current = LoginSession('current', key, 200, 'qr')
    bot.login.sessions[current.id] = current
    monkeypatch.setattr(bot.adapter, 'begin_dedicated_login', lambda *_a: pytest.fail('unexpected Chrome launch'))
    bot.process_update(callback(200, f'p:{profile_token(key)}:login'))
    assert not current.stop.is_set()
    assert 'Вход уже начат' in bot.api.messages[-1][1]


@pytest.mark.parametrize('operation', ['login', 'verify', 'cancel_login', 'cancel_qr'])
@pytest.mark.parametrize('change', ['transfer', 'deleted', 'demoted'])
def test_login_buttons_cannot_modify_a_profile_after_losing_access(bot, monkeypatch, operation, change):
    key = owned_key(bot, 200)
    actor = 100 if change == 'demoted' else 200
    session = LoginSession('current', key, 200, 'qr')
    if operation == 'login':
        command = f'p:{profile_token(key)}:login'
    else:
        if operation == 'cancel_qr':
            bot.login.sessions[session.id] = session
            show_pending_login(bot, key, flow='telegram', id=session.id)
        else:
            show_pending_login(bot, key, mode='active')
        command = button_data(bot, ':verify:' if operation == 'verify' else ':cancel_login:')
    original = bot._login_attempt
    changed = []

    def read_attempt(profile):
        attempt = original(profile)
        change_profile_access(bot, profile, change)
        changed.append(profile)
        return attempt

    monkeypatch.setattr(bot, '_login_attempt', read_attempt)
    calls = []
    for action in ('begin_dedicated_login', 'finish_dedicated_login', 'cancel_dedicated_login'):
        monkeypatch.setattr(bot.adapter, action, lambda profile, **_kw: calls.append(profile) or {})
    bot.process_update(callback(actor, command))
    assert changed == [key]
    assert not calls and not session.stop.is_set()


def test_cancel_interrupted_telegram_login_after_bot_restart(bot, monkeypatch):
    key = owned_key(bot, 200)
    pending = show_pending_login(bot, key, mode='staged', flow='telegram', id='abandoned')
    monkeypatch.setattr('yara_app.project_adapter.chrome_profile_running', lambda _p: False)
    command = button_data(bot, ':cancel_login:')
    bot.process_update(callback(200, command))
    assert not pending.exists()
    bot.process_update(callback(200, command))
    assert 'устарела' in bot.api.messages[-1][1]


def test_pending_login_has_clear_finish_and_cancel_buttons(bot):
    key = owned_key(bot, 200)
    pending = show_pending_login(bot, key)
    _, revision = read_login_attempt(pending)
    for operation in ('verify', 'cancel_login'):
        command = button_data(bot, f':{operation}:')
        assert command == f'p:{profile_token(key)}:{operation}:{revision}'
        assert len(command.encode()) <= 64


@pytest.mark.parametrize('operation', ['verify', 'cancel_login'])
def test_stale_login_button_cannot_change_a_new_chrome_attempt(bot, monkeypatch, operation):
    key = owned_key(bot, 200)
    pending = show_pending_login(bot, key, mode='active', id='old')
    command = button_data(bot, f':{operation}:')
    for method in ('finish_dedicated_login', 'cancel_dedicated_login'):
        monkeypatch.setattr(bot.adapter, method, lambda *_a, **_kw: pytest.fail('unexpected Chrome action'))
    bot.process_update(callback(200, command.rsplit(':', 1)[0]))
    assert 'устарела' in bot.api.messages[-1][1]
    pending.write_text(json.dumps({'mode': 'active', 'id': 'new'}))
    bot.process_update(callback(200, command))
    assert 'устарела' in bot.api.messages[-1][1]
    pending.unlink()
    bot.process_update(callback(200, command))
    assert 'устарела' in bot.api.messages[-1][1]


@pytest.mark.parametrize('change', ['none', 'marker', 'session', 'during_cancel'])
def test_login_panel_cancels_only_matching_telegram_session(bot, monkeypatch, change):
    key = owned_key(bot, 200)
    original = LoginSession('old', key, 200, 'qr')
    replacement = LoginSession('new', key, 200, 'qr')
    bot.login.sessions[original.id] = original
    pending = show_pending_login(bot, key, flow='telegram', id=original.id)
    command = button_data(bot, ':cancel_login:')
    assert all(':verify' not in button['callback_data'] for button in buttons(bot))
    monkeypatch.setattr(bot.adapter, 'cancel_dedicated_login', lambda *_a, **_kw: pytest.fail('Chrome action'))
    if change == 'marker':
        pending.write_text(json.dumps({'flow': 'telegram', 'id': replacement.id}))
    elif change == 'session':
        bot.login.sessions = {replacement.id: replacement}
    elif change == 'during_cancel':
        def replace_before_cancel(profile):
            assert profile == key
            bot.login.sessions = {replacement.id: replacement}
            return original
        monkeypatch.setattr(bot.login, 'for_profile', replace_before_cancel)
    bot.process_update(callback(200, command))
    assert not replacement.stop.is_set()
    assert original.stop.is_set() == (change == 'none')
    if change != 'none':
        assert 'устарела' in bot.api.messages[-1][1]


def test_many_profiles_and_recipients_are_reachable_through_pages(bot):
    for index in range(9):
        bot.adapter.create_profile(f'extra_{index}')
    bot.process_update(callback(100, 'nav:recipients'))
    assert any(item['callback_data'] == 'nav:recipients:1' for item in buttons(bot))
    bot.process_update(callback(100, 'nav:recipients:1'))
    assert '2/2' in bot.api.messages[-1][1]
    key = owned_key(bot, 200)
    for index in range(9):
        bot.adapter.add_target(key, f'target{index}', '@target' + str(index))
    bot.process_update(callback(200, f'p:{profile_token(key)}:open:1'))
    assert button_data(bot, ':target:8:')
    assert all(len(item['callback_data'].encode()) <= 64 for item in buttons(bot))


def test_telegram_command_with_bot_suffix_opens_correct_menu(bot):
    bot.process_update(message(200, '/status@some_bot'))
    assert 'Адресатов:' in bot.api.messages[-1][1]


def test_foreign_actor_or_group_cannot_trigger_private_action(bot, monkeypatch):
    key = owned_key(bot, 200)
    monkeypatch.setattr(bot.adapter, 'start_profile_worker', lambda *_a: pytest.fail('wrong actor started sending'))
    item = callback(200, f'p:{profile_token(key)}:start')
    item['callback_query']['from'] = {'id': 300}
    bot.process_update(item)
    item['callback_query']['from']['id'] = 200
    item['callback_query']['message']['chat']['type'] = 'group'
    bot.process_update(item)


def test_backlog_beyond_first_hundred_is_coalesced_without_running_actions(bot, monkeypatch):
    key = owned_key(bot, 200)
    monkeypatch.setattr(bot.adapter, 'start_profile_worker', lambda *_a: pytest.fail('backlog started sending'))
    first = [{**callback(200, 'nav:main'), 'update_id': i} for i in range(100)]
    last = [{**callback(200, f'p:{profile_token(key)}:start'), 'update_id': 100}]
    calls = []
    monkeypatch.setattr(bot.api, 'get_updates', lambda offset, timeout: calls.append((offset, timeout)) or last, raising=False)
    before = len(bot.api.messages)
    bot._consume_startup_updates(bot._drain_startup_updates(first))
    assert calls == [(100, 0)]
    assert bot.offset == 101
    assert len(bot.api.messages) == before + 1


def test_old_index_toggle_does_not_disable_different_profile(bot):
    before = bot.adapter.profiles_path.read_bytes()
    bot.process_update(callback(100, 'act:profile:toggle:1'))
    assert bot.adapter.profiles_path.read_bytes() == before


def test_telegram_launch_bypasses_only_this_run_without_changing_saved_timer(bot, monkeypatch):
    key = add_recipient(bot, 200, 'target')
    adapter = bot.adapter
    state_dir = adapter._get_profile_state_dir(key)
    state_dir.mkdir(parents=True, exist_ok=True)
    timer = state_dir / 'last_sent_target.txt'
    timer.write_text('original-timestamp')
    adapter.main_script_path.parent.mkdir(parents=True, exist_ok=True)
    adapter.main_script_path.write_text('# fake worker')
    launches = []
    monkeypatch.setattr(adapter, '_launch_python_process', lambda **kw: launches.append(kw) or WorkerStatus(running=True, pid=123))
    monkeypatch.setattr(adapter, 'reset_target_cooldown', lambda *_a: pytest.fail('timer reset'))
    active = adapter.get_control_state()['active_profile']
    monkeypatch.setattr(bot.adapter, 'profile_login_confirmed', lambda _key: True)
    bot.process_update(callback(200, start_data(bot, 200, key)))
    assert launches[-1]['extra_args'] == [key, '--telegram-manual']
    assert timer.read_text() == 'original-timestamp'
    assert adapter.get_control_state()['active_profile'] == active
    # The next normal launch must not inherit the one-run option.
    adapter.start_profile_worker(key)
    assert launches[-1]['extra_args'] == [key]


@pytest.mark.parametrize('operation', ['start', 'restart'])
def test_admin_global_telegram_launch_also_bypasses_cooldown(bot, monkeypatch, operation):
    key = add_recipient(bot, 200, 'recipient')
    bot.adapter.set_active_profile_key(key)
    calls = []
    monkeypatch.setattr(bot.adapter, 'worker_status_from_state', lambda _state: WorkerStatus(running=False, pid=None))
    monkeypatch.setattr(bot.adapter, 'stop_worker', lambda: WorkerStatus(running=False, pid=None))
    monkeypatch.setattr(bot.adapter, 'start_profile_worker', lambda key, **kw: calls.append((key, kw)) or WorkerStatus(running=True, pid=123))
    bot.process_update(callback(100, 'nav:control'))
    command = button_data(bot, f'act:worker:{operation}')
    assert len(command.encode()) <= 64
    bot.process_update(callback(100, command))
    assert calls == [(bot.adapter.get_control_state()['active_profile'], {'ignore_cooldown': True, 'requester_id': 100})]


@pytest.mark.parametrize('operation,change', [('start', 'profile'), ('restart', 'text'), ('restart', 'pause'),
                                               ('start', 'mode'), ('restart', 'worker'), ('stop', 'worker')])
def test_admin_stale_worker_button_does_not_change_any_run(bot, monkeypatch, operation, change):
    key = add_recipient(bot, 200, 'recipient')
    other = add_recipient(bot, 300, 'another')
    bot.adapter.set_active_profile_key(key)
    worker = WorkerStatus(running=operation != 'start', pid=123, started_at=1)
    monkeypatch.setattr(bot.adapter, 'worker_status_from_state', lambda _state: worker)
    monkeypatch.setattr(bot.adapter, '_running_worker_profile', lambda _status: other)
    monkeypatch.setattr(bot.adapter, 'stop_worker', lambda: pytest.fail('stale stop'))
    monkeypatch.setattr(bot.adapter, 'start_profile_worker', lambda *a, **k: pytest.fail('stale launch'))
    bot.process_update(callback(100, 'nav:control'))
    command = button_data(bot, f'act:worker:{operation}')
    assert len(command.encode()) <= 64
    if change == 'profile':
        bot.adapter.set_active_profile_key(other)
    elif change == 'text':
        bot.adapter.save_profile_messages(key, 'Another text')
    elif change == 'pause':
        bot.adapter.update_control_state({'paused': True})
    elif change == 'mode':
        bot.adapter.update_control_state({'dry_run': not bot.adapter.get_control_state().get('dry_run')})
    else:
        worker.started_at = 2
    bot.process_update(callback(100, command))
    assert 'устарела' in bot.api.messages[-1][1]


@pytest.mark.parametrize('admin', [False, True])
def test_stop_rechecks_actor_rights_after_wait_for_worker(bot, monkeypatch, admin):
    key = owned_key(bot, 200)
    worker = WorkerStatus(running=True, pid=456, started_at=1)
    setup = TelegramSetup(bot.adapter)
    if admin:
        setup.change_access(100, 200, 'admin')
    monkeypatch.setattr(bot.adapter, 'worker_status_from_state', lambda _state: worker)
    monkeypatch.setattr(bot.adapter, '_running_worker_profile', lambda _status: key)
    bot.process_update(callback(200, 'nav:control' if admin else 'nav:main'))
    command = button_data(bot, ':stop:')
    stopped = []
    monkeypatch.setattr(bot.adapter, 'stop_profile_worker', lambda key: stopped.append(key) or worker)
    monkeypatch.setattr(bot.adapter, 'stop_worker', lambda: stopped.append('all') or worker)

    def wait_for_status(*_args):
        setup.change_access(100, 200, 'user' if admin else 'revoke')
        return worker

    monkeypatch.setattr(bot.adapter, 'get_worker_status' if admin else 'get_profile_worker_status', wait_for_status)
    bot.process_update(callback(200, command))
    assert not stopped


@pytest.mark.parametrize('change', ['transfer', 'delete'])
def test_long_validation_does_not_show_panel_to_former_owner(bot, monkeypatch, change):
    key = owned_key(bot, 200)
    setup = TelegramSetup(bot.adapter)
    monkeypatch.setattr(bot.adapter, 'get_telegram_bot_status', lambda: WorkerStatus(running=False, pid=None))

    pending = show_pending_login(bot, key, mode='active')
    command = button_data(bot, ':verify:')

    def validate(profile, *, expected_revision):
        assert expected_revision == read_login_attempt(pending)[1]
        if change == 'transfer':
            setup.save({'profile_owners': {**bot.settings.profile_owners, profile: [300]}})
        else:
            data = json.loads(bot.adapter.profiles_path.read_text())
            del data[profile]
            bot.adapter.profiles_path.write_text(json.dumps(data))
        return {'verified': True, 'message': 'private result'}

    monkeypatch.setattr(bot.adapter, 'finish_dedicated_login', validate)
    bot.api.messages.clear()
    bot.process_update(callback(200, command))
    assert 'private result' not in str(bot.api.messages)
    assert 'недоступен' in bot.api.messages[-1][1]


def test_old_profile_stop_cannot_cancel_later_run_or_queue_entry(bot, monkeypatch):
    key = owned_key(bot, 200)
    worker = WorkerStatus(running=True, pid=456, started_at=1)
    monkeypatch.setattr(bot.adapter, 'worker_status_from_state', lambda _state: worker)
    monkeypatch.setattr(bot.adapter, '_running_worker_profile', lambda _status: key)
    monkeypatch.setattr(bot.adapter, 'stop_profile_worker', lambda *_a: pytest.fail('stale stop'))
    bot.process_update(callback(200, 'nav:main'))
    command = button_data(bot, ':stop')
    worker.started_at = 2
    bot.process_update(callback(200, command))
    assert 'устарела' in bot.api.messages[-1][1]
    monkeypatch.setattr(bot.adapter, 'worker_status_from_state', lambda _state: WorkerStatus(running=False, pid=None))
    bot.process_update(callback(200, command))
    assert 'устарела' in bot.api.messages[-1][1]


@pytest.mark.parametrize('operation', ['restart', 'stop'])
def test_admin_only_current_button_can_stop_running_worker(bot, monkeypatch, operation):
    key = add_recipient(bot, 200, 'recipient')
    bot.adapter.set_active_profile_key(key)
    calls = []
    monkeypatch.setattr(bot.adapter, 'worker_status_from_state', lambda _state: WorkerStatus(running=True, pid=456, started_at=2))
    monkeypatch.setattr(bot.adapter, 'stop_worker', lambda: calls.append('stop'))
    monkeypatch.setattr(bot.adapter, 'start_profile_worker', lambda profile, **kw: calls.append(profile))
    if operation == 'stop':
        def broken(_key):
            raise OSError('unreadable')
        monkeypatch.setattr(bot.adapter, 'get_profile_messages', broken)
    bot.process_update(callback(100, f'act:worker:{operation}'))
    assert not calls
    command = button_data(bot, f'act:worker:{operation}:')
    assert len(command.encode()) <= 64
    bot.process_update(callback(100, command))
    assert calls == (['stop', key] if operation == 'restart' else ['stop'])


@pytest.mark.parametrize('method', ['qr', 'password'])
def test_telegram_login_choice_uses_exact_owned_profile_without_visible_window(bot, monkeypatch, method):
    key = owned_key(bot, 200)
    calls = []
    monkeypatch.setattr(bot.login, 'start', lambda profile, owner, mode: calls.append((profile, owner, mode)))
    monkeypatch.setattr(bot.adapter, 'begin_dedicated_login', lambda *_a: pytest.fail('visible window opened'))
    bot.process_update(callback(200, f'p:{profile_token(key)}:login_{method}'))
    assert calls == [(key, 200, method)]


def test_telegram_password_is_deleted_and_not_written_to_profile_or_echoed(bot, monkeypatch):
    before = bot.adapter.profiles_path.read_bytes()
    calls = []
    inputs = []
    monkeypatch.setattr(bot.login, 'current', lambda owner: SimpleNamespace(stage='password'))
    monkeypatch.setattr(bot.login, 'submit', lambda owner, value: inputs.append((owner, value)) or True)
    monkeypatch.setattr(bot.api, 'call', lambda method, payload: calls.append((method, payload)), raising=False)
    item = message(200, ' secret with spaces ')
    item['message']['message_id'] = 7
    bot.process_update(item)
    assert calls == [('deleteMessage', {'chat_id': 200, 'message_id': 7})]
    assert inputs == [(200, ' secret with spaces ')]
    assert 'secret with spaces' not in str(bot.api.messages)
    assert bot.adapter.profiles_path.read_bytes() == before


def test_old_start_button_rejected_after_text_changed(bot, monkeypatch):
    key = add_recipient(bot, 200, 'recipient')
    monkeypatch.setattr(bot.adapter, 'profile_login_confirmed', lambda _key: True)
    old = start_data(bot, 200, key)
    bot.adapter.save_profile_messages(key, 'Another text')
    monkeypatch.setattr(bot.adapter, 'start_profile_worker', lambda *a, **kw: pytest.fail('stale button'))
    bot.process_update(callback(200, old))
    assert 'устарела' in bot.api.messages[-1][1]


@pytest.mark.parametrize('admin', [False, True])
@pytest.mark.parametrize('change', ['skip', 'runtime', 'menu', 'rights', 'next_run', 'timeout', 'deleted'])
def test_stop_button_after_quick_exit_only_edits_current_authorized_menu(bot, monkeypatch, admin, change):
    from yara_app import telegram_control_bot as control

    adapter = bot.adapter
    key = add_recipient(bot, 200, 'recipient')
    adapter.set_active_profile_key(key)
    monkeypatch.setattr(adapter, 'profile_login_confirmed', lambda _key: True)
    worker = WorkerStatus(running=False, pid=None)
    monkeypatch.setattr(adapter, 'worker_status_from_state', lambda _state: worker)
    monkeypatch.setattr(adapter, '_running_worker_profile', lambda _status: key)

    def launch(*args, **kwargs):
        nonlocal worker
        worker = WorkerStatus(running=True, pid=456, started_at=2)
        return worker
    monkeypatch.setattr(adapter, 'start_profile_worker', launch)
    tasks = []

    def wait(pid, started_at):
        nonlocal worker
        if change == 'runtime':
            assert (pid, started_at) == (456, 2.5)
            worker = WorkerStatus(running=False, pid=None)
        else:
            assert (pid, started_at) == (456, 2)
        return change != 'timeout'

    monkeypatch.setattr(adapter, 'wait_for_worker_exit', wait)
    monkeypatch.setattr(control, 'Thread', lambda *, target, daemon: SimpleNamespace(start=lambda: tasks.append(target)))
    monkeypatch.setattr(control.time, 'sleep', lambda _delay: None)
    chat_id = 100 if admin else 200
    bot.process_update(callback(chat_id, 'nav:control' if admin else 'nav:main'))
    bot.process_update(callback(chat_id, button_data(bot, ':start:')))
    assert button_data(bot, ':stop:')
    assert len(tasks) == 1
    worker = WorkerStatus(running=False, pid=None)
    if change == 'menu':
        bot.process_update(callback(chat_id, 'nav:help'))
    elif change == 'rights':
        config = json.loads(adapter.telegram_config_path.read_text())
        if admin:
            config['admin_chat_ids'] = [300]
        else:
            config['profile_owners'][key] = [300]
        adapter.telegram_config_path.write_text(json.dumps(config))
    elif change == 'next_run':
        worker = WorkerStatus(running=True, pid=789, started_at=3)
    elif change == 'runtime':
        worker = WorkerStatus(running=True, pid=456, started_at=2.5)
    edits = []

    def edit(user, mid, text, reply_markup):
        edits.append((user, mid, reply_markup))
        if change == 'deleted':
            raise TelegramAPIError('editMessageText', 400, 'message to edit not found')
    monkeypatch.setattr(bot.api, 'edit_message_text', edit)
    monkeypatch.setattr(bot.api, 'send_message', lambda *a, **k: pytest.fail('must not send a new message'))
    tasks[0]()
    if change in ('skip', 'runtime', 'deleted'):
        assert len(edits) == 1 and edits[0][:2] == (chat_id, 1)
        commands = [b['callback_data'] for row in edits[0][2]['inline_keyboard'] for b in row]
        assert not any(':stop:' in command for command in commands)
        assert ('nav:control' if admin else f'p:{profile_token(key)}:open') in commands
    else:
        assert not edits


@pytest.mark.parametrize('owners', [[], [300]])
def test_previous_owner_cannot_reclaim_profile_by_message_or_start(bot, monkeypatch, owners):
    adapter = bot.adapter
    monkeypatch.setattr(adapter, 'get_telegram_bot_status', lambda: WorkerStatus(running=False, pid=None))
    key = owned_key(bot, 200)
    command = f'p:{profile_token(key)}:messages'
    bot.process_update(callback(200, command))
    assert 200 in bot.pending_profile_inputs
    before = adapter.get_profile_messages(key)
    profiles = adapter.profiles_path.read_bytes()
    setup = TelegramSetup(adapter)
    setup.save({'profile_owners': {**bot.settings.profile_owners, key: owners}})
    bot.process_update(message(200, 'must not be saved', 'changed'))
    assert adapter.get_profile_messages(key) == before
    assert 200 not in bot.pending_profile_inputs
    bot.process_update(message(200, '/start', 'changed'))
    assert adapter.profiles_path.read_bytes() == profiles
    assert bot.settings.profile_owners.get(key, []) == owners
    bot.process_update(callback(200, command))
    assert 200 not in bot.pending_profile_inputs
    assert not bot._login_allowed(200, key)
    with pytest.raises(PermissionError):
        adapter.worker_queue().authorize(key, 200)
    if owners:
        bot.process_update(callback(300, command))
        bot.process_update(message(300, 'new owner', 'bob'))
        assert adapter.get_profile_messages(key)['text'] == 'new owner'


@pytest.mark.parametrize('desktop', [False, True])
def test_admin_can_reinvite_user_to_unassigned_personal_profile(bot, monkeypatch, desktop):
    adapter = bot.adapter
    setup = TelegramSetup(adapter)
    monkeypatch.setattr(adapter, 'get_telegram_bot_status', lambda: WorkerStatus(running=False, pid=None))
    key = add_recipient(bot, 200, 'kept_target')
    setup.change_access(100, 200, 'revoke')
    if desktop:
        setup.save({'allowed_chat_ids': [200, 300]})
    else:
        setup.change_access(100, 200, 'user')
    bot.process_update(message(200, '/start', 'alice'))
    assert owned_key(bot, 200) == key
    assert next(p for p in adapter.get_profiles() if p.key == key).raw['targets'][0]['name'] == 'kept_target'


def test_revocation_discard_pending_input_and_other_admin_confirmation(bot):
    key = owned_key(bot, 200)
    before = bot.adapter.get_profile_messages(key)
    bot.process_update(message(100, '/admin 300'))
    bot.process_update(callback(300, 'access:role:200:admin'))
    confirm = button_data(bot, 'access:confirm:')
    bot.process_update(callback(200, f'p:{profile_token(key)}:messages'))
    assert 200 in bot.pending_profile_inputs
    bot.process_update(message(100, '/revoke 200'))
    notice = bot.api.messages[-1][1].lower()
    bot.process_update(callback(300, confirm))
    assert 200 not in bot.settings.allowed_chat_ids
    assert 'отозван' in notice
    bot.process_update(message(100, '/user 200'))
    bot.process_update(message(200, 'late message'))
    assert bot.adapter.get_profile_messages(key) == before


def test_add_existing_admin_shows_current_permissions_without_demoting(bot):
    bot.process_update(message(100, '/admin 300'))
    bot.process_update(callback(100, 'access:add'))
    bot.process_update(message(100, '300'))
    assert 'администратор' in bot.api.messages[-1][1].lower()
    assert 100 not in bot.access_confirmations
    assert bot._is_admin(300)


def test_returning_user_cannot_reclaim_reassigned_profile(bot, monkeypatch):
    setup = TelegramSetup(bot.adapter)
    monkeypatch.setattr(bot.adapter, 'get_telegram_bot_status', lambda: WorkerStatus(running=False, pid=None))
    key = owned_key(bot, 200)
    setup.change_access(100, 200, 'revoke')
    setup.save({'profile_owners': {key: [300]}})
    setup.change_access(100, 200, 'user')
    bot.process_update(message(200, '/start', 'alice'))
    assert bot.settings.profile_owners[key] == [300]
    assert 'администратору' in bot.api.messages[-1][1].lower()
    assert key not in bot.api.messages[-1][1]
    bot.process_update(message(200, '/status', 'alice'))
    assert 'администратору' in bot.api.messages[-1][1].lower()


@pytest.mark.parametrize('release', ['unassign', 'revoke', 'remove_from_desktop'])
@pytest.mark.parametrize('desktop', [False, True])
def test_former_creator_cannot_reclaim_released_profile_after_transfer(bot, monkeypatch, release, desktop):
    app = bot.adapter
    monkeypatch.setattr(app, 'get_telegram_bot_status', lambda: WorkerStatus(running=False, pid=None))
    setup = TelegramSetup(app)
    key = add_recipient(bot, 200, 'kept_target')
    bob = owned_key(bot, 300)
    before = app.profiles_path.read_bytes()
    setup.change_access(100, 200, 'revoke')
    setup.save({'profile_owners': {key: [300], bob: [300]}})
    if release == 'unassign':
        setup.save({'profile_owners': {bob: [300]}})
    elif release == 'revoke':
        setup.change_access(100, 300, 'revoke')
    else:
        setup.save({'allowed_chat_ids': [100]})
    if desktop:
        setup.save({'allowed_chat_ids': [100, 200, 300]})
    else:
        setup.change_access(100, 200, 'user')
        setup.change_access(100, 300, 'user')
    bot.process_update(message(200, '/start', 'alice'))
    assert not bot._can_access_profile(200, key)
    assert bot._can_access_profile(100, key)
    assert bot._can_access_profile(300, bob)
    assert app.profiles_path.read_bytes() == before
    setup.save({'profile_owners': {key: [200], bob: [300]}})
    setup.change_access(100, 200, 'revoke')
    setup.change_access(100, 200, 'user')
    bot.process_update(message(200, '/start', 'alice'))
    assert bot._can_access_profile(200, key)


def test_reinviting_user_preserves_explicit_profile_removal(bot, monkeypatch):
    app = bot.adapter
    monkeypatch.setattr(app, 'get_telegram_bot_status', lambda: WorkerStatus(running=False, pid=None))
    setup = TelegramSetup(app)
    key = owned_key(bot, 200)
    setup.save({'profile_owners': {**bot.settings.profile_owners, key: []}})
    setup.change_access(100, 200, 'revoke')
    setup.change_access(100, 200, 'user')
    bot.process_update(message(200, '/start', 'alice'))
    assert not bot._can_access_profile(200, key)


@pytest.mark.parametrize('released', [False, True])
def test_reinvitation_after_profile_case_change_cannot_claim_transferred_profile(bot, monkeypatch, released):
    app = bot.adapter
    setup = TelegramSetup(app)
    monkeypatch.setattr(app, 'get_telegram_bot_status', lambda: WorkerStatus(running=False, pid=None))
    key = owned_key(bot, 200)
    bob = owned_key(bot, 300)
    setup.change_access(100, 200, 'revoke')
    setup.save({'profile_owners': {key: [300], bob: [300]}})
    if released:
        setup.save({'profile_owners': {bob: [300]}})
    raw = json.loads(app.profiles_path.read_text())
    raw[key.upper()] = raw.pop(key)
    app.profiles_path.write_text(json.dumps(raw))
    setup.change_access(100, 200, 'user')
    bot.process_update(message(200, '/start', 'ALICE'))
    assert not bot._can_access_profile(200, key.upper())
    assert bot._can_access_profile(300, bob)


@pytest.mark.parametrize('desktop', [False, True])
def test_removing_current_owner_does_not_restore_stale_creator_grant(bot, monkeypatch, desktop):
    app = bot.adapter
    setup = TelegramSetup(app)
    monkeypatch.setattr(app, 'get_telegram_bot_status', lambda: WorkerStatus(running=False, pid=None))
    key = owned_key(bot, 200)
    config = json.loads(app.telegram_config_path.read_text())
    config['allowed_chat_ids'].remove(200)
    config['profile_owners'][key] = '200, 300'
    app.telegram_config_path.write_text(json.dumps(config))
    if desktop:
        setup.save({'allowed_chat_ids': [100]})
    else:
        setup.change_access(100, 300, 'revoke')
    setup.change_access(100, 200, 'user')
    bot.process_update(message(200, '/start', 'alice'))
    assert not bot._can_access_profile(200, key)


def test_old_string_owner_mapping_consistent_across_menu_login_and_queue(bot):
    adapter = bot.adapter
    key = owned_key(bot, 200)
    config = json.loads(adapter.telegram_config_path.read_text())
    config['profile_owners'][key] = '200'
    adapter.telegram_config_path.write_text(json.dumps(config))
    bot.process_update(callback(200, f'p:{profile_token(key)}:open'))
    assert bot._can_access_profile(200, key)
    assert bot._login_allowed(200, key)
    adapter.worker_queue().authorize(key, 200)


@pytest.mark.parametrize('desktop', [False, True])
def test_invitation_does_not_restore_stale_assignment_to_someone_elses_profile(bot, monkeypatch, desktop):
    adapter = bot.adapter
    mine, foreign = owned_key(bot, 200), owned_key(bot, 300)
    config = json.loads(adapter.telegram_config_path.read_text())
    config['allowed_chat_ids'].remove(200)
    config['profile_owners'][foreign] = '200, 300'
    adapter.telegram_config_path.write_text(json.dumps(config))
    setup = TelegramSetup(adapter)
    if desktop:
        monkeypatch.setattr(adapter, 'get_telegram_bot_status', lambda: WorkerStatus(running=False, pid=None))
        setup.save({'allowed_chat_ids': [200, 300]})
    else:
        setup.change_access(100, 200, 'user')
    bot.process_update(message(200, '/start', 'alice'))
    assert bot.settings.profile_owners[foreign] == [300]
    assert bot.settings.profile_owners[mine] == [200]
    assert not bot._login_allowed(200, foreign)
    with pytest.raises(PermissionError):
        adapter.worker_queue().authorize(foreign, 200)


def test_login_result_cannot_cross_a_bot_replacement(bot, monkeypatch):
    key = owned_key(bot, 200)
    session = SimpleNamespace(owner=200, stage='done', profile=key)
    assert bot._login_allowed(200, key)
    data = json.loads(bot.adapter.telegram_config_path.read_text())
    data['token'] = 'test-replacement-token'
    bot.adapter.telegram_config_path.write_text(json.dumps(data))
    bot.api.messages.clear()
    monkeypatch.setattr(TelegramSetup, '_call', lambda *_a, **_kw: pytest.fail('unexpected upload'))
    assert not bot._login_allowed(200, key)
    bot._login_event(session, 'private-login-result')
    bot._login_event(session, 'private-login-result', photo='test-only')
    assert not bot.api.messages


@pytest.mark.parametrize('change', ['cancel', 'profile', 'shared', 'expired', 'other_user', 'text_input'])
def test_return_to_shared_requires_current_consent(bot, change):
    key = owned_key(bot, 200)
    bot.adapter.save_profile_messages(key, 'Mine')
    bot.adapter.save_message_pool_text_raw('Private pool text')
    bot.process_update(callback(200, f'p:{profile_token(key)}:messages'))
    bot.process_update(callback(200, button_data(bot, ':shared_messages:')))
    apply = button_data(bot, ':shared_apply:')
    assert 'Private pool text' not in bot.api.messages[-1][1]
    assert 'удалён' in bot.api.messages[-1][1] and len(apply.encode()) <= 64
    if change == 'cancel':
        bot.process_update(callback(200, 'input:cancel'))
    elif change == 'profile':
        bot.adapter.save_profile_messages(key, 'Updated')
    elif change == 'shared':
        bot.adapter.save_message_pool_text_raw('Another pool')
    elif change == 'expired':
        bot.pending_profile_inputs[200]['created_at'] -= 601
    elif change == 'text_input':
        bot.process_update(message(200, 'Do not replace my text'))
        assert bot.adapter.get_profile_messages(key)['text'] == 'Mine'
        bot.process_update(callback(200, 'input:cancel'))
    bot.process_update(callback(300 if change == 'other_user' else 200, apply))
    assert bot.adapter.get_profile_messages(key)['text'] == ('Updated' if change == 'profile' else 'Mine')


def test_unpause_from_control_rechecks_the_waiting_queue(bot, monkeypatch):
    key = add_recipient(bot, 200, 'recipient')
    profile = next(p for p in bot.adapter.get_profiles() if p.key == key)
    queue = bot.adapter.worker_queue()
    calls = []
    monkeypatch.setattr(bot.adapter, 'resume_worker_queue', lambda: calls.append(True) or True)
    bot.process_update(callback(100, 'act:pause:on'))
    empty = button_data(bot, 'act:pause:off:')
    queue.enqueue_locked(profile, requester=200)
    bot.process_update(callback(100, 'nav:control'))
    old = button_data(bot, 'act:pause:off:')
    queue.cancel(key)
    queue.enqueue_locked(profile, requester=200)
    for command in [empty, old, 'act:pause:off']:
        bot.process_update(callback(100, command))
        assert not calls and bot.adapter.get_control_state()['paused']
    bot.process_update(callback(100, 'nav:control'))
    current = button_data(bot, 'act:pause:off:')
    assert len(current.encode()) <= 64
    bot.process_update(callback(100, current))
    assert calls == [True] and not bot.adapter.get_control_state()['paused']


@pytest.mark.parametrize('admin', [True, False])
def test_stop_rejects_reused_pid_without_launch_time(bot, monkeypatch, admin):
    import hashlib

    key = add_recipient(bot, 200, 'recipient')
    bot.adapter.set_active_profile_key(key)
    worker = WorkerStatus(running=True, pid=456, started_at=None)
    monkeypatch.setattr(bot.adapter, 'worker_status_from_state', lambda _state: worker)
    monkeypatch.setattr(bot.adapter, '_running_worker_profile', lambda _status: key)
    calls = []
    monkeypatch.setattr(bot.adapter, 'stop_worker', lambda: calls.append('all') or worker)
    monkeypatch.setattr(bot.adapter, 'stop_profile_worker', lambda *_: calls.append('profile') or worker)
    chat_id = 100 if admin else 200
    # A previous version offered this button even when the start time was missing.
    old = hashlib.sha256(repr((456, None)).encode()).hexdigest()[:16]
    prefix = 'act:worker:' if admin else f'p:{profile_token(key)}:'
    bot.process_update(callback(chat_id, prefix + 'stop:' + old))
    assert not calls
    bot.process_update(callback(chat_id, 'nav:control' if admin else 'nav:main'))
    assert 'время запуска' in bot.api.messages[-1][1].lower()
    assert not any(':stop:' in b['callback_data'] or ':restart:' in b['callback_data'] for b in buttons(bot))


def test_admin_sees_recovery_reason_before_unpausing(bot):
    add_recipient(bot, 200, 'recipient')
    bot.process_update(callback(100, 'act:pause:on'))
    old = button_data(bot, 'act:pause:off:')
    bot.adapter.control_state_path.unlink()
    bot.process_update(callback(100, old))
    assert bot.adapter.get_control_state()['paused']
    bot.process_update(callback(100, 'nav:control'))
    text = bot.api.messages[-1][1]
    assert 'Прежние настройки' in text and 'профиль расписания' in text
    assert 'Режим: проверка' in text
    assert not any(b['callback_data'].startswith('act:worker:') for b in buttons(bot))
    current = button_data(bot, 'act:pause:off:')
    assert current != old and len(current.encode()) <= 64
    bot.process_update(callback(100, current))
    state = bot.adapter.get_control_state()
    assert state['dry_run'] and not state['paused'] and not state.get('settings_recovered_at')


@pytest.mark.parametrize('change', ['revoke', 'transfer'])
def test_profile_list_repair_keeps_current_telegram_access(bot, change):
    from yara_app.project_adapter import DamagedSettings

    app = bot.adapter
    key = add_recipient(bot, 200, 'recipient')
    app.create_auth_backup(key)
    setup = TelegramSetup(app)
    if change == 'revoke':
        setup.change_access(100, 200, 'revoke')
    else:
        setup.save({'profile_owners': {**bot.settings.profile_owners, key: [300]}})
    current = app.telegram_config_path.read_bytes()
    app.profiles_path.write_text('{private-marker')
    with pytest.raises(DamagedSettings) as failure:
        app.ensure_runtime_files()
    choice, = app.backups.profile_recovery_choices()
    app.recover_damaged_settings(failure.value.revision, profile_copy=choice['id'])
    assert app.telegram_config_path.read_bytes() == current
    assert app.get_control_state()['dry_run'] and app.get_control_state()['paused']
    bot.process_update(callback(200, f'p:{profile_token(key)}:open'))
    assert not bot._can_access_profile(200, key)
    assert bot._can_access_profile(100, key)
    assert bot._can_access_profile(300, key) is (change == 'transfer')


@pytest.mark.parametrize('release_after_repair', [False, True])
def test_profile_list_repair_does_not_restore_former_creator_on_reinvite(bot, monkeypatch, release_after_repair):
    from yara_app.project_adapter import DamagedSettings

    app = bot.adapter
    monkeypatch.setattr(app, 'get_telegram_bot_status', lambda: WorkerStatus(running=False, pid=None))
    key = add_recipient(bot, 200, 'kept_target')
    bob = owned_key(bot, 300)
    app.create_auth_backup(key)
    setup = TelegramSetup(app)
    setup.change_access(100, 200, 'revoke')
    setup.save({'profile_owners': {key: [300], bob: [300]}})
    if not release_after_repair:
        setup.save({'profile_owners': {bob: [300]}})
    app.profiles_path.write_bytes(b'{damaged')
    with pytest.raises(DamagedSettings) as failure:
        app.ensure_runtime_files()
    choice, = app.backups.profile_recovery_choices()
    app.recover_damaged_settings(failure.value.revision, profile_copy=choice['id'])
    if release_after_repair:
        setup.save({'profile_owners': {bob: [300]}})
    setup.change_access(100, 200, 'user')
    before = app.profiles_path.read_bytes()
    for nick in ('alice', 'ALICE'):
        bot.process_update(message(200, '/start', nick))
        assert not bot._can_access_profile(200, key)
        assert app.profiles_path.read_bytes() == before
    records = {p.key: p.raw['source'] for p in app.get_profiles()}
    assert records[key]['targets'][0]['name'] == 'kept_target'
    assert records[bob]['telegram_owner_id'] == 300


def test_telegram_creation_cannot_claim_folder_missing_from_old_profile_list(bot):
    app = bot.adapter
    key = owned_key(bot, 200)
    home = app.base_dir / 'profiles' / key
    home.mkdir(parents=True, exist_ok=True)
    (home / 'marker').write_bytes(b'kept')
    setup = TelegramSetup(app)
    setup.change_access(100, 200, 'revoke')
    app.profiles_path.write_text('{"default": []}')
    setup.change_access(100, 200, 'user')
    bot.process_update(message(200, '/start', 'alice'))
    assert not bot._can_access_profile(200, key)
    assert (home / 'marker').read_bytes() == b'kept'


def test_telegram_creation_cannot_replace_damaged_profile_list(bot):
    from yara_app.project_adapter import DamagedSettings

    app = bot.adapter
    current = app.telegram_config_path.read_bytes()
    app.profiles_path.write_bytes(b'{damaged')
    with pytest.raises(DamagedSettings):
        TelegramSetup(app).ensure_user_profile(200, 'alice')
    assert app.profiles_path.read_bytes() == b'{damaged'
    assert app.telegram_config_path.read_bytes() == current
