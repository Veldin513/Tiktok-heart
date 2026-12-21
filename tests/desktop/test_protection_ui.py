from __future__ import annotations

import http.client
import json
import os
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from app_shell.server import AppShellHandler
from tests import BROWSERS
from tests.support.legacy_profiles import legacy_installation
from yara_app.project_adapter import ProjectAdapter, WorkerStatus


@pytest.fixture
def protection_server(tmp_path, monkeypatch):
    monkeypatch.setenv('HEART_KEYS_DIR', str(tmp_path / 'private_keys'))
    monkeypatch.setattr(Path, 'home', lambda: tmp_path / 'home')
    adapter = ProjectAdapter(tmp_path / 'app')
    adapter.ensure_runtime_files()
    monkeypatch.setattr(adapter, 'get_worker_status', lambda: WorkerStatus(False, None))
    monkeypatch.setattr(adapter, 'get_telegram_bot_status', lambda: WorkerStatus(False, None))
    monkeypatch.setattr(AppShellHandler, 'adapter', adapter)
    AppShellHandler._clear_diagnostics_cache()
    server = ThreadingHTTPServer(('127.0.0.1', 0), AppShellHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server.server_port, adapter
    server.shutdown()
    server.server_close()
    thread.join(3)
    AppShellHandler._clear_diagnostics_cache()


def request(port, path, payload=None, origin=None):
    client = http.client.HTTPConnection('127.0.0.1', port)
    headers = {'Content-Type': 'application/json'}
    if origin:
        headers['Origin'] = origin
    client.request('GET' if payload is None else 'POST', path, None if payload is None else json.dumps(payload), headers)
    response = client.getresponse()
    status, text, cache = response.status, response.read().decode(), response.getheader('Cache-Control')
    client.close()
    return status, text, cache


@pytest.mark.skipif(os.name != 'nt', reason='Windows DPAPI')
def test_recovery_phrase_requires_explicit_local_post_and_is_never_in_status(protection_server):
    port, adapter = protection_server
    legacy_installation(adapter)
    status, text, cache = request(port, '/api/protection/recovery', {})
    assert status == 200 and cache == 'no-store'
    phrase = json.loads(text)['data']['phrase']
    assert len(''.join(phrase.split())) == 48
    assert request(port, '/api/protection/recovery')[0] != 200
    assert request(port, '/api/protection/recovery', {}, 'https://foreign.example')[0] == 403
    for route in ['/api/protection', '/api/live', '/api/diagnostics']:
        status, text, _cache = request(port, route)
        assert status == 200 and phrase not in text
        assert '"phrase"' not in text


def test_new_installation_does_not_offer_or_enable_old_encryption(protection_server):
    port, adapter = protection_server
    for action in ('enable', 'restore', 'recovery'):
        assert request(port, '/api/protection/' + action, {})[0] == 404
    assert not (adapter.control_dir / 'profile_protection.json').exists()


@pytest.fixture
def mock_protection(monkeypatch):
    from tests.support.desktop import desktop_page

    browsers = BROWSERS
    if not browsers.exists():
        pytest.skip('local Chromium not installed')
    monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(browsers))
    with desktop_page() as (page, calls, _):
        page.set_default_timeout(4000)
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        status = {'enabled': False, 'key_available': False}
        page.route('**/api/protection?*', lambda r: r.fulfill(json={'ok': True, 'data': status}))
        yield page, calls, status


@pytest.mark.parametrize("automatic", [False, True])
def test_new_session_has_no_separate_protection_screen(mock_protection, automatic):
    page, _, status = mock_protection
    status.update(enabled=automatic, automatic=automatic, key_available=automatic)
    assert not page.locator('[data-view="protection"], #protection-enable').count()
    with page.expect_response('**/api/protection?*'):
        page.click('[data-view="browser"]')
    page.keyboard.press('Control+5')
    assert page.evaluate('state.activeView') == 'browser'
    assert page.is_hidden('#legacy-recovery')


def test_legacy_phrase_does_not_persist_when_leaving_browser(mock_protection):
    page, _, status = mock_protection
    status.update(enabled=True, key_available=True, key_id='first')
    page.route('**/api/protection/recovery', lambda r: r.fulfill(
        json={'ok': True, 'data': {'key_id': 'first', 'path': 'demo', 'phrase': 'example only'}}))
    page.click('[data-view="browser"]')
    page.click('#protection-recovery')
    page.locator('#protection-recovery-result').wait_for()
    assert page.input_value('#protection-phrase') == 'example only'
    assert 'example only' not in page.evaluate('JSON.stringify(localStorage) + JSON.stringify(sessionStorage)')
    page.click('[data-view="profiles"]')
    assert page.input_value('#protection-phrase') == ''


def test_mock_old_recovery_hidden_when_key_changes(mock_protection):
    page, _, status = mock_protection
    status.update(enabled=True, key_available=True, key_id='first')
    page.route('**/api/protection/recovery', lambda r: r.fulfill(
        json={'ok': True, 'data': {'key_id': 'first', 'path': 'demo', 'phrase': 'example only'}}))
    page.click('[data-view="browser"]')
    page.click('#protection-recovery')
    page.locator('#protection-recovery-result').wait_for()
    status.update(key_id='second')
    page.click('#refresh-button')
    page.locator('#protection-recovery-result').wait_for(state='hidden')
    assert page.is_hidden('#protection-recovery-result')
    assert page.input_value('#protection-phrase') == ''
