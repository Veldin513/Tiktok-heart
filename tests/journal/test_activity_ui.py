"""Chromium UI checks on synthetic responses. Never connect to a real application."""
from urllib.parse import parse_qs, urlparse

import pytest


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
    assert p.locator('.availability-row strong').all_text_contents() == [
        'alpha проверить', 'alpha готов', 'alpha <рано>']
    assert p.evaluate('document.documentElement.scrollWidth <= innerWidth')
    p.click('#home-all-runs')
    p.wait_for_selector('.run-entry')
    assert p.locator('#tab-runs').get_attribute('aria-pressed') == 'true'
    assert 'alpha stopped' in p.inner_text('.run-entry[data-run="alpha2"] summary')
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


@pytest.mark.parametrize('action', ['focus', 'search', 'filter', 'leave'])
def test_slow_run_shortcut_yields_to_user_input(desktop, action):
    p = desktop
    p.route('**/api/profile-overview?*', _overview)
    p.route('**/api/run-activity?*', _history)
    p.evaluate('loadHomeProfile()')
    link = p.locator('.prior-run[data-run="alpha2"]')
    link.wait_for()
    pending = []
    p.route('**/api/run-activity?*', lambda route: pending.append(route))
    with p.expect_request('**/api/run-activity?*'):
        link.click()
    if action == 'leave':
        p.click('[data-view="messages"]')
        p.fill('#message-editor', 'Local draft')
    elif action == 'filter':
        p.select_option('#runs-filter', 'check')
    elif action == 'focus':
        p.focus('#runs-target')
    else:
        p.fill('#runs-target', 'имя 2')
    with p.expect_request_finished(lambda request: request == pending[0].request):
        _history(pending[0])
    if action == 'leave':
        p.evaluate('() => new Promise(requestAnimationFrame)')
    else:
        p.wait_for_selector('.run-entry[data-run="alpha2"]')
    if action != 'filter':
        assert p.evaluate('document.activeElement.id') == ('message-editor' if action == 'leave' else 'runs-target')
    assert not p.locator('#run-list details[open]').count()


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
    page.evaluate('activateView("services")')
    page.click('#source-updates > summary')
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


def test_home_opens_history_after_process_exits_without_a_final_write(desktop):
    page = desktop
    page.route('**/api/run-activity?*', lambda r: r.fulfill(json={
        'ok': True, 'data': {'profile_key': 'alpha', 'runs': []},
    }))
    page.evaluate("""() => {
        state.launchProfileKey = 'alpha';
        window.snapshot = {history_revision: 'same', queue:{}, run:{run_id:'alpha0',outcome:{code:'running'}}};
        return activity.showHome('alpha', snapshot);
    }""")
    assert page.is_disabled('#home-last-result')
    page.route('**/api/run-activity?*', _history)
    page.evaluate("""() => {
        snapshot.run.outcome.code = 'unknown';
        return activity.showHome('alpha', snapshot);
    }""")
    assert page.is_enabled('#home-last-result')
    assert page.get_attribute('#home-last-result', 'data-run') == 'alpha0'


@pytest.mark.parametrize(('action', 'http_status'), [
    pytest.param('status', 500, id='status'),
    pytest.param('rollback', 400, id='rollback'),
    pytest.param('rollback', 500, id='rollback-unconfirmed'),
])
def test_failed_update_request_clears_previous_actions(desktop, action, http_status):
    page = desktop
    received = []

    def respond(route):
        endpoint = route.request.url.rsplit('/', 1)[-1]
        received.append(endpoint)
        if len(received) == 1:
            token = 'rollback' if action == 'rollback' else ''
            return route.fulfill(json={'ok': True, 'data': {
                'current_version': '2.3.1', 'available_version': '2.3.2',
                'install_token': 'install', 'rollback_token': token, 'rollback_version': '2.3.0' if token else ''}})
        if len(received) == 2:
            return route.fulfill(status=http_status, json={'ok': False, 'error': 'Локальная копия изменилась.'})
        route.fulfill(json={'ok': True, 'data': {'current_version': '2.3.1', 'rollback_token': ''}})

    page.route('**/api/updates/*', respond)
    page.evaluate('activateView("services")')
    page.click('#source-updates > summary')
    page.click('#update-check')
    page.wait_for_selector('#update-install')
    page.click('#update-' + action)
    if action == 'rollback':
        page.click('#confirm-accept')
    if action == 'rollback' and http_status == 500:
        # A server failure may have happened after the rollback. Only recheck the local state.
        page.locator('#update-message').get_by_text('Сейчас установлена версия 2.3.1', exact=False).wait_for()
    else:
        page.locator('#update-message').get_by_text('Локальная копия изменилась.').wait_for()
        assert not page.locator('#update-rollback:visible, #update-install:visible').count()
        assert received == ['check', action]
        page.click('#update-status')
    page.wait_for_function("document.querySelector('#update-message').textContent.includes('нет копии')")
    assert not page.locator('#update-rollback:visible, #update-install:visible').count()
    assert received == ['check', action, 'status']
