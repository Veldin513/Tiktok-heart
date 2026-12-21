"""First-run journey using the local HTTP handler with a disposable project."""
from __future__ import annotations

import re
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import pytest
from playwright.sync_api import expect, sync_playwright

from app_shell.server import AppShellHandler
from yara_app.auth_flow import record_session_validation
from yara_app.native_login import LOGIN_PENDING, read_login_attempt
from yara_app.project_adapter import ProjectAdapter

BROWSERS = Path(__file__).resolve().parents[1] / '.playwright-browsers'


@pytest.fixture
def first_run_server(tmp_path, monkeypatch):
    monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(BROWSERS))
    adapter = ProjectAdapter(tmp_path)
    adapter.ensure_runtime_files()
    launches = []
    opened = []

    def simulate_open(key):
        opened.append(key)
        folder = adapter._bot_profile_root(key) / 'browser'
        folder.mkdir(parents=True, exist_ok=True)
        (folder / LOGIN_PENDING).write_text('{"mode":"active"}')
        return {}

    def simulate_verify(key, *, expected_revision):
        root = adapter._bot_profile_root(key)
        assert expected_revision and expected_revision == read_login_attempt(root / "browser" / LOGIN_PENDING)[1]
        (root / 'browser' / LOGIN_PENDING).unlink()
        cookie = root / 'browser/user_data/Default/Network/Cookies'
        cookie.parent.mkdir(parents=True, exist_ok=True)
        cookie.touch()
        record_session_validation(root / 'state', valid=True, source='test')
        return {}

    def simulate_launch(key):
        launches.append((key, adapter.get_control_state()['dry_run']))
        return {'running': True, 'queued': False}

    monkeypatch.setattr(adapter, 'begin_dedicated_login', simulate_open)
    monkeypatch.setattr(adapter, 'finish_dedicated_login', simulate_verify)
    monkeypatch.setattr(adapter, 'start_profile_worker', simulate_launch)
    monkeypatch.setattr(adapter, 'get_worker_schedule_status_cached', lambda **_kw: {'enabled': False})
    monkeypatch.setattr(adapter, 'get_worker_schedule_status', lambda: {'enabled': False})
    monkeypatch.setattr(AppShellHandler, 'adapter', adapter)
    AppShellHandler._clear_diagnostics_cache()
    server = ThreadingHTTPServer(('127.0.0.1', 0), AppShellHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f'http://127.0.0.1:{server.server_port}'
    try:
        yield adapter, base, opened, launches
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        AppShellHandler._clear_diagnostics_cache()


@pytest.mark.skipif(not BROWSERS.exists(), reason='local Chromium not installed')
@pytest.mark.parametrize(('theme', 'width', 'failure'), [
    ('light', 940, None), ('dark', 1280, None), ('light', 420, 'refresh'), ('dark', 820, 'response'),
    ('light', 420, 'mode'), ('dark', 1050, 'mode-response'),
    ('light', 820, 'launch-response'), ('dark', 420, 'launch-offline'),
    ('dark', 420, 'shortcut'), ('light', 1200, 'shortcut'),
])
def test_first_run_to_dry_run(first_run_server, theme, width, failure):
    adapter, base, opened, launches = first_run_server
    errors = []
    posts = []
    disconnected = False

    def route(request):
        nonlocal disconnected
        url = request.request.url
        if not url.startswith(base + '/'):
            errors.append('Unexpected external request')
            return request.abort()
        if request.request.method == 'POST':
            path = urlparse(url).path
            posts.append(path)
            if path == '/api/profile-action' and failure in {'launch-response', 'launch-offline'}:
                assert request.fetch().ok
                disconnected = failure == 'launch-offline'
                return request.abort('connectionreset')
            if path == '/api/launch-result':
                if disconnected:
                    return request.abort('connectionreset')
                return request.continue_()
            if path not in {'/api/target-action', '/api/dedicated-login/open', '/api/dedicated-login/verify',
                            '/api/action', '/api/profile-action'}:
                return request.abort()
            if path == '/api/action' and failure in {'mode', 'mode-response'}:
                disconnected = True
                if failure == 'mode-response':
                    assert request.fetch().ok
                    return request.abort('connectionreset')
            if path in {'/api/target-action', '/api/dedicated-login/verify'}:
                if failure == 'response':
                    assert request.fetch().ok  # The server saved it but the window lost the reply.
                    return request.abort('connectionreset')
                if failure == 'refresh':
                    disconnected = True
        if disconnected and urlparse(url).path == '/api/diagnostics':
            return request.abort('connectionreset')
        return request.continue_()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        with browser.new_page(viewport={'width': width, 'height': 850}, reduced_motion='reduce') as page:
            page.set_default_timeout(6000)
            page.on('pageerror', lambda e: errors.append(str(e)))
            page.route('**/*', route)
            page.add_init_script(f'localStorage.setItem("tiktok-heart-theme", "{theme}")')
            page.goto(base + '/')
            expect(page.locator('#home-next-step')).to_have_text('Добавить адресата')
            page.evaluate("state.autoRefresh = false")
            expect(page.locator("#refresh-state.active")).to_have_count(0)
            page.click('#home-next-step')
            expect(page.locator('#new-target-name')).to_be_focused()
            page.fill('#new-target-name', 'Test Friend')
            page.fill('#new-target-url', '@test_friend')
            page.click('#add-target-form button')
            status = page.locator('#target-create-status')
            if failure == 'refresh':
                expect(status).to_contain_text('Адресат добавлен.', timeout=2000)
                expect(page.locator('#targets-list')).to_be_hidden()
                expect(page.locator('.profile-meta')).not_to_contain_text('Адресатов: 0')
                disconnected = False
                status.get_by_role('button', name='Обновить').click()
            elif failure == 'response':
                expect(status).to_contain_text('Адресат уже в списке', timeout=2000)
            else:
                expect(status).to_contain_text('Адресат добавлен')
            expect(page.locator('#new-target-name')).to_have_value('')
            expect(page.locator('.target-item')).to_have_count(1)
            expect(page.locator('.target-item')).to_be_visible()
            assert not page.evaluate('document.documentElement.scrollWidth > window.innerWidth')
            expect(page.locator('.profile-item [data-profile-action="start"]')).to_have_count(0)
            expect(page.locator('.profile-meta')).not_to_contain_text('По расписанию')
            expect(page.locator('.target-item .badge')).to_have_text('без паузы')
            page.click('#profile-import-shortcut')
            page.click('#dedicated-login-open')
            expect(page.locator('#dedicated-login-verify')).to_be_enabled()
            expect(page.locator('[data-login-method="qr"]')).to_be_hidden()
            page.click('#dedicated-login-verify')
            if failure == 'refresh':
                expect(page.locator('#dedicated-login-result')).to_contain_text(
                    'Вход в TikTok подтверждён.', timeout=2000)
                expect(page.locator('#browser-auth-state')).to_have_text('Вход подтверждён')
                expect(page.locator('#dedicated-login-verify')).to_be_hidden()
                disconnected = False
                page.click('#dedicated-login-result button')
            elif failure == 'response':
                expect(page.locator('#dedicated-login-result')).to_contain_text('Вход в TikTok подтверждён', timeout=2000)
            page.click('#browser-next')
            expect(page.locator('#target-create-status')).to_have_text('')
            expect(page.locator('#message-scope')).to_have_value('default')
            if failure in {'shortcut', 'mode-response'}:
                shortcut = page.locator('#message-to-check')
                expect(shortcut).to_be_in_viewport()
                shortcut.click()
                expect(page.locator('#confirm-message')).to_contain_text('всех профилей')
                page.keyboard.press('Escape')
                expect(page.locator('#view-messages')).to_be_visible()
                assert not launches and '/api/action' not in posts
                shortcut.click()
            else:
                page.click('#message-to-home')
                page.click('#home-mode')
            page.click('#confirm-accept')
            expect(page.locator('#view-overview')).to_be_visible()
            if failure in {'mode', 'mode-response'}:
                expect(page.locator('#refresh-state')).to_have_class(re.compile(r'\berror\b'))
                mode = 'Проверка без отправки' if failure == 'mode' else 'Режим не подтверждён'
                expect(page.locator('#home-mode')).to_have_text(mode, timeout=1000)
                expect(page.locator('#launch-selected')).to_be_disabled()
                expect(page.locator('.profile-item [data-profile-action="start"]')).to_be_disabled()
                expect(page.locator('#dry-run-button')).to_be_disabled()
                expect(page.locator('#queue-meta')).to_contain_text('Обновите данные')
                assert not page.evaluate('document.documentElement.scrollWidth > window.innerWidth')
                disconnected = False
                if failure == 'mode':
                    page.get_by_role('button', name='Обновить режим').click()
                else:
                    page.click('#refresh-button')
            expect(page.locator('#launch-selected')).to_have_text('Запустить проверку')
            assert not launches
            page.click('#launch-selected')
            if failure == 'launch-offline':
                expect(page.locator('#home-next-step')).to_have_text('Проверить запуск', timeout=2000)
                expect(page.locator('#launch-recovery')).to_be_hidden()
                expect(page.locator('#queue-value')).to_have_text('Нет ответа о запуске')
                expect(page.locator('#launch-selected')).to_be_disabled()
                expect(page.locator('.profile-item [data-profile-action="start"]')).to_be_disabled()
                expect(page.locator('[data-action="restart_all"]')).to_be_disabled()
                disconnected = False
                page.evaluate('refresh({full:true})')
                expect(page.locator('#launch-selected')).to_be_disabled()
                page.click('#home-next-step')
                expect(page.locator('#launch-recovery')).to_be_hidden()
            expect(page.locator('#launch-selected')).to_be_enabled()
            if failure in {'launch-offline', 'launch-response'}:
                expect(page.locator('#toast')).to_contain_text('Проверка запущена', timeout=1500)
                assert posts.count('/api/launch-result') == (2 if failure == 'launch-offline' else 1)
                lines = adapter.launcher_log_path.read_text('utf8').splitlines()
                assert len([line for line in lines if 'Запуск задания' in line]) == 1
            assert launches == [('default', True)]
            assert opened == ['default']
            assert [path for path in posts if path != '/api/launch-result'] == [
                '/api/target-action', '/api/dedicated-login/open', '/api/dedicated-login/verify',
                '/api/action', '/api/profile-action']
            assert not errors
            assert not page.evaluate('document.documentElement.scrollWidth > window.innerWidth')
        browser.close()


@pytest.mark.skipif(not BROWSERS.exists(), reason='local Chromium not installed')
def test_first_run_reopens_after_saving_recipient_and_personal_message(first_run_server):
    adapter, base, opened, launches = first_run_server
    message = 'Привет, друг!'
    expected_posts = [
        '/api/target-action', '/api/dedicated-login/open', '/api/dedicated-login/verify', '/api/profile-messages',
    ]
    posts, errors = [], []

    def intercept(route):
        if not route.request.url.startswith(base + '/'):
            errors.append('Unexpected external request')
            return route.abort()
        if route.request.method == 'POST':
            posts.append(urlparse(route.request.url).path)
            if posts[-1] not in expected_posts:
                return route.abort()
        return route.continue_()

    with sync_playwright() as pw, pw.chromium.launch(headless=True) as browser:
        # Three fresh windows share local storage and one test server.
        # This covers reopening the UI, not restarting WebView2 or its server.
        context = browser.new_context(viewport={'width': 940, 'height': 850}, reduced_motion='reduce')
        context.set_default_timeout(5000)
        context.route('**/*', intercept)

        def open_window(pending=None):
            page = context.new_page()
            page.on('pageerror', lambda error: errors.append(str(error)))
            if pending is not None:
                page.route(base + '/api/diagnostics?*', lambda route: pending.append(route), times=1)
            page.goto(base + '/')
            expect(page.locator('#view-overview')).to_be_visible()
            return page

        page = open_window()
        page.get_by_role('button', name='Добавить адресата', exact=True).click()
        page.fill('#new-target-name', 'Test Friend')
        page.fill('#new-target-url', '@test_friend')
        page.click('#add-target-form button')
        expect(page.locator('#target-create-status')).to_contain_text('Адресат добавлен')
        page.close()

        # The first live response already offers login while schedule checks are still pending.
        diagnostics = []
        page = open_window(diagnostics)
        expect(page.locator('#home-next-step')).to_have_text('Войти в TikTok')
        expect(page.locator('#home-targets-info')).to_have_text('Всего · 1')
        expect(page.locator('#launch-selected')).to_be_hidden()
        assert posts == expected_posts[:1] and not opened
        page.click('#home-next-step')
        expect(page.locator('#view-browser')).to_be_visible()
        expect(page.locator('#bot-profile')).to_have_value('default')
        diagnostics.pop().continue_()
        expect(page.locator('#refresh-state')).to_contain_text('обновлено')
        expect(page.locator('#bot-profile')).to_have_value('default')
        page.click('#dedicated-login-open')
        page.click('#dedicated-login-verify')
        page.click('#browser-next')
        expect(page.locator('#message-scope')).to_have_value('default')
        page.fill('#message-editor', message)
        page.click('#message-save')
        expect(page.locator('#message-editor-state')).to_have_text('Сохранено')
        page.close()

        page = open_window()
        expect(page.locator('#queue-value')).to_have_text('Можно отправить')
        expect(page.locator('#home-next-step')).to_be_hidden()
        expect(page.locator('#launch-selected')).to_be_enabled()
        expect(page.locator('#home-targets-info')).to_have_text('Готовы · 1 из 1')
        expect(page.locator('#home-messages-info')).to_have_text('Личный набор · 1')
        page.click('#home-messages')
        expect(page.locator('#message-scope')).to_have_value('default')
        expect(page.locator('#message-editor')).to_have_value(message)
        assert posts == expected_posts and opened == ['default'] and not launches
        assert not errors

    (profile,) = adapter.get_profiles()
    assert profile.raw['targets'] == [{'name': 'Test Friend', 'url': 'https://www.tiktok.com/@test_friend'}]
    assert adapter.get_profile_messages('default')['text'] == message


@pytest.mark.skipif(not BROWSERS.exists(), reason='local Chromium not installed')
@pytest.mark.parametrize(('theme', 'width', 'failure'), [
    ('dark', 1280, 'control'), ('light', 420, 'profiles'), ('dark', 420, 'reply'), ('light', 960, 'external'), ('dark', 420, 'archive'), ('light', 820, 'both'),
])
def test_damaged_settings_journey(tmp_path, monkeypatch, theme, width, failure):
    monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(BROWSERS))
    app = ProjectAdapter(tmp_path)
    app.ensure_runtime_files()
    app.add_target('default', 'Friend', '@test_friend')
    app.update_control_state({'dry_run': True, 'paused': True})
    if failure in {'archive', 'both'}:
        app.create_auth_backup('default')
    if failure == 'both':
        app.control_state_path.write_bytes(b'{damaged-controls')
    path = app.profiles_path if failure in {'profiles', 'archive', 'both'} else app.control_state_path
    original = path.read_bytes()
    path.write_bytes(b'{private-marker')
    monkeypatch.setattr(app, 'get_worker_schedule_status_cached', lambda **_kw: {'enabled': False})
    monkeypatch.setattr(app, 'get_worker_schedule_status', lambda: {'enabled': False})
    monkeypatch.setattr(app, 'start_profile_worker', lambda *args: pytest.fail('unexpected launch'))
    monkeypatch.setattr(AppShellHandler, 'adapter', app)
    AppShellHandler._clear_diagnostics_cache()
    server = ThreadingHTTPServer(('127.0.0.1', 0), AppShellHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f'http://127.0.0.1:{server.server_port}'
    posts, errors = [], []

    def intercept(route):
        if not route.request.url.startswith(base + '/'):
            errors.append('external request')
            return route.abort()
        if route.request.method == 'POST':
            posts.append(urlparse(route.request.url).path)
            if posts[-1] not in {'/api/recover-controls', '/api/recover-profiles'}:
                return route.abort()
            if failure == 'reply':
                assert route.fetch().ok
                return route.abort('connectionreset')
        return route.continue_()

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            page = browser.new_page(viewport={'width': width, 'height': 750}, reduced_motion='reduce')
            page.set_default_timeout(4000)
            page.route('**/*', intercept)
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.add_init_script(f'localStorage.setItem("tiktok-heart-theme", "{theme}")')
            page.goto(base + '/')
            panel = page.locator('#settings-recovery')
            expect(panel).to_be_visible(timeout=3000)
            page.evaluate('state.autoRefresh = false')
            expect(page.locator('#refresh-state')).to_have_text('Проверьте настройки')
            assert page.is_hidden('#launch-selected')
            assert 'private-marker' not in page.inner_text('body')
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            assert not posts
            if failure == 'profiles':
                assert page.is_hidden('#settings-rebuild')
                assert 'profiles.json' in panel.inner_text()
                path.write_bytes(original)
                page.click('#settings-retry')
            else:
                page.click('#settings-rebuild')
                page.keyboard.press('Escape')
                expect(page.locator('#confirm-dialog')).not_to_be_visible()
                assert not posts and path.read_bytes() == b'{private-marker'
                page.click('#settings-rebuild')
                if failure == 'external':
                    path.write_bytes(original)
                page.click('#confirm-accept')
                if failure == 'both':
                    expect(page.locator('#settings-recovery-error')).to_contain_text('Профили восстановлены')
                    assert app.control_state_path.read_bytes() == b'{damaged-controls'
                    assert page.is_hidden('#launch-selected')
                    page.click('#settings-rebuild')
                    page.click('#confirm-accept')
            expect(panel).to_be_hidden()
            expect(page.locator('#home-next-step')).to_have_text('К очереди')
            expect(page.locator('#refresh-state.active')).to_have_count(0)
            assert page.evaluate('state.fullDiagnosticsLoaded && !state.refreshInFlight')
            expect(page.locator('#launch-selected')).to_be_disabled()
            if failure in {'profiles', 'external'}:
                assert path.read_bytes() == original
                assert not list((tmp_path / 'backups').glob('control_state_damaged*'))
            else:
                expect(page.locator('#queue-value')).to_have_text('Настройки запуска сброшены')
                copy, = (tmp_path / 'backups').glob(path.stem + '_damaged*')
                if failure in {'archive', 'both'}:
                    assert app.get_profiles()[0].raw['targets'][0]['name'] == 'Friend'
                assert copy.read_bytes() == b'{private-marker'
            expected = {'profiles': [], 'archive': ['/api/recover-profiles'],
                        'both': ['/api/recover-profiles', '/api/recover-controls']}
            assert posts == expected.get(failure, ['/api/recover-controls'])
            assert app.get_control_state()['dry_run'] and app.get_control_state()['paused']
            assert not errors
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
        AppShellHandler._clear_diagnostics_cache()
