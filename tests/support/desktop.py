"""Local Chromium with a synthetic API and a fresh page for each UI test."""
import json
from contextlib import contextmanager
from urllib.parse import parse_qs, urlparse

import pytest

from tests import BROWSERS, WEB


@contextmanager
def desktop_page():
    from playwright.sync_api import sync_playwright

    calls = []
    errors = []
    profiles = [{'key': key, 'label': key, 'active': key == 'alpha', 'enabled': True,
        'targets': [], 'target_count': 0} for key in ['alpha', 'beta']]
    diag = {'state': {'active_profile': 'alpha'}, 'profiles': {'items': profiles, 'total': 2},
        'worker_queue': {'waiting': [], 'current': None}, 'worker': {}, 'telegram_bot': {},
        'telegram_ready': False, 'browser_profile': {'profile_key': 'alpha'}, 'health': {'score': 100, 'issues': []},
        'worker_schedule': {'installed': True, 'enabled': True, 'at_logon': True, 'every_12_hours': True},
        'message_pool_details': {}, 'run': {}, 'app': {}}

    def route(request):
        parsed = urlparse(request.request.url)
        path = parsed.path
        if path.startswith('/api/'):
            payload = json.loads(request.request.post_data or '{}')
            calls.append((request.request.method, path, payload))
            key = (parse_qs(parsed.query).get('profile_key') or [''])[0]
            if path in {'/api/live', '/api/diagnostics'}:
                data = diag
            elif path == '/api/browser-profile':
                data = {'profile_key': key}
            elif path == '/api/telegram/settings':
                data = {'token_configured': False, 'admin_name': 'Admin', 'admin_chat_ids': [],
                        'allowed_chat_ids': [], 'revision': 'v1'}
            elif path == '/api/action' and payload == {'action': 'stop_all'}:
                actions = [item for item in calls if item[1] == path]
                if len(actions) == 1:
                    request.fulfill(status=500, json={'ok': False, 'error': 'РќРµ СѓРґР°Р»РѕСЃСЊ РѕСЃС‚Р°РЅРѕРІРёС‚СЊ СѓРїСЂР°РІР»РµРЅРёРµ Telegram.'})
                    return
                data = {}
            elif path == '/api/journal-feed':
                data = {'entries': [], 'limited': False, 'unavailable': False}
            elif path == '/api/profile-overview':
                data = {'label': key, 'launch_revision': 'rev-' + key, 'readiness': {'label': 'РњРѕР¶РЅРѕ Р·Р°РїСѓСЃС‚РёС‚СЊ', 'kind': 'ok'}, 'scheduled': key == 'alpha',
                        'queue': {'target_count': 1, 'ready_count': int(key == 'beta'),
                                  'cooldown_count': int(key == 'alpha'), 'next_send_in_s': 7200},
                        'run': {'completed_at': 1793556099, 'reason': 'chat_blocked',
                                'outcome': {'code': 'failed', 'label': f'{key}: РѕС‚РїСЂР°РІРєР° РЅРµ РІС‹РїРѕР»РЅРµРЅР°', 'kind': 'bad'}}}
            elif path == '/api/profile-action' and payload.get('action') == 'start':
                data = {'running': True, 'queued': False, 'pid': 321}
            elif path == '/api/profile-messages':
                key = payload.get('profile_key', key)
                data = {'text': payload.get('text', 'Own text'), 'revision': 'rev-' + key,
                        'source': 'personal', 'profile_key': key}
            elif path == '/api/checks':
                data = {'profile_key': key, 'profiles': profiles,
                        'checks': [{'key': 'text', 'status': 'warning', 'action': 'messages'}]}
            elif path == '/api/checks/history':
                data = []
            elif path == '/api/message-pool':
                data = ({'revision': 'saved'} if payload else
                        {'text': 'Shared text', 'stats': {}, 'revision': 'original'})
            else:
                data = {}
            request.fulfill(json={'ok': True, 'data': data})
            return
        target = WEB / ('index.html' if path == '/' else path.lstrip('/'))
        if target.is_file() and target.resolve().is_relative_to(WEB):
            mime = {'.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.png': 'image/png'}[target.suffix]
            request.fulfill(body=target.read_bytes(), content_type=mime)
        else:
            request.fulfill(status=404)

    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(headless=True)
        page = browser.new_page(viewport={'width': 1280, 'height': 820})
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.route('**/*', route)
        page.goto('http://heart.test/')
        page.locator('#launch-profile option[value="beta"]').wait_for(state='attached')
        try:
            yield page, calls, diag
            assert not errors
        finally:
            browser.close()


@pytest.fixture
def local_browser(monkeypatch):
    if not BROWSERS.exists():
        pytest.skip('local Chromium not installed')
    monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(BROWSERS))


@pytest.fixture
def window(local_browser):
    with desktop_page() as (page, calls, diag):
        page.set_default_timeout(4000)
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        yield page, calls, diag


@pytest.fixture
def desktop(window):
    page, calls, _ = window
    page.emulate_media(reduced_motion='reduce')
    page.evaluate('state.autoRefresh = false')
    yield page
    assert not any(method == 'POST' for method, *_ in calls)
