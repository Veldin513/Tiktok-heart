"""The desktop feed reads only throwaway profiles and generated events."""
from __future__ import annotations

import json
import os
from datetime import datetime

import pytest

from yara_app import journal_feed as feed
from yara_app.project_adapter import ProjectAdapter


@pytest.fixture
def adapter(tmp_path):
    app = ProjectAdapter(tmp_path)
    app.ensure_runtime_files()
    app.profiles_path.write_text('{"alpha":[],"beta":[]}', encoding='utf8')
    return app


def write(path, *lines):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('\n'.join(lines) + '\n', encoding='utf8')
    return path


def history(app, key, *events):
    path = app._bot_profile_root(key) / 'artifacts/run_history.jsonl'
    write(path, *(json.dumps({'profile_name': key, 'run_id': 'same_id', **event}) for event in events))


def test_feed_merges_attempts_and_masked_events_without_mirroring_summary(adapter):
    now = datetime(2026, 12, 12, 12, 30).timestamp()
    for key in ('alpha', 'beta'):
        history(adapter, key,
                {'event': 'run_started', 'timestamp': now - 7},
                {'event': 'phase_timing', 'timestamp': now - 5, 'phase': 'internet_check',
                 'elapsed_ms': 4, 'ok': True, 'error': 'private-trace'},
                {'event': 'target_result', 'target': 'Example', 'timestamp': now - 3,
                 'message': 'private-text', 'confirmation': 'server_ack', 'success': True},
                {'event': 'run_finished', 'timestamp': now, 'success_count': 1, 'confirmed_count': 1},
                {'event': 'notification_result', 'timestamp': now + 5, 'notification': {'sent_count': 1}})
        write(adapter.log_files(key)['log'], '12.12.2026 12:30:01 [INFO] duplicate-summary')
    paths = adapter.log_files('beta')
    write(paths['auth_debug'], '12.12.2026 12:30:02 [WARNING] Вход · sessionid=private-secret')
    write(paths['launcher_log'], '12.12.2026 12:30:00,500 [INFO] Старт')
    write(paths['worker_scheduler'], '2026-12-12 12:29:55 [ERROR] Ярлык')
    write(paths['worker_queue'], '12.12.2026 12:29:34 [WARNING] Очередь')
    write(paths['telegram_log'], '12.12.2026 12:29:23 [INFO] 123456789:abcdefghijklmnopqrstuvwxyz')
    write(paths['installation'], '2026-12-12 12:29:11 [SUCCESS] Установка завершена.')
    result = feed.journal_feed(adapter)
    assert not result['limited'] and not result['unavailable']
    rows = result['entries']
    assert [row['source'] for row in rows] == [
        'auth_debug', 'launcher_log', 'runs', 'runs', 'worker_scheduler', 'worker_queue', 'telegram_log', 'installation']
    assert rows[0]['message'] == 'Вход · sessionid=<redacted>'
    assert rows[1]['at'] == now + 0.5 and rows[1]['message'] == 'Старт'
    assert rows[-1]['kind'] == 'success' and rows[4]['kind'] == 'error'
    assert {row['profile_key'] for row in rows[2:4]} == {'alpha', 'beta'}
    assert all(r['at'] == now and r['run']['steps'][0]['elapsed_ms'] == 4 for r in rows[2:4])
    assert not any(term in str(result) for term in ('private-', 'duplicate-summary', 'abcdefghij'))


def test_selected_profile_never_reads_shared_or_other_profile_files(adapter, monkeypatch):
    paths = adapter.log_files('alpha')
    write(paths['worker_queue'], '12.12.2026 12:30:00 [INFO] beta only')
    write(adapter.log_files('beta')['auth_debug'], '12.12.2026 12:30:00 [INFO] private')
    write(paths['auth_debug'], '12.12.2026 12:30:12 [INFO] Вход')
    write(paths['log'], '12.12.2026 12:30:00 [WARNING] Пропуск')
    read = feed.journal_page
    opened = []

    def record(path, *args):
        opened.append(path)
        return read(path, *args)

    monkeypatch.setattr(feed, 'journal_page', record)
    for invalid in ('unknown', '../alpha', ' alpha ', ' ', None, []):
        with pytest.raises(ValueError):
            feed.journal_feed(adapter, invalid)
    assert not opened
    result = feed.journal_feed(adapter, 'alpha')
    assert set(opened) == {paths['log'], paths['auth_debug']}
    assert [row['message'] for row in result['entries']] == ['Вход', 'Пропуск']
    assert all(row['profile_key'] == 'alpha' for row in result['entries'])


def test_adjacent_repeats_keep_separate_sources_and_attempts(adapter):
    paths = adapter.log_files('alpha')
    write(paths['log'], '2026-12-12 12:00:00 [INFO] Ожидание',
          '12.12.2026 12:02:00 [INFO] Ожидание', '12.12.2026 12:02:10 [INFO] Ожидание',
          '12.12.2026 12:02:20 [INFO] Ожидание', '12.12.2026 12:02:30 [WARNING] Ожидание')
    write(paths['auth_debug'], '12.12.2026 12:02:15 [INFO] Ожидание')
    rows = feed.journal_feed(adapter, 'alpha')['entries']
    assert [row['count'] for row in rows] == [1, 1, 1, 2, 1]
    assert rows[0]['kind'] == 'warning' and rows[2]['source'] == 'auth_debug'
    assert rows[3]['at'] == datetime(2026, 12, 12, 12, 2, 10).timestamp()


def test_broken_sources_do_not_hide_other_events(adapter):
    paths = adapter.log_files('beta')
    paths['log'].mkdir()
    write(adapter._bot_profile_root('beta') / 'artifacts/run_history.jsonl', 'bad-json')
    write(paths['auth_debug'], 'прошлая запись', '31.02.2026 11:30:00 [WARN] дата', '12.12.2026 11:00:00 [INFO] Вход')
    result = feed.journal_feed(adapter, 'beta')
    assert result['unavailable'] == 2
    assert [row['message'] for row in result['entries']] == ['Вход', 'дата', 'прошлая запись']
    assert result['entries'][1]['at'] == 0


def test_feed_limits_profiles_and_entries_but_keeps_explicit_selection(adapter, monkeypatch):
    count = feed._PROFILE_BUDGET + 3
    keys = [f'p{i}' for i in range(count)]
    adapter.profiles_path.write_text(json.dumps(dict.fromkeys(keys, [])))
    for i, key in enumerate(keys):
        path = write(adapter.log_files(key)['log'], f'12.12.2026 12:00:00 [INFO] {key}')
        os.utime(path, (1000 + i, 1000 + i))
    calls = []
    original = feed.profile_activity

    def track(app, key, **kwargs):
        calls.append(key)
        return original(app, key, **kwargs)

    monkeypatch.setattr(feed, 'profile_activity', track)
    result = feed.journal_feed(adapter)
    assert result['limited'] and len(calls) == feed._PROFILE_BUDGET
    assert keys[-1] in calls and keys[0] not in calls
    assert feed.journal_feed(adapter, keys[0])['entries'][0]['message'] == keys[0]
    write(adapter.log_files(keys[0])['log'], *[f'12.12.2026 12:00:00 [INFO] {n}' for n in range(500)])
    result = feed.journal_feed(adapter, keys[0])
    assert len(result['entries']) == 120 and result['limited']
    assert result['entries'][0]['message'] == '499'


def test_feed_refuses_profile_paths_redirected_to_another_user(adapter, monkeypatch):
    other = adapter._bot_profile_root('beta')
    write(adapter.log_files('beta')['auth_debug'], '12.12.2026 10:00:00 [INFO] beta only')
    monkeypatch.setattr(adapter, '_bot_profile_root', lambda _: other)
    assert feed.journal_feed(adapter, 'alpha') == {'entries': [], 'limited': False, 'unavailable': 1}


def test_overview_with_many_profiles_resolves_only_bounded_candidates(adapter, monkeypatch):
    keys = [f'p{i}' for i in range(600)]
    adapter.profiles_path.write_text(json.dumps(dict.fromkeys(keys, [])))
    write(adapter.log_files(keys[-1])['auth_debug'], '12.12.2026 10:00:00 [INFO] recent')
    profile = adapter._bot_profile_root
    reads = []

    def track(key):
        reads.append(key)
        return profile(key)

    monkeypatch.setattr(adapter, '_bot_profile_root', track)
    result = feed.journal_feed(adapter)
    assert result['entries'][0]['profile_key'] == keys[-1]
    assert len(set(reads)) <= feed._PROFILE_BUDGET


def test_feed_reads_queue_once_and_keeps_interrupted_rows_separate(adapter, monkeypatch):
    from yara_app.worker_queue import WorkerQueue

    calls = []

    def queue_data(_queue):
        calls.append(True)
        return {'history': [{'profile': key, 'status': 'interrupted', 'run_id': key[0] * 32,
                             'dry_run': False, 'started_at': 10, 'finished_at': 12, 'requester': 'private'}
                            for key in ('alpha', 'beta', 'other')]}

    monkeypatch.setattr(WorkerQueue, 'read', queue_data)
    entries = feed.journal_feed(adapter)['entries']
    assert len(calls) == 1
    assert {item['profile_key']: item['run']['run_id'] for item in entries} == {'alpha': 'a' * 32, 'beta': 'b' * 32}
    assert 'private' not in str(entries)


@pytest.mark.parametrize('source', ['queue', 'pending'])
def test_recent_recovery_counts_towards_profile_selection(adapter, monkeypatch, source):
    from yara_app.worker_queue import WorkerQueue

    keys = [f'p{i}' for i in range(feed._PROFILE_BUDGET)] + ['recovered']
    adapter.profiles_path.write_text(json.dumps(dict.fromkeys(keys, [])))
    for key in keys[:-1]:
        path = write(adapter.log_files(key)['auth_debug'], 'Старое событие')
        os.utime(path, (1000, 1000))
    run_id = 'e' * 32
    if source == 'queue':
        monkeypatch.setattr(WorkerQueue, 'read', lambda _: {'history': [
            {'profile': 'recovered', 'status': 'interrupted', 'run_id': run_id, 'dry_run': False,
             'started_at': 1900, 'finished_at': 2000}]})
    else:
        pending = adapter._bot_profile_root('recovered') / 'artifacts/run_history.jsonl.pending'
        write(pending, json.dumps({'profile_name': 'recovered', 'run_id': run_id, 'event': 'run_finished',
                                   'status': 'failed', 'timestamp': 2000}))
        os.utime(pending, (2000, 2000))
    result = feed.journal_feed(adapter)
    assert result['limited']
    rows = [entry['run'] for entry in result['entries'] if entry['profile_key'] == 'recovered']
    assert [row['run_id'] for row in rows] == [run_id]
    assert rows == feed.profile_activity(adapter, 'recovered')['runs']


def test_empty_pending_file_does_not_displace_a_newer_profile(adapter):
    root = adapter._bot_profile_root('alpha')
    primary = root / 'artifacts/run_history.jsonl'
    write(primary, '{}')
    os.utime(primary, (1000, 1000))
    pending = primary.with_name(primary.name + '.pending')
    pending.write_bytes(b'')
    os.utime(pending, (2000, 2000))
    assert feed._last_change(root) == primary.stat().st_mtime_ns


def test_same_second_events_do_not_evict_distinct_recovered_runs(adapter, monkeypatch):
    from yara_app.worker_queue import WorkerQueue

    stamp = datetime(2026, 12, 12, 12, 30).timestamp()
    history(adapter, 'alpha',
            {'event': 'run_started', 'timestamp': stamp - 2, 'run_id': 'a' * 32},
            {'event': 'run_failed', 'timestamp': stamp, 'run_id': 'a' * 32, 'reason': 'queue_interrupted'},
            {'event': 'run_finished', 'timestamp': stamp, 'run_id': 'b' * 32, 'status': 'skipped'})
    with (adapter._bot_profile_root('alpha') / 'artifacts/run_history.jsonl').open('a') as stream:
        stream.write('{"event":')
    monkeypatch.setattr(WorkerQueue, 'read', lambda _: {'history': [
        {'profile': 'alpha', 'status': 'interrupted', 'run_id': 'a' * 32, 'dry_run': False,
         'started_at': stamp - 2, 'finished_at': stamp}]})
    write(adapter.log_files('alpha')['auth_debug'],
          *(f'12.12.2026 12:30:00 [INFO] Вход {i}' for i in range(feed._LIMIT)))
    result = feed.journal_feed(adapter, 'alpha')
    assert result['limited'] and result['unavailable']
    rows = [entry['run'] for entry in result['entries'] if entry['source'] == 'runs']
    assert rows == feed.profile_activity(adapter, 'alpha')['runs']
    assert sorted(row['run_id'] for row in rows) == ['a' * 32, 'b' * 32]
