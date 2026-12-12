"""Verify the displayed profile, archive and actions with synthetic reports."""

import pytest
from test_desktop_profile_flow import WEB, desktop_page

pytestmark = pytest.mark.skipif(not (WEB.parents[1] / '.playwright-browsers').exists(), reason='local Chromium not installed')


@pytest.fixture(autouse=True)
def local_browser(monkeypatch):
    monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(WEB.parents[1] / '.playwright-browsers'))


def test_failed_history_does_not_replace_a_successful_check():
    with desktop_page() as (page, calls, diag):
        report = {'profile_key': 'beta', 'profiles': diag['profiles']['items'], 'summary': 'Приложение проверено',
                  'checks': [{'key': 'process', 'status': 'info', 'title': 'Запуск'},
                             {'key': 'login', 'status': 'warning', 'action': 'browser', 'blocking': True}]}
        page.route('**/api/checks/history**', lambda route: route.fulfill(status=500, json={'ok': False}))
        page.route('**/api/checks/run**', lambda route: route.fulfill(json={'ok': True, 'data': report}))
        page.select_option('#launch-profile', 'beta')
        page.click('[data-view="diagnostics"]')
        page.locator('#diagnostic-profile option[value="beta"]').wait_for(state='attached')
        assert page.input_value('#diagnostic-profile') == 'beta'
        with page.expect_response('**/api/checks/history**'):
            page.click('#diagnostic-run')
        page.locator('#diagnostic-history').get_by_text('Не удалось прочитать', exact=False).wait_for()
        assert page.inner_text('#diagnostic-summary') == 'Приложение проверено'
        assert page.locator('#diagnostic-copy').is_enabled()
        assert page.locator('[data-check-key]').first.get_attribute('data-check-key') == 'login'
        page.click('[data-check-action="browser"]')
        assert page.input_value('#bot-profile') == 'beta'
        assert not any(method == 'POST' and path == '/api/action' for method, path, _ in calls)


def test_archived_checks_never_replace_current_profiles_or_offer_stale_actions():
    with desktop_page() as (page, calls, _):
        archive = {'profile_key': 'beta', 'summary': 'Сохранённый результат',
                   'profiles': [{'key': 'deleted', 'label': 'Удалённый'}],
                   'checks': [{'key': 'text', 'status': 'warning', 'action': 'messages'}]}
        reports = [{'profile_key': 'alpha', 'summary': 'Другой профиль'}, *([archive] * 6)]
        page.route('**/api/checks/history**', lambda route: route.fulfill(json={'ok': True, 'data': reports}))
        page.select_option('#launch-profile', 'beta')
        page.click('#open-checks')
        page.locator('[data-check-action="messages"]').wait_for()
        page.click('#diagnostic-more')
        assert page.locator('[data-check-history]').count() == 6
        assert 'Другой профиль' not in page.inner_text('#diagnostic-history')
        page.locator('[data-check-history]').first.click()
        assert page.input_value('#diagnostic-profile') == 'beta'
        assert page.locator('#diagnostic-profile option[value="deleted"]').count() == 0
        assert page.locator('[data-check-action]').count() == 0
        assert page.locator('#diagnostic-current').is_visible()
        with page.expect_request('**/api/checks?profile_key=beta**'):
            page.keyboard.press('F5')
        page.locator('[data-check-action="messages"]').wait_for()
        assert page.locator('#diagnostic-current').is_hidden()
        assert not any(method == 'POST' for method, _, _ in calls)
