"""Verify the displayed profile, archive and actions with synthetic reports."""

import pytest
from test_desktop_profile_flow import WEB, desktop_page

pytestmark = pytest.mark.skipif(not (WEB.parents[1] / '.playwright-browsers').exists(), reason='local Chromium not installed')


@pytest.fixture(autouse=True)
def local_browser(monkeypatch):
    monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(WEB.parents[1] / '.playwright-browsers'))


def test_previous_attempt_is_visible_after_current_blockers_without_replaying_old_actions():
    with desktop_page() as (page, calls, diag):
        report = {'profile_key': 'alpha', 'profiles': diag['profiles']['items'],
                  'checks': [{'key': 'delivery', 'status': 'info', 'outcome': 'partial',
                              'action': 'logs', 'state': 'Отправлено не всё', 'details': 'TikTok принял: 1 из 2.',
                              'notification': 'Отчёты Telegram · доставлено 1 из 3.'},
                             {'key': 'queue', 'status': 'warning', 'state': 'Заявка устарела',
                              'action': 'profiles', 'blocking': True}]}
        page.route('**/api/checks?**', lambda route: route.fulfill(json={'ok': True, 'data': report}))
        page.click('#open-checks')
        attempt = page.locator('[data-check-key="delivery"]')
        attempt.wait_for(timeout=4000)
        assert page.locator('[data-check-group]').evaluate_all(
            'els => els.map(el => el.dataset.checkGroup)') == ['blocked', 'attempt']
        assert '1 из 2' in attempt.inner_text() and '1 из 3' in attempt.inner_text()
        assert attempt.locator('[data-check-action="logs"]').is_visible()
        page.evaluate('report => renderAppChecks(report, true)', report)
        assert attempt.locator('button').count() == 0
        assert not any(method == 'POST' for method, *_ in calls)


def test_normal_pause_does_not_hide_real_warnings_or_linger_after_refresh():
    with desktop_page() as (page, _, diag):
        report = {'profile_key': 'alpha', 'profiles': diag['profiles']['items'], 'status': 'ok',
                  'checks': [{'key': 'timing', 'reason': 'cooldown', 'status': 'info',
                              'next_send_at_text': '13.12.2026 02:06'},
                             {'key': 'settings', 'status': 'ok', 'state': 'Настройки прочитаны'}]}
        page.route('**/api/checks?**', lambda route: route.fulfill(json={'ok': True, 'data': report}))
        page.click('#open-checks')
        pause = page.locator('#diagnostic-timing')
        pause.wait_for(timeout=4000)
        assert '02:06' in pause.inner_text()
        assert not page.locator('[data-check-key="timing"]').count()
        attention = page.locator('[data-check-group="attention"]')
        assert not attention.count()
        report['checks'].append({'key': 'schedule', 'status': 'warning', 'state': 'Проверьте автоматику'})
        page.evaluate('report => renderAppChecks(report)', report)
        assert pause.is_visible() and 'Проверьте автоматику' in attention.inner_text()
        report['checks'].pop(0)
        report.update(summary='Самотест запуска не пройден. Истекло время ожидания.',
                      self_test={'ok': False, 'details': 'Истекло время ожидания.'})
        page.evaluate('report => renderAppChecks(report)', report)
        assert pause.is_hidden()
        assert page.inner_text('.diagnostic-toolbar').count('Истекло время ожидания.') == 1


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


def test_opening_archive_during_slow_profile_preview_keeps_the_selected_profile():
    with desktop_page() as (page, calls, _):
        page.set_default_timeout(4000)
        history = [{'profile_key': 'beta', 'summary': 'Архив beta', 'checks': []}]
        page.route('**/api/checks/history**', lambda r: r.fulfill(json={'ok': True, 'data': history}))
        page.click('#open-checks')
        page.locator('[data-check-action="messages"]').wait_for()
        assert page.input_value('#diagnostic-profile') == 'alpha'
        page.click('[data-view="overview"]')
        page.select_option('#launch-profile', 'beta')
        pending = []
        page.route('**/api/checks?profile_key=beta**', lambda r: pending.append(r))
        with page.expect_request('**/api/checks?profile_key=beta**'):
            page.click('#open-checks')
        page.click('[data-check-history]')
        try:
            assert page.input_value('#diagnostic-profile') == 'beta'
            assert page.locator('#diagnostic-current').is_visible()
        finally:
            pending[0].fulfill(json={'ok': True, 'data': {'profile_key': 'beta', 'summary': 'Новый отчёт'}})
        page.wait_for_load_state('networkidle')
        assert 'Архив beta' in page.inner_text('#diagnostic-summary')
        assert not any(method == 'POST' for method, _, _ in calls)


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
        assert page.locator('[data-check-history][aria-current=true]').count() == 1
        assert page.input_value('#diagnostic-profile') == 'beta'
        assert page.locator('#diagnostic-profile option[value="deleted"]').count() == 0
        assert page.locator('[data-check-action]').count() == 0
        assert page.locator('#diagnostic-current').is_visible()
        with page.expect_request('**/api/checks?profile_key=beta**'):
            page.keyboard.press('F5')
        page.locator('[data-check-action="messages"]').wait_for()
        assert page.locator('#diagnostic-current').is_hidden()
        assert page.locator('[data-check-history][aria-current=true]').count() == 0
        assert not any(method == 'POST' for method, _, _ in calls)
