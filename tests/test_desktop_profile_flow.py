"""Exercise the real HTML/JS with synthetic local data; no TikTok or Telegram calls."""
from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

WEB = Path(__file__).resolve().parents[1] / 'app_shell/web'
pytestmark = pytest.mark.skipif(not (WEB.parents[1] / '.playwright-browsers').exists(), reason='local Chromium not installed')


@pytest.fixture(autouse=True)
def local_browser(monkeypatch):
    monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(WEB.parents[1] / '.playwright-browsers'))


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
                    request.fulfill(status=500, json={'ok': False, 'error': 'Не удалось остановить управление Telegram.'})
                    return
                data = {}
            elif path == '/api/journal-feed':
                data = {'entries': [], 'limited': False, 'unavailable': False}
            elif path == '/api/profile-overview':
                data = {'label': key, 'launch_revision': 'rev-' + key, 'readiness': {'label': 'Можно запустить', 'kind': 'ok'}, 'scheduled': key == 'alpha',
                        'queue': {'target_count': 1, 'ready_count': int(key == 'beta'),
                                  'cooldown_count': int(key == 'alpha'), 'next_send_in_s': 7200},
                        'run': {'completed_at': 1793556099, 'reason': 'chat_blocked',
                                'outcome': {'code': 'failed', 'label': f'{key}: отправка не выполнена', 'kind': 'bad'}}}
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


def test_home_does_not_attribute_previous_result_to_another_profile():
    with desktop_page() as (page, _, _):
        page.locator('#home-last-result').get_by_text('alpha', exact=False).wait_for()
        pending = []
        page.route('**/api/profile-overview?profile_key=beta*', lambda route: pending.append(route))
        with page.expect_request('**/api/profile-overview?profile_key=beta*'):
            page.select_option('#launch-profile', 'beta')
        assert 'alpha' not in page.locator('#home-last-result').inner_text()
        assert not page.locator('#home-last-meta').inner_text()
        assert not page.locator('#home-current-state').inner_text()
        assert not page.locator('#launch-selected').get_attribute('data-launch-revision')
        pending[0].fulfill(status=500, json={'ok': False, 'error': 'Недоступно'})
        page.wait_for_function("document.querySelector('#launch-readiness').textContent.includes('Недоступно')")
        assert 'alpha' not in page.locator('#home-last-result').inner_text()
        assert page.locator('#launch-selected').is_disabled()
        assert 'Проверяем' not in page.locator('#queue-value').inner_text()


def test_home_distinguishes_partial_telegram_delivery_and_pending_queue():
    with desktop_page() as (page, _, diag):
        page.locator('#home-last-result').get_by_text('alpha', exact=False).wait_for()
        diag['worker_queue']['waiting'] = [{'profile': 'beta', 'label': 'beta', 'position': 1}]
        report = {'ok': False, 'sent_count': 2, 'failed_count': 1, 'photos': {'sent_count': 1, 'failed_count': 2}}
        data = {'profile_key': 'alpha', 'label': 'alpha', 'readiness': {'kind': 'ok'},
                'run': {'notification': report}, 'queue': {'target_count': 1, 'ready_count': 1}}
        page.route('**/api/profile-overview*', lambda route: route.fulfill(json={'ok': True, 'data': data}))
        page.evaluate('refresh()')
        notice = page.locator('#home-notification').inner_text()
        assert '2 из 3' in notice and '1 из 3' in notice
        assert page.locator('#launch-selected').inner_text() == 'В очередь'


def test_stopping_and_broken_queue_do_not_offer_unpause_or_start():
    with desktop_page() as (page, _, diag):
        page.locator('#home-last-result').get_by_text('alpha', exact=False).wait_for()
        page.select_option('#launch-profile', 'beta')
        page.locator('#home-last-result').get_by_text('beta', exact=False).wait_for()
        diag['state']['stop_requested'] = True
        diag['worker_queue']['paused'] = True
        page.evaluate('refresh()')
        assert page.locator('#launch-selected').is_disabled()
        assert page.locator('#queue-value').inner_text() != 'Можно отправить'
        assert 'Останов' in page.locator('#worker-queue-status').text_content()
        assert page.locator('#worker-queue-pause').get_attribute('hidden') is not None
        diag['state']['stop_requested'] = False
        diag['worker_queue']['error'] = 'Ошибка очереди'
        page.evaluate('refresh()')
        assert page.locator('#worker-queue-pause').get_attribute('hidden') is not None
        assert page.locator('#launch-selected').is_disabled()
        del diag['worker_queue']['error']
        diag['state']['paused'] = True
        page.evaluate('refresh()')
        assert page.locator('#worker-queue-pause').get_attribute('hidden') is None
        assert 'Продолжить' in page.locator('#worker-queue-pause').text_content()


def test_resume_button_sends_only_the_displayed_queue_token():
    with desktop_page() as (page, calls, diag):
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        diag['worker_queue'].update(waiting=[{'profile': 'beta', 'label': 'beta', 'position': 1}],
                                    resume_token='waiting-only', cancel_token='all-jobs')
        page.evaluate('refresh()')
        page.click('[data-view="profiles"]')
        with page.expect_response('**/api/worker-queue/resume'):
            page.click('#worker-queue-resume', timeout=2500)
        assert ('POST', '/api/worker-queue/resume', {'resume_token': 'waiting-only'}) in calls
        # The POST starts its own read. Wait until it has applied before simulating a stop.
        page.locator('#worker-queue-resume:enabled').wait_for(timeout=2500)
        diag['state']['stop_requested'] = True
        page.evaluate('refresh({full:true, waitForResult:true})')
        assert page.locator('#worker-queue-resume').is_hidden()


def test_duplicate_recipient_does_not_show_a_due_time_or_offer_start():
    with desktop_page() as (page, _, diag):
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        diag['profiles']['items'][0].update(target_count=2, duplicate_targets=True)
        data = {'label': 'alpha', 'readiness': {'kind': 'warn', 'label': 'Адресаты повторяются', 'action': 'profiles'},
                'queue': {'target_count': 2, 'ready_count': 0, 'duplicate_targets': True}}
        page.route('**/api/profile-overview*', lambda route: route.fulfill(json={'ok': True, 'data': data}))
        page.evaluate('refresh({full:true})')
        assert 'повтор' in page.locator('#queue-value').inner_text().lower()
        assert page.locator('#launch-selected').is_disabled()
        page.click('[data-view="profiles"]')
        assert page.locator('[data-profile-key="alpha"] .profile-run-actions button').is_disabled()


def test_live_profile_revision_updates_only_when_needed_and_clears_deleted_profile():
    with desktop_page() as (page, calls, diag):
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        diag['profiles']['revision'] = 'one'
        page.evaluate('refresh({full:true})')
        calls.clear()
        page.route('**/api/live', lambda route: route.fulfill(json={'ok': True, 'data': {
            'profiles': {'total': diag['profiles']['total'], 'revision': diag['profiles']['revision']}}}))
        page.evaluate('refresh()')
        assert not any(path == '/api/diagnostics' for _, path, _ in calls)
        diag['profiles'].update(revision='two', items=[], total=0)
        page.evaluate('refresh()')
        assert sum(path == '/api/diagnostics' for _, path, _ in calls) == 1
        assert page.locator('#launch-profile option[value="alpha"]').count() == 0
        assert page.locator('#launch-selected').is_disabled()
        assert 'alpha' not in page.locator('#home-last-result').inner_text()


def test_dry_run_toast_does_not_claim_a_real_send():
    with desktop_page() as (page, _, diag):
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        diag['state']['dry_run'] = True
        page.evaluate('refresh()')
        assert page.locator('#launch-selected').inner_text() == 'Запустить проверку'
        page.click('#launch-selected')
        page.wait_for_function('document.querySelector("#toast").classList.contains("show")')
        assert 'Проверка запущена' in page.locator('#toast').inner_text()


def test_shared_editor_uses_latest_revision_on_second_save():
    with desktop_page() as (page, calls, _):
        page.click('[data-view="messages"]')
        for text in ['First edit', 'Second edit']:
            page.fill('#message-editor', text)
            page.click('#message-save')
            page.wait_for_function("document.querySelector('#message-editor-state').textContent === 'Сохранено'")
        assert [data['revision'] for method, path, data in calls
                if method == 'POST' and path == '/api/message-pool'] == ['original', 'saved']


def test_diagnostics_text_action_confirms_draft_and_selects_the_checked_profile():
    with desktop_page() as (page, calls, _):
        page.click('[data-view="messages"]')
        page.wait_for_function("document.querySelector('#message-editor').value === 'Shared text'")
        page.fill('#message-editor', 'Shared draft')
        page.click('[data-view="overview"]')
        page.select_option('#launch-profile', 'beta')
        page.click('#open-checks')
        action = page.locator('[data-check-action="messages"]')
        action.click()
        page.locator('#confirm-dialog [value="cancel"]').click(timeout=2500)
        assert page.locator('#view-diagnostics').is_visible()
        assert page.locator('#message-editor').input_value() == 'Shared draft'
        assert page.locator('#message-scope').input_value() == ''
        action.click()
        page.click('#confirm-accept')
        page.wait_for_function("document.querySelector('#message-editor').value === 'Own text'")
        assert page.locator('#message-scope').input_value() == 'beta'
        page.fill('#message-editor', 'Beta draft')
        page.click('[data-view="diagnostics"]')
        action.click()
        page.locator('#view-messages').wait_for()
        assert page.locator('#message-editor').input_value() == 'Beta draft'
        page.click('#message-save')
        page.wait_for_function("document.querySelector('#message-editor-state').textContent === 'Сохранено'")
        assert [(path, body) for method, path, body in calls if method == 'POST'] == [
            ('/api/profile-messages', {'profile_key': 'beta', 'text': 'Beta draft', 'revision': 'rev-beta',
                                       'backup': True, 'normalize': False})]


def test_revisiting_message_scope_ignores_delayed_response_and_locks_edits_during_save():
    with desktop_page() as (page, _, _):
        page.click('[data-view="messages"]')
        pending = []
        page.route('**/api/profile-messages**', lambda route: pending.append(route))
        selector = page.locator('#message-scope')
        editor = page.locator('#message-editor')
        with page.expect_request('**/api/profile-messages**'):
            selector.select_option('beta')
        assert editor.is_disabled()
        assert page.locator('#message-save').is_disabled()
        selector.select_option('')
        with page.expect_request('**/api/profile-messages**'):
            selector.select_option('beta')
        assert editor.is_disabled()
        pending[1].fulfill(json={'ok': True, 'data': {'text': 'Current', 'revision': 'new',
                                                     'source': 'personal', 'profile_key': 'beta'}})
        editor.fill('Draft')
        with page.expect_request_finished(lambda req: req == pending[0].request):
            pending[0].fulfill(json={'ok': True, 'data': {'text': 'Obsolete', 'revision': 'old',
                                                         'source': 'personal', 'profile_key': 'beta'}})
        page.click('#message-save')
        assert editor.is_disabled() and selector.is_disabled()
        assert pending[2].request.post_data_json['text'] == 'Draft'
        assert pending[2].request.post_data_json['revision'] == 'new'
        pending[2].fulfill(status=409, json={'ok': False, 'error': 'Conflict'})
        page.locator('#message-editor:enabled').wait_for()
        assert editor.input_value() == 'Draft'
        assert selector.is_enabled()
        assert 'несохранённые' in page.locator('#message-editor-state').inner_text()


def test_diagnostics_hides_previous_profile_actions_while_loading():
    with desktop_page() as (page, _, diag):
        page.click('#open-checks')
        action = page.locator('[data-check-action="messages"]')
        action.wait_for()
        pending = []
        page.route('**/api/checks?**', lambda route: pending.append(route))
        page.select_option('#diagnostic-profile', 'beta')
        assert action.count() == 0
        assert page.locator('#diagnostic-copy').is_disabled()
        pending[0].fulfill(json={'ok': True, 'data': {'profile_key': 'beta', 'profiles': diag['profiles']['items'],
            'checks': [{'key': 'text', 'status': 'warning', 'action': 'messages'}]}})
        action.click()
        page.locator('#view-messages').wait_for()
        assert page.locator('#message-scope').input_value() == 'beta'


def test_home_profile_selection_and_personal_text_do_not_change_schedule(tmp_path):
    with desktop_page() as (page, calls, diag):
        page.locator('#home-last-meta').get_by_text('Когда:', exact=False).wait_for()
        assert 'Чат не удалось открыть' in page.locator('#home-last-meta').inner_text()
        assert page.locator('#home-current-state').inner_text() == 'Сейчас отправка не выполняется.'
        page.select_option('#launch-profile', 'beta')
        page.wait_for_function("document.querySelector('#home-last-result').textContent.includes('beta')")
        assert page.locator('#launch-selected').is_enabled()
        assert page.locator('#queue-value').inner_text() == 'Можно отправить'
        assert 'alpha' in page.locator('#home-schedule-profile').inner_text()
        assert page.locator('#schedule-card-meta').inner_text() == 'при входе в Windows · повтор 12 ч'
        assert page.locator('#view-overview #open-checks').count() == 1
        assert 'Профилей: 2' in page.locator('.home-system-summary').inner_text()
        page.click('[data-view="messages"]')
        page.select_option('#message-scope', 'beta')
        page.wait_for_function("document.querySelector('#message-editor').value === 'Own text'")
        page.fill('#message-editor', 'My text')
        page.click('#message-save')
        page.wait_for_function("document.querySelector('#message-editor-state').textContent === 'Сохранено'")
        writes = [(path, payload) for method, path, payload in calls if method == 'POST']
        assert writes == [('/api/profile-messages', {'text': 'My text', 'profile_key': 'beta',
            'revision': 'rev-beta', 'backup': True, 'normalize': False})]
        assert diag['state']['active_profile'] == 'alpha'
        page.click('[data-view="overview"]')
        page.click('#launch-selected')
        page.wait_for_function("document.querySelector('#launch-selected').disabled === false")
        assert ('POST', '/api/profile-action', {'action': 'start', 'profile_key': 'beta', 'launch_revision': 'rev-beta'}) in calls
        for theme in ['light', 'dark']:
            if page.locator('html').get_attribute('data-theme') != theme:
                page.click('#theme-toggle')
            for width in [980, 1280]:
                page.set_viewport_size({'width': width, 'height': 820})
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                assert page.locator('#launch-selected').is_visible()
                assert page.locator('#home-telegram').is_visible()
                assert page.locator('#view-overview [data-action="stop_all"]').is_visible()
                assert page.locator('#view-overview details').count() == 0
                assert page.locator('#view-overview [data-action="stop_all"]').bounding_box()['y'] < 500
                assert page.locator('#queue-value').bounding_box()['y'] < 720
            page.screenshot(path=str(tmp_path / f'home-{theme}.png'), full_page=True, animations='disabled')
            page.click('#home-telegram')
            page.locator('#telegram-token:enabled').wait_for()
            assert page.locator('#view-services').is_visible()
            assert page.locator('#telegram-toggle').is_hidden()
            assert not page.locator('#view-services details').count()
            for width in [1280, 980, 720]:
                page.set_viewport_size({'width': width, 'height': 820})
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                page.locator('#telegram-settings-form button[type=submit]').click(trial=True, timeout=3000)
                if width != 720:
                    page.screenshot(path=str(tmp_path / f'telegram-{theme}-{width}.png'), animations='disabled')
            page.set_viewport_size({'width': 1280, 'height': 820})
            page.evaluate("renderTelegramControls({telegram_ready:true,telegram_bot:{running:true}})")
            assert page.locator('#telegram-toggle').inner_text() == 'Выключить бота'
            assert page.locator('#telegram-token').is_disabled()
            assert page.locator('#telegram-settings-form button[type=submit]').is_hidden()
            page.evaluate("renderTelegramControls(state.diagnostics)")
            page.click('[data-view="overview"]')
        stop = page.locator('#view-overview [data-action="stop_all"]')
        stop.click()
        assert 'Расписание сохранится' in page.locator('#confirm-message').inner_text()
        page.click('#confirm-dialog [value="cancel"]')
        assert not any(path == '/api/action' for _, path, _ in calls)
        stop.click()
        page.click('#confirm-accept')
        page.locator('#home-stop-error').wait_for()
        assert 'Telegram' in page.locator('#home-stop-error').inner_text()
        stop.click()
        page.click('#confirm-accept')
        page.wait_for_function("document.querySelector('#toast').textContent.includes('Расписание сохранено')")
        assert page.locator('#home-stop-error').is_hidden()
        assert [body for _, path, body in calls if path == '/api/action'] == [{'action': 'stop_all'}] * 2
        page.evaluate("""() => {
            const queue = {resume_token:'waiting-only', waiting:[{profile:'alpha', label:'alpha', position:1}]};
            renderWorkerQueue(queue);
            renderProfileSelectors({...state.diagnostics, worker_queue:queue});
        }""")
        assert page.locator('#home-queue-status').inner_text() == 'Ожидают запуска: 1'
        assert page.locator('#worker-queue-resume').get_attribute('hidden') is None
        assert page.locator('details #worker-queue-resume').count() == 0
        page.evaluate("renderProfileSelectors({...state.diagnostics, state:{stop_requested:true}})")
        assert 'Остановка' in page.locator('#home-queue-status').inner_text()


def test_recovery_result_shown_once_without_overwriting_subsequent_updates():
    with desktop_page() as (page, calls, diag):
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        notice = 'Прерванное обновление отменено. Восстановлена версия 2.9.9.'
        diag['recovery_notice'] = notice
        page.evaluate('refresh({full:true})')
        assert page.text_content('#toast') == notice
        assert page.text_content('#update-message') == notice
        page.evaluate('toast("Готово"); $("#update-message").textContent = "Проверено"')
        page.evaluate('refresh({full:true})')
        assert page.text_content('#toast') == 'Готово'
        assert page.text_content('#update-message') == 'Проверено'
        assert not any('/api/updates/' in path for _, path, _ in calls)


def test_profile_restore_notice_shown_once_without_changing_updates():
    with desktop_page() as (page, calls, diag):
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        before = page.text_content('#update-message')
        notice = 'Профиль «alpha». Восстановление из копии прервалось. Возвращены исходные файлы.'
        diag['profile_restore_notice'] = notice
        page.evaluate('refresh({full:true})')
        assert page.text_content('#toast') == notice
        page.evaluate('toast("Готово")')
        page.evaluate('refresh({full:true})')
        assert page.text_content('#toast') == 'Готово'
        assert page.text_content('#update-message') == before
        assert not any(method == 'POST' for method, *_ in calls)


@pytest.mark.parametrize('failed', [False, True])
def test_first_home_actions_do_not_wait_for_schedule(failed):
    with desktop_page() as (page, calls, diag):
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        pending = []
        initial = {**diag, 'worker_schedule': {'state': 'pending'}}
        page.route('**/api/live?startup=1&*', lambda r: r.fulfill(json={'ok': True, 'data': initial}))
        page.route('**/api/diagnostics?fresh=1&*', lambda r: pending.append(r))
        with page.expect_request('**/api/diagnostics?fresh=1&*', timeout=4000):
            page.reload()
        page.wait_for_function('document.querySelector("#launch-selected").dataset.launchRevision === "rev-alpha"', timeout=4000)
        assert page.locator('#launch-selected').is_enabled()
        assert 'Проверяем' in page.inner_text('#schedule-value')
        assert page.locator('#schedule-save').is_disabled()
        assert page.locator('#schedule-enabled').is_disabled()
        page.wait_for_function('state.refreshInFlight')
        assert len(pending) == 1
        if failed:
            pending.pop().fulfill(status=500, json={'ok': False, 'error': 'Нет данных'})
        else:
            pending.pop().fulfill(json={'ok': True, 'data': diag})
        page.wait_for_function('!state.refreshInFlight', timeout=4000)
        assert page.inner_text('#schedule-value') == ('Нет данных' if failed else 'Включён')
        assert page.locator('#schedule-save').is_disabled() == failed
        assert page.locator('#raw-diagnostics').count() == 0
        assert not any(method == 'POST' for method, *_ in calls)


def test_home_login_keeps_selected_profile_when_full_diagnostics_arrive_late():
    with desktop_page() as (page, calls, diag):
        page.set_default_timeout(5000)
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        diag['worker_queue']['awaiting_login'] = [{'profile': 'beta', 'can_resume': False}]
        pending = []
        page.route('**/api/diagnostics?*', lambda route: pending.append(route), times=1)
        with page.expect_request('**/api/diagnostics?*'):
            page.reload()
        page.select_option('#launch-profile', 'beta')
        page.get_by_role('button', name='Войти в TikTok', exact=True).click()
        page.locator('#view-browser').wait_for(state='visible')
        assert page.input_value('#bot-profile') == 'beta'
        pending.pop().fulfill(json={'ok': True, 'data': diag})
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        assert page.input_value('#bot-profile') == page.input_value('#launch-profile') == 'beta'
        page.wait_for_function("state.selectedBrowserProfile?.profile_key === 'beta'")
        assert not any(method == 'POST' for method, *_ in calls)


@pytest.mark.parametrize('theme,width', [('dark', 1280), ('light', 420)])
def test_disconnected_bot_still_can_be_stopped_and_restores_without_a_second_start(theme, width):
    from yara_app.telegram_errors import POLLING_ISSUES

    with desktop_page() as (page, calls, diag):
        page.set_viewport_size({'width': width, 'height': 820})
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        page.evaluate('t=>applyTheme(t)', theme)
        diag['telegram_ready'] = True
        diag['telegram_bot'] = {'running': True}
        for issue in ('offline', None, 'token', 'conflict'):
            running = issue not in ('token', 'conflict')
            status = diag['telegram_bot']
            status['running'] = running
            title, detail = POLLING_ISSUES.get(issue, ('Бот включён', 'Кнопки в чате работают'))
            status['issue'] = {'title': title, 'detail': detail} if issue else None
            page.evaluate('refresh({silent:true})')
            assert page.text_content('#home-bot-status') == page.text_content('#telegram-state') == title
            assert detail in page.text_content('#telegram-guide')
            assert page.get_attribute('#home-telegram', 'data-action') == ('stop_telegram' if running else 'start_telegram')
            assert page.get_attribute('#telegram-toggle', 'data-action') == ('stop_telegram' if running else 'start_telegram')
            page.click('[data-view="services"]')
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
            page.click('[data-view="overview"]')
        assert not any(method == 'POST' for method, *_ in calls)
