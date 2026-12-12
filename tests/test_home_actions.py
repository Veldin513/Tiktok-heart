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
