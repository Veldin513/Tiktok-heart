"""Chromium UI checks on synthetic responses. Never connect to a real application."""
from urllib.parse import parse_qs, urlparse

import pytest
from test_desktop_profile_flow import WEB, desktop_page


@pytest.fixture
def desktop(monkeypatch):
    browsers = WEB.parents[1] / '.playwright-browsers'
    if not browsers.exists():
        pytest.skip('local Chromium not installed')
    monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(browsers))
    with desktop_page() as (page, calls, _):
        page.set_default_timeout(4000)
        page.emulate_media(reduced_motion='reduce')
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        page.evaluate('state.autoRefresh = false')
        yield page
        assert not any(method == 'POST' for method, *_ in calls)


def _key(request):
    return parse_qs(urlparse(request.request.url).query)['profile_key'][0]


def _overview(request):
    key = _key(request)
    request.fulfill(json={'ok': True, 'data': {
        'profile_key': key, 'label': key, 'scheduled': key == 'alpha', 'history_revision': 'rev',
        'launch_revision': 'rev', 'readiness': {'kind': 'ok', 'label': 'Можно запустить'},
        'queue': {'target_count': 4, 'ready_count': 1, 'recipients': [
            {'name': key + ' поздно', 'next_send_at': 2010000000},
            {'name': key + ' <рано>', 'next_send_at': 2000000000},
            {'name': key + ' готов', 'ready': True},
            {'name': key + ' проверить', 'unconfirmed': True}]},
        'run': {'run_id': key + '0', 'completed_at': 1794000000,
                'outcome': {'code': 'skipped', 'label': 'Последний', 'kind': 'info'}}}})


def _history(request):
    key = _key(request)
    rows = [{'run_id': key + str(i), 'at': 1794000000 - 86400 * i, 'duration': 42, 'total': 1,
             'outcome': {'code': code, 'label': key + ' ' + code, 'kind': 'info', 'confirmed_count': 0},
             'check': i == 2, 'targets': [{'name': key + ' Имя ' + str(i), 'label': 'Нет подтверждения'}]}
            for i, code in enumerate(['skipped', 'unknown', 'stopped', 'failed', 'partial'])]
    request.fulfill(json={'ok': True, 'data': {'profile_key': key, 'runs': rows}})


@pytest.mark.parametrize(('theme', 'width'), [('light', 980), ('dark', 1280), ('dark', 420)])
def test_overview_to_archive(desktop, theme, width):
    p = desktop
    p.set_viewport_size({'width': width, 'height': 820})
    p.evaluate('theme => applyTheme(theme)', theme)
    p.route('**/api/profile-overview?*', _overview)
    p.route('**/api/run-activity?*', _history)
    p.evaluate('loadHomeProfile()')
    p.wait_for_selector('.prior-run')
    assert p.locator('.prior-run').count() == 3
    assert 'alpha stopped' in p.inner_text('#home-earlier')
    assert 'Пропущено' not in p.inner_text('#home-earlier')
    assert p.locator('.availability-row span').all_text_contents() == [
        'alpha проверить', 'alpha готов', 'alpha <рано>']
    assert p.evaluate('document.documentElement.scrollWidth <= innerWidth')
    p.click('#home-all-runs')
    p.wait_for_selector('.run-entry')
    assert p.locator('.run-entry').count() == 5
    p.select_option('#runs-filter', 'problem')
    assert p.locator('.run-entry').count() == 3
    p.fill('#runs-target', 'имя 1')
    p.click('.run-entry summary')
    assert 'alpha Имя 1' in p.inner_text('.run-target')
    assert p.evaluate('document.documentElement.scrollWidth <= innerWidth')
    p.fill('#runs-date', '2020-01-01')
    assert 'Совпадений нет' in p.inner_text('#run-list')
    p.click('#runs-reset')
    assert p.locator('.run-entry').count() == 5
    p.select_option('#runs-profile', 'beta')
    p.wait_for_function('document.querySelector("#run-list").innerText.includes("beta")')
    assert 'alpha' not in p.inner_text('#run-list')
    assert p.input_value('#launch-profile') == 'alpha'
    p.keyboard.press('Control+l')
    assert p.evaluate('document.activeElement.id') == 'log-search'


def test_prior_run_opens_its_details_and_survives_refresh(desktop):
    p = desktop
    p.route('**/api/profile-overview?*', _overview)
    p.route('**/api/run-activity?*', _history)
    p.evaluate('loadHomeProfile()')
    p.click('.prior-run[data-run="alpha2"] strong')
    entry = p.locator('.run-entry[open]')
    entry.wait_for()
    assert 'alpha Имя 2' in entry.inner_text()
    assert p.evaluate('document.activeElement.parentElement.dataset.run') == 'alpha2'
    p.select_option('#runs-filter', 'check')
    assert 'alpha Имя 2' in entry.inner_text()
    p.evaluate('loadLogs()')
    assert 'alpha Имя 2' in entry.inner_text()
    p.select_option('#runs-profile', 'beta')
    p.wait_for_selector('.run-entry[data-run="beta2"]')
    assert not entry.count()
    p.click('[data-view="overview"]')
    p.click('#home-last-result')
    entry.wait_for()
    assert entry.get_attribute('data-run') == 'alpha0'


def test_late_home_response_cannot_replace_profile(desktop):
    p = desktop
    pending = []
    p.route('**/api/profile-overview?*', _overview)
    p.route('**/api/run-activity?*', lambda r: pending.append(r) if _key(r) == 'alpha' else _history(r))
    with p.expect_request('**/api/run-activity?*'):
        p.evaluate('loadHomeProfile()')
    p.select_option('#launch-profile', 'beta')
    p.wait_for_selector('.prior-run')
    with p.expect_response('**/api/run-activity?*'):
        _history(pending.pop())
    p.evaluate('loadHomeProfile()')
    assert 'beta unknown' in p.inner_text('#home-earlier')
    assert 'alpha' not in p.inner_text('#availability-list')
    p.click('#availability-open')
    p.wait_for_function('state.activeView === "profiles" && state.selectedProfileKey === "beta"')


@pytest.mark.parametrize('action', ['install', 'rollback'])
def test_updates_need_explicit_confirmation(desktop, action):
    page = desktop
    received = []

    def respond(r):
        endpoint = r.request.url.rsplit('/', 1)[-1]
        received.append((endpoint, r.request.post_data_json))
        r.fulfill(json={'ok': True, 'data': {
            'current_version': '2.3.0', 'available_version': '2.4.0' if endpoint == 'check' else '',
            'install_token': 'install' if endpoint == 'check' else '', 'rollback_token': 'rollback',
            'rollback_version': '2.2.0', 'restart_required': endpoint == action,
            'message': 'Перезапустите приложение' if endpoint == action else 'Готово'}})

    page.route('**/api/updates/*', respond)
    page.evaluate('applyUiMode("advanced");activateView("services")')
    assert not received
    first = 'check' if action == 'install' else 'status'
    page.click('#update-' + first)
    page.click('#update-' + action)
    page.keyboard.press('Escape')
    assert received == [(first, {})]
    page.click('#update-' + action)
    page.click('#confirm-accept')
    page.wait_for_selector('#update-check', state='hidden')
    assert received == [(first, {}), (action, {'token': action})]
    assert 'Перезапустите' in page.inner_text('#update-message')
    assert not page.locator('#source-updates button:visible').count()
