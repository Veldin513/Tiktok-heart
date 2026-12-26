"""Verify the launch preview using temporary profiles and no worker process."""
import json
from unittest.mock import Mock

import pytest

from yara_app.project_adapter import ProjectAdapter


@pytest.fixture
def ready(tmp_path, monkeypatch):
    adapter = ProjectAdapter(tmp_path)
    adapter.ensure_runtime_files()
    adapter.profiles_path.write_text(json.dumps({
        'alpha': [{'name': 'Alice'}],
        'beta': {'targets': [{'name': 'Bob'}], 'message_settings': {
            'source': 'personal', 'messages': ['Private sample', 'Private sample', '# comment']}},
    }), encoding='utf-8')
    adapter.update_control_state({'active_profile': 'alpha'})
    adapter.message_pool_path.write_text('# Note\n Shared A\nShared A\n Shared B\n', encoding='utf-8-sig')
    monkeypatch.setattr(adapter, 'profile_login_confirmed', lambda key: True)
    return adapter


def test_full_overview_reads_profile_messages_from_the_same_snapshot(ready, monkeypatch):
    reads = Mock(wraps=ready._read_json)
    monkeypatch.setattr(ready, '_read_json', reads)
    assert ready.get_profile_overview('beta')['messages']['text'] == 'Private sample'
    assert sum(c.args[0] == ready.profiles_path for c in reads.call_args_list) == 1


def test_compact_home_shows_effective_counts_without_the_text(ready, monkeypatch):
    expected = {'alpha': {'source': 'shared', 'count': 2}, 'beta': {'source': 'personal', 'count': 1}}
    for key, summary in expected.items():
        full = ready.get_profile_overview(key)
        assert full['message_summary'] == summary
        assert full['messages']['count'] == summary['count']
    ready.get_message_pool_stats()
    monkeypatch.setattr(ready, 'get_message_pool_text', lambda: pytest.fail('Reread unchanged shared pool'))
    for key, summary in expected.items():
        preview = ready.get_profile_overview(key, compact=True)
        assert preview['messages'] == {}
        assert preview['message_summary'] == summary
        assert preview['readiness']['kind'] == 'ok'
        assert preview['scheduled'] == (key == 'alpha')
        assert 'Private sample' not in json.dumps(preview)
        assert 'Shared A' not in json.dumps(preview)


def test_recipient_card_uses_existing_streak_and_pause_snapshot(ready, monkeypatch):
    snapshot = {'streak_count': 123, 'cooldown_progress_percent': 67.5,
                'next_send_at': 2000000000, 'ready': False}
    monkeypatch.setattr(ready, 'get_target_state', lambda *_args, **_kwargs: snapshot)
    recipient, = ready.queue_snapshot('alpha', include_recipients=True)['recipients']
    assert recipient['streak'] == 123 and recipient['cooldown_progress_percent'] == 67.5
    assert 'recipients' not in ready.queue_snapshot('alpha')


def test_empty_shared_pool_blocks_only_profiles_that_depend_on_it(ready, monkeypatch):
    old = ready.get_profile_overview('alpha', compact=True)
    ready.message_pool_path.write_text('   # no messages\n\n', encoding='utf-8-sig')
    preview = ready.get_profile_overview('alpha', compact=True)
    assert preview['launch_revision'] != old['launch_revision']
    assert preview['message_summary'] == {'source': 'shared', 'count': 0}
    assert preview['readiness']['kind'] == 'warn'
    assert preview['readiness']['action'] == 'messages'
    assert ready.get_profile_overview('beta', compact=True)['readiness']['kind'] == 'ok'
    monkeypatch.setattr(ready, 'start_profile_worker', lambda *args: pytest.fail('Unexpected launch'))
    with pytest.raises(ValueError):
        ready.start_displayed_profile('alpha', preview['launch_revision'])
    ready.save_message_pool_text_raw('Text restored')
    updated = ready.get_profile_overview('alpha', compact=True)
    assert updated['message_summary'] == {'source': 'shared', 'count': 1}
    assert updated['readiness']['kind'] == 'ok'


def test_corrupt_personal_messages_do_not_fall_back_to_shared_pool(ready):
    profiles = json.loads(ready.profiles_path.read_text(encoding='utf-8'))
    profiles['beta']['message_settings']['messages'] = [False]
    ready.profiles_path.write_text(json.dumps(profiles), encoding='utf-8')
    preview = ready.get_profile_overview('beta', compact=True)
    assert preview['message_summary'] == {'source': 'personal', 'count': 0, 'error': True}
    assert preview['readiness']['kind'] == 'warn'
    assert preview['readiness']['action'] == 'messages'
    assert ready.get_control_state()['active_profile'] == 'alpha'


@pytest.mark.parametrize(('profile', 'shared', 'expected'), [
    ('alpha', 'One', 'ok'), ('beta', '', 'ok'), ('alpha', '', 'critical'),
    ('alpha', None, 'critical'), ('beta', None, 'ok'),
])
def test_live_and_full_diagnostics_use_the_active_profiles_messages(ready, monkeypatch, profile, shared, expected):
    ready.update_control_state({'active_profile': profile})
    monkeypatch.setattr(ready, 'get_worker_schedule_status_cached', lambda **kw: {'enabled': False})
    monkeypatch.setattr(ready, 'list_google_chrome_profiles', lambda: [])
    if shared is None:
        def unreadable():
            raise PermissionError('private reason')
        monkeypatch.setattr(ready, 'get_message_pool_text', unreadable)
    else:
        ready.message_pool_path.write_text(shared, encoding='utf8')
    full = ready.diagnostics()
    live = ready.live_status(defer_schedule=True)
    signal = next(item for item in full['health']['signals'] if item['key'] == 'messages')
    assert signal['severity'] == expected
    assert full['message_pool_details'] == live['message_pool_details']
    stats = full['message_pool_details']
    assert stats['count'] == int(expected == 'ok')
    assert stats['source'] == ('personal' if profile == 'beta' else 'shared')
    cards = {card['key']: card for card in full['profiles']['items']}
    assert cards['alpha']['messages_ready'] == bool(shared)
    assert cards['beta']['messages_ready']
    assert 'Private sample' not in str(stats) and 'Private sample' not in str(cards)
    if shared is None and profile == 'alpha':
        assert stats['error'] and 'не удалось' in signal['details'].lower()
        assert 'private reason' not in str(signal)
