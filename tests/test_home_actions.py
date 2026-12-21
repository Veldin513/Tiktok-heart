"""Home shortcuts and visual feedback with an isolated page and mock responses."""
import pytest
from test_desktop_profile_flow import WEB, desktop_page

pytestmark = pytest.mark.skipif(not (WEB.parents[1] / '.playwright-browsers').exists(), reason='local Chromium not installed')


@pytest.fixture(autouse=True)
def local_browser(monkeypatch):
    monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(WEB.parents[1] / '.playwright-browsers'))


def overview(page, **fields):
    page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
    data = {'profile_key': 'beta', 'label': 'Beta', 'launch_revision': 'rev-beta',
            'readiness': {'kind': 'ok', 'label': 'Можно запустить'},
            'queue': {'target_count': 1, 'ready_count': 1}, **fields}
    page.route('**/api/profile-overview*', lambda route: route.fulfill(json={'ok': True, 'data': data}))
    page.select_option('#launch-profile', 'beta')
    page.wait_for_function('state.homeReadiness?.key === "beta"')


@pytest.mark.parametrize('action,label', [('browser', 'Нужен вход в TikTok'), ('profiles', 'Добавьте адресата')])
def test_home_opens_correct_profile_without_start_or_schedule_change(action, label):
    with desktop_page() as (page, calls, diag):
        overview(page, dry_run=True, readiness={'kind': 'warn', 'label': label, 'action': action})
        assert page.locator('#home-readiness').inner_text() == label
        assert page.locator('#launch-selected').is_disabled()
        page.click('#home-next-step', timeout=2000)
        assert page.locator('#view-' + action).is_visible()
        if action == 'browser':
            assert page.locator('#bot-profile').input_value() == 'beta'
        else:
            assert page.locator('#profiles-list .selected').get_attribute('data-profile-key') == 'beta'
            assert 'beta' in page.locator('#target-profile-caption').inner_text()
        assert diag['state']['active_profile'] == 'alpha'
        assert not any(method == 'POST' for method, _, _ in calls)


def test_pause_shortcut_opens_queue_without_removing_pause():
    with desktop_page() as (page, calls, diag):
        diag['state']['paused'] = diag['worker_queue']['paused'] = True
        overview(page)
        page.evaluate('refresh()')
        page.click('#home-next-step', timeout=2000)
        assert page.locator('#worker-queue-pause').is_visible()
        assert not any(method == 'POST' for method, _, _ in calls)


def test_pending_launch_survives_refresh_and_does_not_allow_a_second_click():
    with desktop_page() as (page, _, _):
        overview(page)
        pending = []
        page.route('**/api/profile-action', lambda route: pending.append(route))
        with page.expect_request('**/api/profile-action'):
            page.click('#launch-selected')
        page.evaluate('refresh()')
        button = page.locator('#launch-selected')
        assert button.is_disabled()
        assert button.get_attribute('aria-busy') == 'true'
        assert page.locator('[data-action="stop_all"]').first.is_enabled()
        assert button.evaluate("el => getComputedStyle(el, '::before').animationName") != 'none'
        page.emulate_media(reduced_motion='reduce')
        assert button.evaluate("el => getComputedStyle(el, '::before').animationName") == 'none'
        button.evaluate('el => el.click()')
        assert len(pending) == 1
        pending[0].fulfill(status=409, json={'ok': False, 'error': 'Тест отменён'})
        page.locator('#launch-selected:enabled').wait_for(timeout=2500)
        assert button.get_attribute('aria-busy') != 'true'


def test_home_partial_result_explains_how_many_messages_were_accepted():
    with desktop_page() as (page, _, _):
        overview(page, run={'total_targets': 3, 'reason': 'chat_blocked',
                            'outcome': {'code': 'partial', 'label': 'Отправлено не всё',
                                        'kind': 'warn', 'confirmed_count': 2}})
        meta = page.locator('#home-last-meta').inner_text()
        assert '2 из 3' in meta
        assert 'Отправка не начиналась' not in meta


def test_unknown_receipt_has_priority_over_later_network_error():
    with desktop_page() as (page, _, _):
        overview(page, run={'reason': 'offline', 'outcome': {
            'code': 'unknown', 'kind': 'warn', 'label': 'Не удалось подтвердить отправку'}})
        assert 'проверьте чат' in page.locator('#home-last-meta').inner_text().lower()


def test_setup_from_browser_to_message_editor_keeps_profile_and_requires_mode_consent():
    with desktop_page() as (page, calls, diag):
        page.set_default_timeout(4500)
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        diag['profile_login_confirmed'] = {'alpha': False, 'beta': True}
        diag['state']['dry_run'] = False
        page.evaluate('state.autoRefresh = false; refresh({full:true})')
        page.click('[data-view="browser"]')
        page.select_option('#bot-profile', 'beta')
        page.click('#browser-next')
        page.wait_for_selector('#message-to-home')
        assert page.input_value('#message-scope') == 'beta'
        text = page.input_value('#message-editor')
        page.fill('#message-editor', 'unsaved draft')
        assert page.locator('#message-to-home').is_hidden()
        page.fill('#message-editor', text)
        page.click('#message-to-home')
        assert page.input_value('#launch-profile') == 'beta'
        assert page.evaluate('state.diagnostics.state.active_profile') == 'alpha'
        page.click('#home-mode')
        assert 'всех профилей' in page.inner_text('#confirm-message')
        page.click('#confirm-dialog [value=cancel]')
        assert not [c for c in calls if c[0] == 'POST']
        requests = []

        def mode(route):
            payload = route.request.post_data_json
            requests.append(payload)
            diag['state']['dry_run'] = payload['enabled']
            route.fulfill(json={'ok': True, 'data': {'dry_run': payload['enabled']}})

        page.route('**/api/action', mode)
        page.click('#home-mode')
        page.click('#confirm-accept')
        page.wait_for_function('document.querySelector("#launch-selected").dataset.dryRun === "true"')
        assert requests == [{'action': 'set_dry_run', 'enabled': True}]
        assert page.inner_text('#launch-selected') == 'Запустить проверку'
        assert page.input_value('#launch-profile') == 'beta'
        page.click('#home-mode')
        assert 'Разрешить отправку' in page.inner_text('#confirm-title')
        page.keyboard.press('Escape')
        assert len(requests) == 1
        assert not [c for c in calls if c[0] == 'POST']


def test_unconfirmed_login_does_not_offer_next_profile_step():
    with desktop_page() as (page, _, diag):
        page.set_default_timeout(4500)
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        diag['profile_login_confirmed'] = {'alpha': True, 'beta': False}
        page.evaluate('state.autoRefresh = false; refresh({full:true})')
        page.click('[data-view="browser"]')
        page.wait_for_selector('#browser-next')
        page.select_option('#bot-profile', 'beta')
        page.wait_for_function('state.selectedBrowserProfile?.profile_key === "beta"')
        assert page.is_hidden('#browser-next')


def test_home_explains_skip_after_previous_unconfirmed_send():
    with desktop_page() as (page, _, _):
        overview(page, run={'reason': 'previous_unconfirmed', 'outcome': {
            'code': 'skipped', 'kind': 'info', 'label': 'Отправка не начиналась'}})
        assert page.locator('#home-last-result').inner_text() == 'Отправка не начиналась'
        assert 'Предыдущая отправка' in page.locator('#home-last-meta').inner_text()
        assert 'проверьте чат' in page.locator('#home-last-meta').inner_text()
        assert page.locator('#launch-selected').is_enabled()


def test_message_check_shortcut_ignores_stale_profile_and_never_enables_sending():
    with desktop_page() as (page, calls, diag):
        page.set_default_timeout(4000)
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        diag['profile_login_confirmed'] = {'alpha': True, 'beta': True}
        diag['profiles']['items'][0]['target_count'] = 1
        diag['state']['dry_run'] = False
        page.evaluate('state.autoRefresh = false; refresh({full:true})')
        page.click('[data-view="browser"]')
        page.select_option('#bot-profile', 'beta')
        page.click('#browser-next')
        page.locator('#message-next').wait_for()
        assert page.is_hidden('#message-to-check')
        assert 'добавьте адресата' in page.inner_text('#message-next-hint')
        diag['profiles']['items'][1]['target_count'] = 1
        page.evaluate('refresh({full:true})')
        page.click('#message-to-check')
        page.evaluate('selectMessageScope("alpha")')
        assert page.is_hidden('#message-next')
        page.evaluate('loadMessages()')
        page.click('#confirm-accept')
        assert page.is_visible('#view-messages')
        assert page.input_value('#message-scope') == 'alpha'
        page.click('#message-to-check')
        diag['state']['dry_run'] = True
        page.evaluate('refresh({full:true})')
        page.click('#confirm-accept')
        assert page.is_hidden('#message-to-check')
        assert 'К проверке' in page.inner_text('#message-to-home')
        assert not [c for c in calls if c[0] == 'POST']
