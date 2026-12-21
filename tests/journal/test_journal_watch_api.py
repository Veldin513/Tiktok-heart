"""Loopback HTTP only. Synthetic logs, no accounts or scheduled tasks."""
from __future__ import annotations

import json
import os
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from threading import Event, Thread

import pytest

from app_shell import server
from tests.support.project import setup_project, write_json
from yara_app import journal_reader, journal_watch


@pytest.fixture
def api(tmp_path, monkeypatch):
    adapter = setup_project(tmp_path, 'alpha')
    write_json(adapter.profiles_path, {'alpha': [], 'beta': []})
    monkeypatch.setattr(server.AppShellHandler, 'adapter', adapter)
    monkeypatch.setattr(journal_watch, '_TIMEOUT_SECONDS', 3)
    monkeypatch.setenv('APP_SHELL_HTTP_LOG', '1')
    perf = []
    errors = []
    monkeypatch.setattr(server, 'append_perf_log', lambda *args: perf.append(args))
    with ThreadingHTTPServer(('127.0.0.1', 0), server.AppShellHandler) as host:
        host.handle_error = lambda *args: errors.append(args)
        address = host.server_address
        worker = Thread(target=host.serve_forever, kwargs={'poll_interval': 0.02})
        worker.start()

        def get(path, status=200):
            connection = HTTPConnection(*address, timeout=5)
            try:
                connection.request('GET', path)
                response = connection.getresponse()
                assert response.status == status
                assert response.getheader('Cache-Control') == 'no-store'
                payload = json.loads(response.read())
                assert payload['ok'] is (status == 200)
                return payload['data'] if status == 200 else payload['error']
            finally:
                connection.close()

        try:
            yield adapter, address, get
        finally:
            host.shutdown()
            worker.join(timeout=2)
    assert not errors and not perf


def test_subscription_detects_append_during_the_first_http_response(api, monkeypatch, capsys):
    adapter, _, get = api
    log = adapter.log_files('beta')['log']
    log.write_text('before\n')
    revision = journal_watch.revision_for(log)
    original = journal_reader.journal_page

    def append_after_read(path, *args):
        page = original(path, *args)
        if path == log:
            with log.open('a') as stream:
                stream.write('new entry\n')
        return page

    monkeypatch.setattr(journal_reader, 'journal_page', append_after_read)
    data = get('/api/logs?name=log&profile_key=beta')
    assert [row['text'] for row in data['lines']] == ['before']
    assert data['revision'] == revision
    result = get('/api/log-watch?name=log&profile_key=beta&revision=' + revision)
    assert result == {'supported': os.name == 'nt', 'changed': os.name == 'nt'}
    output = capsys.readouterr().out
    assert '/api/log-watch' in output and 'beta' not in output and revision not in output


def test_selected_source_owns_revision_even_on_legacy_redirects(api):
    adapter, _, get = api
    files = adapter.log_files('beta')
    summary, trace = files['log'], files['worker_stdout']
    line = '01.02.2026 10:10:01 [INFO] mirrored'
    summary.write_text(line)
    os.utime(summary, (1000, 1000))
    trace.write_text('progress')
    data = get('/api/logs?name=log&profile_key=beta&newest=1')
    assert data['name'] == 'worker_stdout' and data['revision'] == journal_watch.revision_for(trace)
    trace.write_text(line)
    data = get('/api/logs?name=worker_stdout&profile_key=beta&newest=1')
    assert data['name'] == 'log' and data['revision'] == journal_watch.revision_for(summary)


def test_rejects_bad_subscriptions_without_echoing_private_parameters(api, capsys):
    _, _, get = api
    for query in ('name=private-log&revision=abc', 'name=log&profile_key=private-profile&revision=abc',
                  'name=log&profile_key=private-profile'):
        assert 'private' not in get('/api/log-watch?' + query, 400)
    assert 'private' not in capsys.readouterr().out


def test_feed_uses_selected_profile_and_accepts_empty_filter(api, capsys):
    adapter, _, get = api
    adapter.log_files('alpha')['log'].write_text('20.12.2026 10:10:01 [INFO] first-profile\n')
    adapter.log_files('beta')['log'].write_text('20.12.2026 10:10:02 [INFO] second-profile\n')
    result = get('/api/journal-feed?profile_key=beta')
    assert 'second-profile' in str(result['entries']) and 'first-profile' not in str(result['entries'])
    combined = get('/api/journal-feed?profile_key=')
    assert 'first-profile' in str(combined['entries']) and 'second-profile' in str(combined['entries'])
    assert 'private' not in get('/api/journal-feed?profile_key=private-profile', 400)
    output = capsys.readouterr().out
    assert '/api/journal-feed' in output and 'private' not in output and 'beta' not in output


@pytest.mark.skipif(os.name != 'nt', reason='Windows notification handles')
def test_closed_http_tab_releases_watch_without_waiting_for_timeout(api, monkeypatch):
    _, address, get = api
    ready, complete = Event(), Event()
    revision = get('/api/logs?name=log&profile_key=beta')['revision']
    original = journal_watch.revision_for

    def subscribed(path):
        token = original(path)
        ready.set()
        return token

    monkeypatch.setattr(journal_watch, 'revision_for', subscribed)
    wait = server.wait_for_change

    def observe(*args):
        result = wait(*args)
        complete.set()
        return result

    monkeypatch.setattr(server, 'wait_for_change', observe)
    connection = HTTPConnection(*address, timeout=5)
    try:
        connection.request('GET', '/api/log-watch?name=log&profile_key=beta&revision=' + revision)
        assert ready.wait(1)
        assert get('/api/logs?name=log&profile_key=alpha')['profile_key'] == 'alpha'
        assert not complete.is_set()
    finally:
        connection.close()
    assert complete.wait(1)
