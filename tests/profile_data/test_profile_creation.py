import json
from unittest.mock import patch

import pytest

from app_shell.server import AppShellHandler
from tests.support.project import write_json, write_text
from yara_app.native_login import LOGIN_PENDING
from yara_app.project_adapter import ProjectAdapter, WorkerBusyError, WorkerStatus
from yara_app.ttbot import models


def make_adapter(tmp_path, monkeypatch):
    adapter = ProjectAdapter(tmp_path)
    adapter.ensure_runtime_files()
    monkeypatch.setattr(adapter, 'get_worker_status', lambda: WorkerStatus(False, None))
    return adapter


@pytest.mark.parametrize('address', ['@Example', 'https://tiktok.com/@Example/', 'https://www.tiktok.com/@EXAMPLE'])
def test_recipient_identity_is_shared_by_add_and_replace(tmp_path, monkeypatch, address):
    adapter = make_adapter(tmp_path, monkeypatch)
    original = {'name': 'Friend', 'url': address}
    other = {'name': 'Other', 'url': '@other'}
    adapter.profiles_path.write_text(json.dumps({'one': [original, other]}))
    before = adapter.profiles_path.read_bytes()
    with pytest.raises(ValueError, match='уже'):
        adapter.add_target('one', 'Different name', '@example')
    with pytest.raises(ValueError, match='уже'):
        adapter.update_target_recipient('one', 1, '@example', expected_name='Other', expected_url='@other')
    assert adapter.update_target_recipient('one', 0, '@example', expected_name='Friend', expected_url=address) == original
    assert adapter.profiles_path.read_bytes() == before


def test_equivalent_display_names_cannot_share_send_state(tmp_path, monkeypatch):
    adapter = make_adapter(tmp_path, monkeypatch)
    adapter.create_profile('one')
    adapter.add_target('one', 'Demo Friend', '@first')
    with pytest.raises(ValueError, match='уже'):
        adapter.add_target('one', 'Demo  Fri\u200bend', '@second')


def test_legacy_profile_list_matches_worker_messages_and_targets(tmp_path, monkeypatch):
    adapter = make_adapter(tmp_path, monkeypatch)
    adapter.profiles_path.write_text(json.dumps([
        {'id': 'first', 'name': 'A', 'enabled': False, 'targets': [{'name': 'off'}]},
        {'key': 'second', 'name': 'B', 'targets': [], 'message_settings': {'source': 'personal', 'messages': ['Hi']}},
        {'name': 'third', 'targets': [{'name': 'third'}]},
    ]))
    monkeypatch.setattr(models, 'PROFILES_FILE', adapter.profiles_path)
    monkeypatch.setattr(models, 'MESSAGE_POOL_FILE', adapter.message_pool_path)
    worker = object.__new__(models.ControlStore)
    assert worker.load_profiles() == {'first': [], 'second': [], 'third': [{'name': 'third'}]}
    saved = adapter.add_target('second', 'Demo', '@demo')
    adapter.update_target_recipient('second', 0, '@other', expected_name='Demo', expected_url=saved['url'])
    profiles = adapter.get_profiles()
    assert [profile.key for profile in profiles] == list(worker.load_profiles())
    assert profiles[1].raw['targets'] == worker.load_profiles()['second'] == [
        {'name': 'other', 'url': 'https://www.tiktok.com/@other'}]
    assert worker.load_messages('second') == [adapter.get_profile_messages('second')['text']] == ['Hi']
    assert isinstance(json.loads(adapter.profiles_path.read_text()), list)


def test_ambiguous_legacy_profile_key_cannot_select_another_account(tmp_path, monkeypatch):
    adapter = make_adapter(tmp_path, monkeypatch)
    adapter.profiles_path.write_text(json.dumps([{'key': 'one'}, {'id': 'ONE'}]))
    monkeypatch.setattr(models, 'PROFILES_FILE', adapter.profiles_path)
    with pytest.raises(ValueError):
        adapter.get_profiles()
    with pytest.raises(ValueError):
        object.__new__(models.ControlStore).load_profiles()


def test_missing_profile_cannot_inherit_another_queue(tmp_path, monkeypatch):
    adapter = make_adapter(tmp_path, monkeypatch)
    adapter.profiles_path.write_text(json.dumps({'one': [{'name': 'demo'}]}))
    adapter.set_active_profile_key('one')
    assert adapter.queue_snapshot()['ready_count'] == 1
    missing = adapter.queue_snapshot('deleted')
    assert missing['profile_key'] == 'deleted'
    assert missing['target_count'] == missing['ready_count'] == missing['unconfirmed_count'] == 0
    adapter.update_control_state({'active_profile': 'deleted'})
    assert adapter.queue_snapshot() == missing


def test_diagnostics_share_one_read_per_target_and_worker(tmp_path, monkeypatch):
    adapter = make_adapter(tmp_path, monkeypatch)
    monkeypatch.setattr(adapter, 'get_worker_schedule_status_cached', lambda **_kwargs: {})
    monkeypatch.setattr(adapter, 'list_google_chrome_profiles', lambda: [])
    adapter.profiles_path.write_text(json.dumps({'one': [{'name': 'demo'}], 'two': [{'name': 'demo'}]}))
    adapter.set_active_profile_key('one')
    reads, workers, versions = [], [], []
    original_version = adapter._message_pool_version

    def pool_version():
        versions.append(True)
        return original_version()

    monkeypatch.setattr(adapter, '_message_pool_version', pool_version)

    def recipient(name, profile, *, cooldown_hours=None):
        reads.append((profile, name))
        return {'ready': len(reads) == 1}

    def worker():
        workers.append(True)
        return WorkerStatus(False, None)

    monkeypatch.setattr(adapter, 'get_target_state', recipient)
    monkeypatch.setattr(adapter, 'get_worker_status', worker)
    full = adapter.diagnostics()
    assert reads == [('one', 'demo'), ('two', 'demo')]
    assert len(workers) == len(versions) == 1
    assert full['queue']['ready_count'] == 1
    assert [item['targets'][0]['state']['ready'] for item in full['profiles']['items']] == [True, False]
    live = adapter.live_status()
    assert reads[-1] == ('one', 'demo') and len(reads) == 3
    assert len(workers) == len(versions) == 2 and live['queue']['ready_count'] == 0


def test_live_revision_matches_diagnostics_and_detects_replacement(tmp_path, monkeypatch):
    adapter = make_adapter(tmp_path, monkeypatch)
    monkeypatch.setattr(adapter, 'get_worker_schedule_status_cached', lambda **_kwargs: {})
    monkeypatch.setattr(adapter, 'list_google_chrome_profiles', lambda: [])
    adapter.profiles_path.write_text(json.dumps({'one': [{'name': 'demo'}]}))
    adapter.set_active_profile_key('one')
    full = adapter.diagnostics()['profiles']
    first = adapter.live_status()['profiles']
    assert first['revision'] == full['revision']
    assert 'items' not in first
    target = full['items'][0]['targets'][0]
    assert target['url'] is None
    adapter.remove_target('one', 0, expected_name=target['name'], expected_url=target['url'])
    adapter.add_target('one', 'other', '@other')
    second = adapter.live_status()['profiles']
    assert first['total'] == second['total']
    assert first['revision'] != second['revision']
    assert adapter.diagnostics()['profiles']['revision'] == second['revision']
    adapter.set_dry_run(True)
    assert adapter.live_status()['profiles']['revision'] != second['revision']


def test_saved_duplicate_blocks_only_that_profile_until_corrected(tmp_path, monkeypatch):
    adapter = make_adapter(tmp_path, monkeypatch)
    entries = [{'name': 'first', 'url': '@friend'}, {'name': 'second', 'url': 'https://tiktok.com/@FRIEND'}]
    adapter.profiles_path.write_text(json.dumps({'one': entries, 'two': [entries[0]]}))
    monkeypatch.setattr(models, 'PROFILES_FILE', adapter.profiles_path)
    monkeypatch.setattr(adapter, '_start_worker_profile', lambda *_a, **_kw: pytest.fail('unexpected launch'))
    worker = object.__new__(models.ControlStore)
    worker.ensure_profile('two')
    with pytest.raises(ValueError, match='повтор'):
        worker.ensure_profile('one')
    with pytest.raises(ValueError, match='повтор'):
        adapter.start_profile_worker('one')
    overview = adapter.get_profile_overview('one', compact=True)
    assert overview['queue']['ready_count'] == 0
    assert 'повтор' in overview['readiness']['label']
    adapter.remove_target('one', 1, expected_name='second', expected_url=entries[1]['url'])
    worker.ensure_profile('one')
    assert adapter.queue_snapshot('one')['ready_count'] == 1


def local_commands(adapter):
    handler = object.__new__(AppShellHandler)
    handler.adapter = adapter
    results = []
    handler._send_json = results.append
    return handler._dispatch_command, results


def test_profile_and_target_api_save_only_selected_profile(tmp_path, monkeypatch):
    adapter = make_adapter(tmp_path, monkeypatch)
    before = json.loads(adapter.profiles_path.read_text())
    dispatch, results = local_commands(adapter)
    dispatch("/api/profile-action", {'action': 'create', 'profile_key': 'second'})
    dispatch("/api/target-action", {
        'action': 'add', 'profile_key': 'second', 'target_name': 'Friend', 'profile_url': '@example_test',
    })
    saved = json.loads(adapter.profiles_path.read_text())
    assert all(saved[key] == value for key, value in before.items())
    assert saved['second'] == [{'name': 'Friend', 'url': 'https://www.tiktok.com/@example_test'}]
    assert all(result['ok'] for result in results)
    assert adapter.get_control_state()['active_profile'] != 'second'
    with pytest.raises(ValueError, match='уже'):
        adapter.create_profile('SECOND')
    with pytest.raises(ValueError, match='уже'):
        adapter.add_target('second', 'Other name', '@example_test')


@pytest.fixture
def profile_adapter(tmp_path, monkeypatch):
    adapter = make_adapter(tmp_path, monkeypatch)
    monkeypatch.setattr('yara_app.profile_management.chrome_profile_running', lambda path: False)
    write_json(adapter.control_state_path, {'active_profile': 'main'})
    write_json(adapter.profiles_path, {'main': [], 'second': {
        'name': 'Old', 'telegram_owner_id': 31415, 'enabled': True,
        'targets': [{'name': 'Friend', 'url': 'https://www.tiktok.com/@demo'}],
        'message_settings': {'source': 'personal', 'messages': ['Hi']},
    }})
    return adapter


def test_repeated_custom_name_keeps_revision_and_still_rejects_stale_requests(profile_adapter, monkeypatch):
    adapter = profile_adapter
    first = adapter.get_profiles()[1]
    revision = adapter.profile_edit_revision('second', first.raw['source'])
    renamed = adapter.rename_profile('second', 'Work', revision)
    current = adapter.profile_edit_revision('second', renamed.raw['source'])
    monkeypatch.setattr(adapter, '_write_json', lambda *_: pytest.fail('Repeated rename wrote profiles'))
    with pytest.raises(ValueError, match='изменился'):
        adapter.rename_profile('second', 'Work', revision)
    assert adapter.rename_profile('second', ' Work ', current) == renamed


def test_reselecting_active_profile_reads_settings_once(profile_adapter):
    adapter = profile_adapter
    with patch.object(adapter, 'ensure_runtime_files', wraps=adapter.ensure_runtime_files) as reads:
        assert adapter.set_active_profile_key('main').active
    reads.assert_called_once()


def test_profile_rename_archive_restore_api_preserves_data(tmp_path, profile_adapter, monkeypatch):
    adapter = profile_adapter
    monkeypatch.setattr(adapter, 'get_telegram_bot_status', lambda: WorkerStatus(False, None))
    monkeypatch.setattr(adapter, 'list_google_chrome_profiles', list)
    monkeypatch.setattr(adapter, 'browser_profile_summary', lambda key: {})
    monkeypatch.setattr(adapter, 'get_worker_schedule_status_cached', lambda: {'installed': False})
    monkeypatch.setattr(adapter, 'dependency_report', lambda: {'modules': []})
    monkeypatch.setattr(adapter, 'runtime_preflight', lambda deps: {})
    folder = tmp_path / 'profiles/second'
    files = [folder / 'logs/tiktok_bot.log', folder / 'browser/user_data/Default/Preferences']
    for path in files:
        write_text(path, 'original')
    dispatch, results = local_commands(adapter)

    def edit(action, entry, **fields):
        dispatch('/api/profile-action', {
            'action': action, 'profile_key': entry['key'], 'revision': entry['edit_revision'], **fields,
        })

    original_targets = adapter.get_profiles()[1].raw['targets']
    original = adapter.diagnostics()['profiles']['items'][1]
    edit('rename', original, name='Рабочий')
    renamed = adapter.diagnostics()['profiles']['items'][1]
    assert (renamed['key'], renamed['label']) == ('second', 'Рабочий')
    with pytest.raises(ValueError):
        edit('rename', original, name='Устарело')
    with pytest.raises(ValueError):
        edit('archive', original)
    edit('archive', renamed)
    profiles = adapter.diagnostics()['profiles']
    assert profiles['total'] == 1 and [item['key'] for item in profiles['items']] == ['main']
    archived, = adapter.get_archived_profiles()
    assert archived.raw['source']['archived'] is True and not archived.enabled
    assert profiles['archived'] == [{
        'key': 'second', 'label': 'Рабочий',
        'edit_revision': adapter.profile_edit_revision(archived.key, archived.raw['source']),
    }]
    assert all(path.is_file() for path in files)
    with pytest.raises(ValueError):
        adapter.create_profile('SECOND')
    with pytest.raises(ValueError):
        edit('restore', renamed)
    edit('restore', profiles['archived'][0])
    with pytest.raises(ValueError):
        edit('archive', renamed)  # A previous confirmation must expire even when all visible data matches.
    assert results == [{'ok': True, 'data': {'key': 'second', 'label': 'Рабочий'}}] * 3
    profiles = adapter.diagnostics()['profiles']
    assert not profiles['archived'] and profiles['total'] == 2
    assert profiles['items'][1]['edit_revision'] != renamed['edit_revision']
    main, restored = adapter.get_profiles()
    assert main.active and restored.enabled
    assert (restored.key, restored.label) == ('second', 'Рабочий')
    assert restored.raw['source']['telegram_owner_id'] == 31415
    assert restored.raw['targets'] == original_targets
    assert adapter.get_profile_messages('second')['text'] == 'Hi'
    assert all(path.read_text(encoding='utf-8').startswith('original') for path in files)


@pytest.mark.parametrize('reason', ['schedule', 'worker', 'waiting', 'awaiting_login', 'current', 'login'])
def test_archive_refuses_scheduled_or_busy_profile(profile_adapter, monkeypatch, reason):
    adapter = profile_adapter
    main, second = adapter.get_profiles()
    entry = main if reason == 'schedule' else second
    if reason == 'worker':
        monkeypatch.setattr(adapter, 'get_worker_status', lambda: WorkerStatus(True, 123))
        monkeypatch.setattr(adapter, '_running_worker_profile', lambda status: second.key)
    elif reason == 'login':
        write_json(adapter.base_dir / 'profiles/second/browser' / LOGIN_PENDING, {})
    elif reason != 'schedule':
        job = dict(id='test', profile=second.key, fingerprint='', ignore_cooldown=False, boot_force=False, dry_run=True)
        queue = {'waiting': [], 'history': []}
        queue[reason] = job if reason == 'current' else [job]
        write_json(adapter.worker_queue().path, queue)
    before = adapter.profiles_path.read_bytes()
    revision = adapter.profile_edit_revision(entry.key, entry.raw['source'])
    with pytest.raises(ValueError if reason == 'schedule' else WorkerBusyError):
        adapter.archive_profile(entry.key, revision)
    assert adapter.profiles_path.read_bytes() == before


@pytest.mark.parametrize('key', ['../escape', 'CON', 'LPT1', 'bad/name', '', 'a' * 49])
def test_profile_name_cannot_escape_or_break_windows_paths(tmp_path, monkeypatch, key):
    adapter = make_adapter(tmp_path, monkeypatch)
    before = adapter.profiles_path.read_bytes()
    with pytest.raises(ValueError):
        adapter.create_profile(key)
    assert adapter.profiles_path.read_bytes() == before


def test_target_rejects_external_url_and_running_worker(tmp_path, monkeypatch):
    adapter = make_adapter(tmp_path, monkeypatch)
    adapter.create_profile('second')
    with pytest.raises(ValueError):
        adapter.add_target('second', 'Friend', 'https://www.tiktok.com.evil.example/@test')
    monkeypatch.setattr(adapter, 'get_worker_status', lambda: WorkerStatus(True, 123))
    with pytest.raises(RuntimeError):
        adapter.add_target('second', 'Friend', '@example_test')
    assert json.loads(adapter.profiles_path.read_text())['second'] == []


@pytest.mark.parametrize('change', ['address', 'shared', 'personal', 'mode'])
def test_desktop_start_rechecks_profile(tmp_path, monkeypatch, change):
    adapter = make_adapter(tmp_path, monkeypatch)
    adapter.create_profile('second')
    adapter.add_target('second', 'Friend', '@test_friend')
    if change == 'personal':
        adapter.save_profile_messages('second', 'Original')
    preview = adapter.get_profile_overview('second', compact=True)
    if change == 'address':
        adapter.add_target('second', 'Another', '@another')
    elif change == 'mode':
        adapter.set_dry_run(not preview['dry_run'])
    elif change == 'personal':
        adapter.save_profile_messages('second', 'New')
    else:
        adapter.save_message_pool_text_raw('New shared text')
    monkeypatch.setattr(adapter, 'start_profile_worker', lambda key: key)
    with pytest.raises(ValueError, match='изменились'):
        adapter.start_displayed_profile('second', preview['launch_revision'])
    current = adapter.get_profile_overview('second', compact=True)
    with pytest.raises(ValueError, match='Вход не подтверждён'):
        adapter.start_displayed_profile('second', current['launch_revision'])
    monkeypatch.setattr(adapter, 'profile_login_confirmed', lambda key: key == 'second')
    assert adapter.start_displayed_profile('second', current['launch_revision']) == 'second'


def test_cannot_switch_check_to_live_run_in_progress(tmp_path, monkeypatch):
    adapter = make_adapter(tmp_path, monkeypatch)
    adapter.set_dry_run(True)
    monkeypatch.setattr(adapter, 'get_worker_status', lambda: WorkerStatus(True, 12))
    with pytest.raises(WorkerBusyError, match='режима'):
        adapter.set_dry_run(False)
    assert adapter.get_control_state()['dry_run'] is True
