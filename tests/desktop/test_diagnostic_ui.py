"""Verify the displayed profile, archive and actions with synthetic reports."""

import pytest

from tests.support.desktop import desktop_page

pytestmark = pytest.mark.usefixtures('local_browser')


def test_removed_profile_drops_pending_preview_and_keeps_other_profiles_available():
    with desktop_page() as (page, calls, diag):
        page.set_default_timeout(3000)
        page.click('#open-checks')
        page.locator('[data-check-action="messages"]').wait_for()
        pending = []
        page.route('**/api/checks?profile_key=beta**', lambda route: pending.append(route))
        with page.expect_request('**/api/checks?profile_key=beta**'):
            page.select_option('#diagnostic-profile', 'beta')
        stale = {'profile_key': 'beta', 'profiles': list(diag['profiles']['items']), 'summary': 'Прежний результат'}
        diag['profiles']['items'].pop()
        page.evaluate('refresh({full:true})')
        with page.expect_request_finished(lambda r: r == pending[0].request):
            pending[0].fulfill(json={'ok': True, 'data': stale})
        page.evaluate('new Promise(done => requestAnimationFrame(done))')
        assert page.input_value('#diagnostic-profile') == ''
        assert 'недоступен' in page.inner_text('#diagnostic-summary')
        assert page.is_disabled('#diagnostic-copy')
        assert page.is_disabled('#diagnostic-run')
        assert page.is_disabled('#diagnostic-self-test')
        diag['profiles']['items'].append(stale['profiles'][-1])
        page.evaluate('refresh({full:true})')
        assert page.input_value('#diagnostic-profile') == 'beta'
        assert 'снова доступен' in page.inner_text('#diagnostic-summary')
        assert page.is_enabled('#diagnostic-run') and page.is_disabled('#diagnostic-copy')
        page.select_option('#diagnostic-profile', 'alpha')
        page.locator('[data-check-action="messages"]').wait_for()
        assert page.is_enabled('#diagnostic-run')
        assert page.is_enabled('#diagnostic-copy')
        assert not any(method == 'POST' for method, *_ in calls)


def test_checks_use_full_width_before_first_saved_report():
    with desktop_page() as (page, _, diag):
        page.set_viewport_size({'width': 1280, 'height': 820})
        report = {'profile_key': 'alpha', 'profiles': diag['profiles']['items'],
                  'checks': [{'key': 'login', 'title': 'Вход', 'status': 'ok', 'state': 'Подтверждён'}]}
        page.route('**/api/checks/history**', lambda r: r.fulfill(json={'ok': True, 'data': []}))
        page.route('**/api/checks?**', lambda r: r.fulfill(json={'ok': True, 'data': report}))
        page.click('#open-checks')
        page.locator('#diagnostic-history .history-empty').wait_for(timeout=3000)
        check = page.locator('.diagnostic-item summary').first
        check.wait_for(timeout=3000)
        assert page.locator('#diagnostic-checks').evaluate("""el =>
            el.offsetWidth === document.querySelector('.diagnostic-toolbar').offsetWidth""")
        assert check.evaluate("""el => getComputedStyle(el, '::before').backgroundImage.startsWith('url(')""")
        page.emulate_media(forced_colors='active')
        assert check.evaluate("""el => getComputedStyle(el, '::before').content.includes('✓')""")


def test_background_refresh_keeps_focus_on_unchanged_file_action():
    with desktop_page() as (page, _, diag):
        page.set_default_timeout(3000)
        diag['file_details'] = [{'path': 'demo.txt', 'status': 'OK'}]
        page.evaluate('refresh({full:true})')
        page.click('#open-checks')
        action = page.locator('#file-list [data-copy-path]')
        action.evaluate("button => { button.closest('details').open = true; button.focus(); }")
        page.evaluate('refresh({full:true})')
        assert action.evaluate('button => button === document.activeElement')


def test_recipient_diagnostic_opens_the_affected_panel():
    with desktop_page() as (page, calls, diag):
        page.set_default_timeout(3000)
        diag['profiles']['items'][1].update(enabled=False, supports_enabled=True)
        page.evaluate('refresh({full:true})')
        check = {'key': 'recipients', 'status': 'warning', 'blocking': True, 'action': 'profiles'}
        report = {'profile_key': 'beta', 'profiles': diag['profiles']['items'], 'checks': [check]}
        page.route('**/api/checks?**', lambda route: route.fulfill(json={'ok': True, 'data': report}))
        page.select_option('#launch-profile', 'beta')
        for reason, label, focus in [('profile_disabled', 'Открыть профиль', '[data-profile-select="beta"]'),
                                     ('', 'К адресатам', '#profile-targets')]:
            check['reason'] = reason
            page.click('[data-view="diagnostics"]')
            link = page.locator('[data-check-key="recipients"] button')
            assert link.inner_text() == label
            link.click()
            assert page.locator(focus).evaluate('el => document.activeElement === el')
        assert not any(method == 'POST' for method, *_ in calls)


def test_previous_attempt_is_visible_after_current_blockers_without_replaying_old_actions():
    with desktop_page() as (page, calls, diag):
        report = {'profile_key': 'alpha', 'profiles': diag['profiles']['items'],
                  'checks': [{'key': 'delivery', 'status': 'info', 'outcome': 'partial',
                              'action': 'logs', 'state': 'Отправлено не всё', 'details': 'TikTok принял: 1 из 2.',
                              'notification': 'Отчёты Telegram · доставлено 1 из 3.'},
                             {'key': 'queue', 'status': 'warning', 'state': 'Заявка устарела', 'details': 'Заявка устарела',
                              'action': 'profiles', 'blocking': True}]}
        page.route('**/api/checks?**', lambda route: route.fulfill(json={'ok': True, 'data': report}))
        page.click('#open-checks')
        attempt = page.locator('[data-check-key="delivery"]')
        attempt.wait_for(timeout=4000)
        assert page.locator('[data-check-group]').evaluate_all(
            'els => els.map(el => el.dataset.checkGroup)') == ['blocked', 'attempt']
        assert page.inner_text('#check-blockers') == '1'
        assert page.inner_text('[data-check-key="queue"]').count('Заявка устарела') == 1
        assert page.inner_text('#check-issues') == '0'
        assert '1 из 2' in attempt.inner_text() and '1 из 3' in attempt.inner_text()
        assert attempt.locator('[data-check-action="logs"]').is_visible()
        page.evaluate('report => renderAppChecks(report, true)', report)
        assert attempt.locator('button').count() == 0
        assert not any(method == 'POST' for method, *_ in calls)


def test_normal_pause_does_not_hide_real_warnings_or_linger_after_refresh():
    with desktop_page() as (page, _, diag):
        report = {'profile_key': 'alpha', 'profiles': diag['profiles']['items'], 'status': 'ok', 'kind': 'preview',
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
        assert page.inner_text('#check-passed') == '1'
        assert page.inner_text('#check-issues') == '0'
        settings = page.locator('[data-check-key="settings"] summary')
        settings.press('Space')
        report['checks'].append({'key': 'schedule', 'status': 'warning', 'state': 'Проверьте автоматику'})
        settings.press('F5')
        attention.wait_for()
        assert settings.evaluate('el => el.matches(":focus") && el.parentElement.open')
        assert pause.is_visible() and 'Проверьте автоматику' in attention.inner_text()
        assert page.inner_text('#check-issues') == '1'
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


@pytest.mark.parametrize(('theme', 'width'), [('dark', 1280), ('light', 420)])
def test_comparison_uses_only_previous_results_for_selected_profile(theme, width):
    with desktop_page() as (page, calls, diag):
        page.set_default_timeout(4000)
        page.evaluate('theme => applyTheme(theme)', theme)
        page.set_viewport_size({'width': width, 'height': 820})
        login = {'key': 'login', 'title': 'Вход в TikTok', 'status': 'ok', 'state': 'Вход проверен'}
        failed = {**login, 'status': 'error', 'state': 'Нужен вход', 'action': 'browser', 'blocking': True}
        old = {'profile_key': 'alpha', 'checked_at': 100, 'report_id': 'old', 'checks': [login]}
        previous = {**old, 'checked_at': 200, 'report_id': 'previous', 'self_test': {'ok': False},
                    'checks': [failed, {'key': 'queue', 'title': 'Очередь', 'status': 'error'},
                               {'key': 'runtime', 'status': 'ok', 'state': 'Готово'}]}
        beta = {**old, 'profile_key': 'beta', 'checked_at': 250, 'report_id': 'beta'}
        runtime = {'key': 'runtime', 'title': 'Установка', 'status': 'error', 'blocking': True,
                   'action': 'services', 'state': 'Не хватает компонентов'}
        report = {**old, 'checked_at': 300, 'report_id': 'latest', 'profiles': diag['profiles']['items'],
                  'checks': [login, runtime], 'self_test': {'ok': True}}
        history = [report, beta, previous, old]
        page.route('**/api/checks/history**', lambda r: r.fulfill(json={'ok': True, 'data': history}))
        page.route('**/api/checks?**', lambda r: r.fulfill(json={'ok': True, 'data': report}))
        page.click('#open-checks')
        box = page.locator('#diagnostic-comparison')
        box.locator('summary').click()
        assert box.inner_text().count('Устранено') == 2
        assert 'Нужен вход → Вход проверен' in box.inner_text()
        assert 'Самотест запуска' in box.inner_text() and 'Очередь' not in box.inner_text()
        assert 'только общие пункты' in box.inner_text()
        assert box.evaluate('el => el.scrollWidth <= el.clientWidth && el.getBoundingClientRect().right <= innerWidth')
        box.get_by_role('button', name='Что делать · Установка').click()
        assert page.evaluate('document.activeElement.dataset.checkKey') == 'runtime'
        page.click('[data-check-key="runtime"] button')
        assert page.evaluate('document.activeElement.id') == 'diagnostic-dependencies'
        page.locator('[data-check-history]').nth(1).click()
        box.locator('summary').click()
        assert 'Обнаружено' in box.inner_text() and 'Вход проверен → Нужен вход' in box.inner_text()
        assert box.locator('[data-check-help]').count() == 0
        assert page.locator('[data-check-action]').count() == 0
        page.locator('[data-check-history]').last.click()
        assert 'нет более ранней проверки' in box.inner_text()
        assert not any(method == 'POST' for method, *_ in calls)


def test_incomplete_check_or_profile_switch_cannot_claim_issue_is_fixed():
    with desktop_page() as (page, calls, diag):
        page.set_default_timeout(4000)
        previous = {'profile_key': 'alpha', 'checked_at': 100, 'checks': [
            {'key': 'login', 'status': 'error', 'state': '<b>Нужен вход</b>'}]}
        current = {'profile_key': 'alpha', 'profiles': diag['profiles']['items'], 'kind': 'preview',
                   'checked_at': 200, 'checks': [{'key': 'login', 'status': 'unknown', 'state': 'Нет данных'}]}
        page.route('**/api/checks/history**', lambda r: r.fulfill(json={'ok': True, 'data': [previous]}))
        page.route('**/api/checks?**', lambda r: r.fulfill(json={'ok': True, 'data': current}))
        page.click('#open-checks')
        box = page.locator('#diagnostic-comparison')
        box.locator('summary').click()
        assert 'Устранено' not in box.inner_text()
        assert '<b>Нужен вход</b>' in box.inner_text() and not box.locator('b').count()
        page.evaluate('report => renderAppChecks(report)', {**current, 'checks': []})
        assert 'Нет общих пунктов' in box.inner_text()
        current['profile_key'] = 'beta'
        page.select_option('#diagnostic-profile', 'beta')
        box.get_by_text('сохранить результат для сравнения', exact=False).wait_for()
        assert 'Нужен вход' not in box.inner_text()
        assert not any(method == 'POST' for method, *_ in calls)


@pytest.mark.parametrize(('theme', 'width'), [('light', 360), ('dark', 820)])
def test_unavailable_preview_and_history_recover_independently(theme, width):
    with desktop_page() as (page, calls, diag):
        page.set_default_timeout(4000)
        page.set_viewport_size({'width': width, 'height': 540})
        page.evaluate('theme => applyTheme(theme)', theme)
        report = {'profile_key': 'beta', 'profiles': diag['profiles']['items'],
                  'summary': 'Приложение проверено', 'kind': 'preview', 'checked_at': 2000, 'checks': []}
        history = []
        preview = []
        page.route('**/api/checks/history**', lambda route: history.append(route))
        page.route('**/api/checks?profile_key=beta**', lambda route: preview.append(route))
        page.select_option('#launch-profile', 'beta')
        with page.expect_request('**/api/checks/history**'), page.expect_request('**/api/checks?profile_key=beta**'):
            page.click('[data-view="diagnostics"]')
        assert 'Загружаем' in page.inner_text('#diagnostic-history')
        assert page.is_disabled('#diagnostic-copy')
        history[0].abort('connectionreset')
        preview[0].abort('connectionreset')
        page.locator('#diagnostic-retry-history').wait_for()
        page.locator('#diagnostic-current').wait_for()
        assert 'доступны' not in page.inner_text('#diagnostic-meta')
        assert 'скопировать' not in page.inner_text('#diagnostic-history')
        assert 'связи' in page.inner_text('#diagnostic-summary')
        assert 'Повторить' in page.inner_text('#diagnostic-current')
        with page.expect_request('**/api/checks?profile_key=beta**'):
            page.click('#diagnostic-current')
        preview[1].fulfill(json={'ok': True, 'data': report})
        page.locator('#diagnostic-copy:enabled').wait_for()
        assert page.input_value('#diagnostic-profile') == 'beta'
        assert page.is_hidden('#diagnostic-comparison')
        assert len(history) == 1
        with page.expect_request('**/api/checks/history**'):
            page.focus('#diagnostic-retry-history')
            page.keyboard.press('Enter')
        assert 'Загружаем' in page.inner_text('#diagnostic-history')
        assert page.is_enabled('#diagnostic-copy')
        assert page.inner_text('#diagnostic-summary') == report['summary']
        archive = [dict(report, checked_at=1000, summary='Проверка beta')]
        history[1].fulfill(json={'ok': True, 'data': archive})
        page.locator('[data-check-history]').wait_for()
        assert page.is_hidden('#diagnostic-retry-history')
        assert page.locator('[data-check-history]').evaluate('el => el === document.activeElement')
        assert page.is_visible('#diagnostic-comparison')
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        page.click('[data-check-history]')
        assert 'Вернуться' in page.inner_text('#diagnostic-current')
        assert len(preview) == len(history) == 2
        assert not any(method == 'POST' for method, _, _ in calls)
