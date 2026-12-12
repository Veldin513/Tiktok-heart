from __future__ import annotations

import io
import json
import os
import urllib.error
from types import SimpleNamespace

import pytest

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
        return SimpleNamespace(running=True) if operation in {'start', 'stop'} else {'ok': True}
    monkeypatch.setattr(bot.adapter, method, action)
    command = f'p:{profile_token(key)}:{operation}'
    if operation == 'start':
        command = start_data(bot, 200, key)
    elif operation == 'stop':
        monkeypatch.setattr(bot.adapter, 'get_worker_status', lambda: WorkerStatus(running=True, pid=456))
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
    monkeypatch.setattr(adapter, 'get_worker_status', lambda: WorkerStatus(running=True, pid=456))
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
    monkeypatch.setattr(bot.adapter, 'get_worker_status', lambda: WorkerStatus(running=True, pid=456))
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


def test_login_wait_menu_hides_other_users_and_cancels_only_own_job(bot, monkeypatch):
    from yara_app.worker_queue import WorkerQueue

    alice = add_recipient(bot, 200, 'alice_target')
    bob = add_recipient(bot, 300, 'bob_target')
    adapter = bot.adapter
    adapter.update_control_state({'paused': False, 'stop_requested': False})
    monkeypatch.setattr(adapter, 'get_worker_status', lambda: WorkerStatus(False, None))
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
    monkeypatch.setattr(TelegramSetup, '_call', lambda self, method, payload: calls.append(payload['chat_id']) or {'message_id': 1})
    notify_worker_result(bot.adapter, {'profile_name': owned_key(bot, 200), 'results': []}, status='failed', reason='offline')
    assert calls == [100, 200]


def test_bot_accepts_its_own_windows_python_launcher(bot, monkeypatch):
    adapter = bot.adapter
    adapter._write_pid_file(adapter.telegram_lock_path, 777)
    monkeypatch.setattr(os, 'getppid', lambda: 777)
    monkeypatch.setattr(adapter, '_pid_exists', lambda _pid: True)
    monkeypatch.setattr(adapter, '_pid_matches_script', lambda pid, script: pid == 777)
    assert bot._acquire_instance_lock()
    bot._release_instance_lock()


def test_status_does_not_overwrite_child_owned_pid_file(bot, monkeypatch):
    adapter = bot.adapter
    adapter.update_control_state({'telegram_bot_pid': 111, 'telegram_bot_started_at': 1})
    adapter._write_pid_file(adapter.telegram_lock_path, 222)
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
    monkeypatch.setattr(bot.adapter, 'get_worker_status', lambda: WorkerStatus(running=False, pid=None))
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
    monkeypatch.setattr(bot.adapter, 'get_worker_status', lambda: WorkerStatus(running=True, pid=456))
    monkeypatch.setattr(bot.adapter, '_running_worker_profile', lambda _worker: 'default')
    bot.process_update(callback(100, current))
    assert calls == [True]


def test_admin_cannot_restart_with_broken_queue_but_can_stop(bot, monkeypatch):
    adapter = bot.adapter
    key = add_recipient(bot, 200, 'recipient')
    adapter.set_active_profile_key(key)
    monkeypatch.setattr(adapter, 'get_worker_status', lambda: WorkerStatus(running=True, pid=456, started_at=2))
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
    monkeypatch.setattr(adapter, 'get_worker_status', lambda: worker)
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
    monkeypatch.setattr(adapter, 'get_worker_status', lambda: WorkerStatus(running=True, pid=456, started_at=2))
    monkeypatch.setattr(adapter, '_running_worker_profile', lambda _s: key)
    for user, route in [(200, 'nav:main'), (100, 'nav:control')]:
        bot.process_update(callback(user, route))
        assert any('Остановить проверку' in b['text'] for b in buttons(bot))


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
    monkeypatch.setattr(bot.adapter, 'get_worker_status', lambda: WorkerStatus(running=True, pid=456))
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


def test_pending_login_has_clear_finish_and_cancel_buttons(bot):
    from yara_app.native_login import LOGIN_PENDING
    key = owned_key(bot, 200)
    pending = bot.adapter._bot_profile_root(key) / 'browser' / LOGIN_PENDING
    pending.parent.mkdir(parents=True, exist_ok=True)
    pending.write_text('{}')
    bot.process_update(callback(200, f'p:{profile_token(key)}:open'))
    assert any(item['callback_data'].endswith(':verify') for item in buttons(bot))
    assert any(item['callback_data'].endswith(':cancel_login') for item in buttons(bot))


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
    monkeypatch.setattr(bot.adapter, 'get_worker_status', lambda: WorkerStatus(running=False, pid=None))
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
    monkeypatch.setattr(bot.adapter, 'get_worker_status', lambda: worker)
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


def test_old_profile_stop_cannot_cancel_later_run_or_queue_entry(bot, monkeypatch):
    key = owned_key(bot, 200)
    worker = WorkerStatus(running=True, pid=456, started_at=1)
    monkeypatch.setattr(bot.adapter, 'get_worker_status', lambda: worker)
    monkeypatch.setattr(bot.adapter, '_running_worker_profile', lambda _status: key)
    monkeypatch.setattr(bot.adapter, 'stop_profile_worker', lambda *_a: pytest.fail('stale stop'))
    bot.process_update(callback(200, 'nav:main'))
    command = button_data(bot, ':stop')
    worker.started_at = 2
    bot.process_update(callback(200, command))
    assert 'устарела' in bot.api.messages[-1][1]
    monkeypatch.setattr(bot.adapter, 'get_worker_status', lambda: WorkerStatus(running=False, pid=None))
    bot.process_update(callback(200, command))
    assert 'устарела' in bot.api.messages[-1][1]


@pytest.mark.parametrize('operation', ['restart', 'stop'])
def test_admin_only_current_button_can_stop_running_worker(bot, monkeypatch, operation):
    key = add_recipient(bot, 200, 'recipient')
    bot.adapter.set_active_profile_key(key)
    calls = []
    monkeypatch.setattr(bot.adapter, 'get_worker_status', lambda: WorkerStatus(running=True, pid=456, started_at=2))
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
    monkeypatch.setattr(adapter, 'get_worker_status', lambda: worker)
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
