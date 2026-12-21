from __future__ import annotations

import http.client
import json
import threading
from http.server import ThreadingHTTPServer

import pytest

from app_shell.server import AppShellHandler
from yara_app.project_adapter import ProjectAdapter


@pytest.fixture
def login_server(tmp_path, monkeypatch):
    adapter = ProjectAdapter(tmp_path)
    adapter.create_profile('alpha')
    class Login:
        def __init__(self):
            self.adapter = adapter
            self.values = []
            self.data = {}
        def start(self, profile, method):
            self.data = {'id': 'test-session', 'profile': profile, 'stage': 'identifier',
                         'field': 'identifier', 'message': 'Введите логин или почту TikTok.', 'has_photo': False}
            return self.data
        def status(self, sid):
            if sid != self.data.get('id'):
                raise ValueError('Вход уже закрыт.')
            return self.data
        def submit(self, sid, value):
            self.status(sid)
            self.values.append(value)
            field = ['password', 'code', None][len(self.values) - 1]
            self.data.update(field=field, stage=field or 'done',
                             message={'password': 'Введите пароль.', 'code': 'Введите код подтверждения.', None: 'Вы вошли.'}[field])
            return self.data
        def command(self, sid, action):
            self.status(sid)
            if action == 'request_code':
                self.data.update(field='code', stage='code', message='Введите код подтверждения.')
                return self.data
            self.data.update(field=None, stage='cancelled', message='Вход отменён.')
            return self.data
        def close(self):
            pass
    service = Login()
    monkeypatch.setattr(AppShellHandler, 'adapter', adapter)
    monkeypatch.setattr(AppShellHandler, '_login_service', service)
    AppShellHandler._clear_diagnostics_cache()
    server = ThreadingHTTPServer(('127.0.0.1', 0), AppShellHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server.server_address[1], service
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)
    AppShellHandler._clear_diagnostics_cache()


def test_desktop_login_api_never_echoes_password_or_code_and_rejects_cross_origin(login_server):
    port, service = login_server
    connection = http.client.HTTPConnection('127.0.0.1', port)
    def post(path, payload, origin=None):
        headers = {'Content-Type': 'application/json'}
        if origin:
            headers['Origin'] = origin
        connection.request('POST', path, json.dumps(payload), headers)
        response = connection.getresponse()
        body = response.read().decode()
        return response.status, body
    status, body = post('/api/login/start', {'profile': 'alpha', 'method': 'password'})
    assert status == 200
    for value in ['demo_user', 'PRIVATE_DUMMY_PASSWORD', '123456']:
        if value == '123456':
            status, body = post('/api/login/request_code', {'id': 'test-session'})
            assert status == 200 and json.loads(body)['data']['stage'] == 'code'
        status, body = post('/api/login/input', {'id': 'test-session', 'value': value})
        assert status == 200 and value not in body
    previous = list(service.values)
    status, _body = post('/api/login/input', {'id': 'test-session', 'value': 'BAD'}, 'https://foreign.example')
    assert status == 403 and service.values == previous
    connection.close()


def test_queue_panel_shows_order_and_cancel_does_not_launch_worker(login_server, monkeypatch):
    from playwright.sync_api import sync_playwright

    from yara_app.worker_queue import WorkerQueue
    port, _service = login_server
    adapter = AppShellHandler.adapter
    adapter.create_profile('beta')
    adapter.update_control_state({'paused': True})
    monkeypatch.setattr(WorkerQueue, 'kick', lambda _self: pytest.fail('viewing/cancelling started queue'))
    for key in ['alpha', 'beta']:
        profile = next(p for p in adapter.get_profiles() if p.key == key)
        adapter.worker_queue().enqueue_locked(profile)
    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(channel='chrome', headless=True)
        page = browser.new_page(viewport={'width': 1280, 'height': 1000})
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        try:
            page.goto(f'http://127.0.0.1:{port}/')
            page.locator('[data-view="profiles"]').click()
            box = page.locator('#worker-queue-list')
            box.get_by_text('1. alpha', exact=True).wait_for()
            assert box.get_by_text('2. beta', exact=True).is_visible()
            box.locator('.worker-queue-row').first.get_by_role('button', name='Отменить', exact=True).click()
            box.get_by_text('1. beta', exact=True).wait_for()
            assert [j['profile'] for j in adapter.worker_queue().read()['waiting']] == ['beta']
            page.locator('#worker-queue-clear').click()
            page.locator('#worker-queue-status').get_by_text('Отправка на паузе. Ожидающие профили сохранены.', exact=True).wait_for()
            assert not adapter.worker_queue().read()['waiting']
            assert not errors
        finally:
            browser.close()


def test_profile_buttons_start_and_queue_exact_profiles_in_simple_mode(login_server, monkeypatch):
    from playwright.sync_api import sync_playwright

    from yara_app.project_adapter import WorkerStatus
    from yara_app.worker_queue import WorkerQueue
    port, _service = login_server
    adapter = AppShellHandler.adapter
    adapter.create_profile('beta')
    for key in ['alpha', 'beta']:
        adapter.add_target(key, key + '_friend', '@' + key + '_friend')
    running = {'profile': None, 'starts': []}
    initial_active = adapter.get_control_state()['active_profile']
    monkeypatch.setattr(adapter, 'get_worker_status', lambda: WorkerStatus(bool(running['profile']), 123 if running['profile'] else None))
    monkeypatch.setattr(adapter, '_running_worker_profile', lambda _s: running['profile'])
    monkeypatch.setattr(WorkerQueue, 'kick', lambda _self: True)
    def start(profile, **_options):
        running['profile'] = profile
        running['starts'].append(profile)
        return adapter.get_worker_status()
    monkeypatch.setattr(adapter, '_start_worker_profile', start)
    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(channel='chrome', headless=True)
        page = browser.new_page(viewport={'width': 1280, 'height': 850})
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        try:
            page.goto(f'http://127.0.0.1:{port}/')
            page.locator('[data-view="profiles"]').click()
            alpha = page.locator('.profile-item[data-profile-key="alpha"]')
            beta = page.locator('.profile-item[data-profile-key="beta"]')
            # A newly created profile cannot start until it has a local login.
            from yara_app.auth_flow import record_session_validation

            alpha.locator('.profile-run-status').get_by_text('Нужен вход', exact=True).wait_for(timeout=4000)
            assert not alpha.locator('[data-profile-action="start"]').count()
            assert not running['starts']
            for key in ('alpha', 'beta'):
                root = adapter._bot_profile_root(key)
                marker = root / 'browser/user_data/Default/Network/Cookies'
                marker.parent.mkdir(parents=True, exist_ok=True)
                marker.touch()
                record_session_validation(root / 'state', valid=True, source='test')
            page.evaluate('refresh({full:true, fresh:true})')
            alpha.get_by_role('button', name='Запустить', exact=True).click(timeout=5000)
            alpha.locator('.profile-run-status').get_by_text('Выполняется', exact=True).wait_for()
            beta.get_by_role('button', name='В очередь', exact=True).click()
            beta.locator('.profile-run-status').get_by_text('В очереди · №1', exact=True).wait_for()
            assert 'beta' in page.locator('#worker-queue-list').inner_text()
            assert 'alpha' in page.locator('#worker-queue-status').inner_text()
            assert running['starts'] == ['alpha']
            assert adapter.worker_queue().read()['waiting'][0]['profile'] == 'beta'
            assert adapter.get_control_state()['active_profile'] == initial_active
            assert page.locator('#create-profile-form').is_visible()
            assert page.locator('#add-target-form').is_visible()
            assert page.locator('#worker-queue-status').bounding_box()['y'] < 300
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            beta.get_by_role('button', name='Отменить ожидание', exact=True).click()
            beta.get_by_role('button', name='В очередь', exact=True).wait_for()
            assert not adapter.worker_queue().read()['waiting']
            assert running['profile'] == 'alpha' and not errors
        finally:
            browser.close()


@pytest.mark.parametrize('theme,width', [('light', 980), ('dark', 1280)])
def test_login_wait_is_visible_and_resumes_only_after_click(login_server, monkeypatch, theme, width):
    from playwright.sync_api import sync_playwright

    from yara_app.fileio import atomic_write_text
    from yara_app.project_adapter import WorkerStatus
    from yara_app.worker_queue import WorkerQueue

    port, _service = login_server
    adapter = AppShellHandler.adapter
    adapter.add_target('alpha', 'friend', '@friend')
    payload = adapter._read_json(adapter.profiles_path, {})
    payload['alpha'] = {'name': 'Личный профиль ' + 'ДлинноеИмя' * 12,
                        'targets': payload['alpha'], 'enabled': True}
    atomic_write_text(adapter.profiles_path, json.dumps(payload, ensure_ascii=False))
    adapter.update_control_state({'paused': False, 'stop_requested': False})
    monkeypatch.setattr(adapter, 'get_worker_status', lambda: WorkerStatus(False, None))
    monkeypatch.setattr(WorkerQueue, 'kick', lambda _self: True)
    monkeypatch.setattr(WorkerQueue, '_report_failed', lambda *_args: None)
    confirmed = set()
    monkeypatch.setattr(adapter, 'profile_login_confirmed', lambda key: key in confirmed)
    starts = []
    monkeypatch.setattr(adapter, '_start_worker_profile', lambda *args, **kw: starts.append(args) or WorkerStatus(True, 123))
    profile = next(p for p in adapter.get_profiles() if p.key == 'alpha')
    adapter.worker_queue().enqueue_locked(profile)
    marker = adapter._bot_profile_root('alpha') / 'state' / 'session_import_required.json'
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text('{}')
    WorkerQueue(adapter).run()
    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(channel='chrome', headless=True)
        page = browser.new_page(viewport={'width': width, 'height': 1000})
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        try:
            page.add_init_script(f'localStorage.setItem("tiktok-heart-theme", "{theme}")')
            page.goto(f'http://127.0.0.1:{port}/')
            assert page.locator('html').get_attribute('data-theme') == theme
            page.locator('[data-view="profiles"]').click()
            box = page.locator('#worker-queue-list')
            link = box.locator('[data-queue-profile="alpha"]')
            link.get_by_text('Нужен вход', exact=True).wait_for(timeout=5000)
            assert profile.label in link.inner_text()
            assert page.locator('#worker-queue-clear').is_visible()
            box.get_by_role('button', name='Войти в TikTok', exact=True).click()
            assert page.locator('#bot-profile').input_value() == 'alpha'
            assert page.locator('[data-login-method="qr"]').is_visible()
            assert not starts
            marker.unlink()
            confirmed.add('alpha')
            AppShellHandler._clear_diagnostics_cache()
            page.reload()
            page.locator('[data-view="profiles"]').click()
            link.get_by_text('Можно продолжить', exact=True).wait_for(timeout=5000)
            assert profile.label in link.inner_text()
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            assert not starts  # Rendering or restored login alone cannot send.
            box.get_by_role('button', name='Продолжить', exact=True).click()
            page.locator('.profile-run-status').get_by_text('В очереди · №1', exact=True).wait_for()
            data = WorkerQueue(adapter).read()
            assert not data['awaiting_login'] and len(data['waiting']) == 1
            assert not starts and not errors
        finally:
            browser.close()


def test_desktop_login_form_walks_username_password_code_and_clears_input(login_server):
    from playwright.sync_api import sync_playwright
    port, service = login_server
    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(channel='chrome', headless=True)
        page = browser.new_page(viewport={'width': 1280, 'height': 1000})
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        try:
            page.goto(f'http://127.0.0.1:{port}/')
            page.locator('[data-view="browser"]').click()
            page.locator('#bot-profile').select_option('alpha')
            page.locator('[data-login-method="password"]').click()
            page.locator('#simple-login-form:not([hidden])').wait_for()
            assert page.locator('#simple-login-label').inner_text() == 'Логин или почта'
            page.locator('#simple-login-value').fill('demo_user')
            page.locator('#simple-login-form button').click()
            page.wait_for_function('() => document.querySelector("#simple-login-value").type === "password"')
            assert page.locator('#simple-login-value').input_value() == ''
            assert page.locator('#bot-profile').is_disabled()
            page.locator('#simple-login-value').fill('PRIVATE_DUMMY_PASSWORD')
            page.locator('#simple-login-form button').click()
            page.wait_for_function('() => document.querySelector("#simple-login-label").textContent === "Код подтверждения"')
            assert page.locator('#simple-login-value').input_value() == ''
            assert 'PRIVATE_DUMMY_PASSWORD' not in page.content()
            page.locator('#simple-login-value').fill('123456')
            page.locator('#simple-login-form button').click()
            page.locator('#simple-login-status').get_by_text('Вы вошли.', exact=True).wait_for()
            assert page.locator('#simple-login-form').is_hidden()
            assert page.locator('#bot-profile').is_enabled()
            assert service.values == ['demo_user', 'PRIVATE_DUMMY_PASSWORD', '123456']
            assert not errors
        finally:
            browser.close()
