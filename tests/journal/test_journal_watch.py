"""Use only synthetic log files and local socket pairs."""
from __future__ import annotations

import os
import socket
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from types import SimpleNamespace

import pytest

from yara_app import journal_watch as watch

windows = pytest.mark.skipif(os.name != 'nt', reason='Windows change notifications')


@pytest.fixture
def journal(tmp_path, monkeypatch):
    class Adapter:
        def common_log_files(self):
            return {'worker_queue': tmp_path / 'common' / 'queue.log'}

        def log_files(self, key):
            assert key is not None
            if key not in ('alpha', 'beta'):
                raise ValueError('Профиль для просмотра журнала не найден.')
            return {'log': tmp_path / key / 'бот.log'}

    for folder in ('alpha', 'beta', 'common'):
        (tmp_path / folder).mkdir()
    monkeypatch.setattr(watch, '_TIMEOUT_SECONDS', 2)
    return Adapter()


def test_validate_source_and_profile_even_when_watch_is_unavailable(journal):
    with pytest.raises(ValueError, match='источник'):
        watch.wait_for_change(journal, '../log', 'alpha', '', None)
    with pytest.raises(ValueError, match='Профиль'):
        watch.wait_for_change(journal, 'log', '../beta', '', None)
    assert watch.wait_for_change(journal, 'worker_queue', '../beta', '', None) == {
        'supported': False, 'changed': False}


def test_revision_is_bound_to_the_source_without_reading_content(journal, monkeypatch):
    path = journal.log_files('beta')['log']
    missing = watch.revision_for(path)
    assert watch.revision_for(journal.log_files('alpha')['log']) != missing
    path.write_text('private')
    monkeypatch.setattr(type(path), 'open', lambda *_a, **_kw: pytest.fail('must not read any log bytes'))
    first = watch.revision_for(path)
    assert first != missing and 'private' not in first
    assert watch.revision_for(path) == first


@windows
def test_watch_notices_race_before_subscription_and_missing_directory(journal):
    path = journal.log_files('alpha')['log']
    revision = watch.revision_for(path)
    path.write_text('between read and subscribe')
    server, browser = socket.socketpair()
    with server, browser:
        assert watch.wait_for_change(journal, 'log', 'alpha', revision, server) == {
            'supported': True, 'changed': True}
        path.unlink()
        path.parent.rmdir()
        assert watch.wait_for_change(journal, 'log', 'alpha', revision, server) == {
            'supported': False, 'changed': False}


@windows
@pytest.mark.parametrize('operation', ['create', 'append', 'rotate', 'remove', 'disconnect'])
def test_real_windows_notifications_and_browser_cancellation(journal, monkeypatch, operation):
    path = journal.log_files('beta')['log']
    if operation != 'create':
        path.write_text('initial')
    revision = watch.revision_for(path)
    original = watch.revision_for
    ready = Event()

    def snapshot(file):
        token = original(file)
        ready.set()
        return token

    monkeypatch.setattr(watch, 'revision_for', snapshot)
    server, browser = socket.socketpair()
    with server, browser, ThreadPoolExecutor(max_workers=1) as pool:
        server.settimeout(4.5)
        pending = pool.submit(watch.wait_for_change, journal, 'log', 'beta', revision, server)
        assert ready.wait(1)
        journal.log_files('alpha')['log'].write_text('different profile')
        (path.parent / 'other.log').write_text('different source')
        assert not pending.done()
        if operation == 'disconnect':
            browser.close()
        elif operation == 'create':
            path.write_text('created')
        elif operation == 'remove':
            path.unlink()
        elif operation == 'rotate':
            replacement = path.with_suffix('.next')
            replacement.write_text('rotated')
            os.utime(replacement, ns=(path.stat().st_atime_ns, path.stat().st_mtime_ns))
            replacement.replace(path)
        elif operation == 'append':
            # A captured worker keeps its stdout handle open during long runs.
            from yara_app import runtime_paths
            monkeypatch.setenv('YARA_WORKER_CAPTURED', '1')
            with path.open('a', encoding='utf-8') as writer:
                monkeypatch.setattr(runtime_paths, 'sys', SimpleNamespace(stdout=writer))
                runtime_paths.worker_detail_logger(path).info('progress')
                assert pending.result(timeout=1)['changed']
        assert pending.result(timeout=1) == {'supported': True, 'changed': operation != 'disconnect'}
        assert server.gettimeout() == 4.5
        if operation != 'disconnect':
            server.sendall(b'ok')
            assert browser.recv(2) == b'ok'


@windows
def test_idle_wait_does_not_poll_the_file_or_leave_handles(journal, monkeypatch):
    import psutil

    path = journal.common_log_files()['worker_queue']
    revision = watch.revision_for(path)
    snapshots = []
    monkeypatch.setattr(watch, '_TIMEOUT_SECONDS', 0.08)
    monkeypatch.setattr(watch, 'revision_for', lambda file: snapshots.append(file) or revision)
    server, browser = socket.socketpair()
    with server, browser:
        process = psutil.Process()
        count = process.num_handles()
        for _ in range(4):
            assert watch.wait_for_change(journal, 'worker_queue', 'unused', revision, server) == {
                'supported': True, 'changed': False}
        assert len(snapshots) == 4 and all(file == path for file in snapshots)
        assert server.getblocking()
        assert process.num_handles() <= count + 1


@windows
def test_one_live_append_wakes_two_open_views(journal, monkeypatch):
    path = journal.log_files('beta')['log']
    first, second = socket.socketpair(), socket.socketpair()
    original = watch.revision_for
    ready = Barrier(3, timeout=1)
    with path.open('a', encoding='utf-8') as stream:
        revision = original(path)

        def snapshot(file):
            token = original(file)
            if token == revision:
                ready.wait()
            return token

        monkeypatch.setattr(watch, 'revision_for', snapshot)
        with first[0], first[1], second[0], second[1], ThreadPoolExecutor(max_workers=2) as pool:
            requests = [pool.submit(watch.wait_for_change, journal, 'log', 'beta', revision, pair[0])
                        for pair in (first, second)]
            ready.wait()
            stream.write('in progress')
            stream.flush()
            watch.notify_change(path)
            for request in requests:
                assert request.result(timeout=1) == {'supported': True, 'changed': True}
