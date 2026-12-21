"""Navigation, visibility and live updates with temporary profiles only."""
from datetime import datetime
from urllib.parse import parse_qs, urlparse

import pytest
from test_journal_feed import history, write
from test_journal_ui import journal, window  # noqa: F401

from yara_app.journal_feed import journal_feed


def test_update_recovery_and_setup_results_match_feed_and_event_filters(journal, window):  # noqa: F811
    app, read = journal
    page, _, _ = window
    files = app.log_files()
    write(files['launcher_log'],
          '18.12.2026 10:00:01 [INFO] Прерванное обновление отменено. Восстановлена версия 2.3.0.',
          '18.12.2026 10:00:02 [INFO] Обновление сохранилось не полностью. Восстановлена версия 2.3.0.',
          '18.12.2026 10:00:03 [INFO] Обновление завершено. Установлена версия 2.4.0.',
          '18.12.2026 10:00:04 [INFO] Откат завершён. Восстановлена версия 2.3.0.',
          '18.12.2026 10:00:05 [ERROR] Запуск остановлен. Не найдена копия для восстановления.')
    write(files['installation'],
          '2026-12-18 10:00:00 [ERROR] Не удалось подготовить Chromium.',
          '2026-12-18 10:00:01 [SUCCESS] Установка завершена. Следующий запуск — через start_app.vbs.')
    page.route('**/api/journal-feed?*', lambda r: r.fulfill(json={'ok': True, 'data': journal_feed(app)}))
    page.route('**/api/logs?*', lambda r: r.fulfill(json={'ok': True, 'data': read(urlparse(r.request.url).query)}))
    page.evaluate('state.autoRefresh = false; applyUiMode("advanced"); activateView("logs")')
    page.locator('#feed-list .feed-title').first.wait_for()
    page.select_option('#feed-filter', 'app')
    assert page.locator('#feed-list .feed-title').count() == 7
    page.select_option('#feed-filter', 'problem')
    problems = page.locator('#feed-list .feed-title').all_text_contents()
    assert len(problems) == 4 and any('отменено' in text for text in problems)
    page.click('#tab-events')
    page.select_option('#log-source', 'launcher_log')
    page.locator('#logs .log-message').first.wait_for()
    page.select_option('#log-filter', 'warnings')
    assert page.locator('#logs .log-message').all_text_contents() == problems[1:3]
    page.select_option('#log-filter', 'success')
    successes = page.locator('#logs .log-message').all_text_contents()
    assert len(successes) == 2 and 'Откат завершён' in successes[0] and 'Обновление завершено' in successes[1]


@pytest.mark.parametrize(('theme', 'width'), [('dark', 1280), ('light', 820), ('dark', 420)])
def test_feed_opens_steps_filters_and_keeps_profiles_separate(journal, window, theme, width):  # noqa: F811
    app, _ = journal
    page, _, _ = window
    now = datetime(2026, 12, 12, 12, 30).timestamp()
    for key in ('alpha', 'beta'):
        history(app, key,
                {'event': 'run_started', 'timestamp': now - 7, 'total_targets': 1},
                {'event': 'phase_timing', 'timestamp': now - 6, 'phase': 'internet_check',
                 'elapsed_ms': 4, 'ok': True, 'error': 'hidden-trace'},
                {'event': 'phase_timing', 'timestamp': now - 5, 'phase': 'target_open_chat', 'method': 'list',
                 'target': 'Example', 'elapsed_ms': 752, 'ok': True},
                {'event': 'target_result', 'target': 'Example', 'timestamp': now - 3,
                 'message': 'never-shown', 'confirmation': 'server_ack', 'success': True},
                {'event': 'run_finished', 'timestamp': now - int(key == 'beta'), 'success_count': 1, 'confirmed_count': 1})
    files = app.log_files('alpha')
    write(files['launcher_log'], '12.12.2026 12:31:17 [INFO] Сохранены настройки расписания')
    write(files['worker_queue'], '12.12.2026 12:29:30 [WARNING] Запуск отложен до завершения входа')
    write(files['auth_debug'], '12.12.2026 12:28:10 [INFO] Вход подтверждён')
    write(files['installation'], '2026-12-11 20:59:31 [INFO] Установка завершена')

    def feed(route):
        params = parse_qs(urlparse(route.request.url).query)
        key = params.get('profile_key', [''])[0]
        route.fulfill(json={'ok': True, 'data': journal_feed(app, key)})

    page.route('**/api/journal-feed?*', feed)
    page.set_viewport_size({'width': width, 'height': 820})
    page.evaluate('theme => { state.autoRefresh = false; applyTheme(theme); applyUiMode("advanced"); }', theme)
    page.keyboard.press('Control+8')
    page.locator('#feed-list details').first.wait_for()
    assert page.get_attribute('#tab-feed', 'aria-pressed') == 'true'
    assert page.locator('#feed-list .feed-day').count() == 2
    assert 'hidden-trace' not in page.content() and 'never-shown' not in page.content()
    page.locator('#feed-list summary').first.click()
    assert 'Переход в чат из списка' in page.inner_text('#feed-list details[open]')
    assert '752 мс' in page.inner_text('#feed-list details[open]')
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    assert page.eval_on_selector('#feed-list', 'el => el.scrollWidth <= el.clientWidth')
    page.click('#refresh-button')
    page.wait_for_function('document.querySelectorAll("#feed-list details[open]").length === 1')
    page.fill('#feed-search', 'example')
    assert page.locator('#feed-list details').count() == 2
    assert not page.locator('#feed-list .feed-row').count()
    page.fill('#feed-search', '')
    page.select_option('#feed-filter', 'problem')
    assert page.locator('#feed-list .feed-title').all_text_contents() == ['Запуск отложен до завершения входа']
    page.select_option('#feed-filter', '')
    page.select_option('#feed-profile', 'beta')
    page.wait_for_function('document.querySelectorAll("#feed-list details").length === 1')
    assert 'alpha' not in page.inner_text('#feed-list')
    assert 'beta' in page.inner_text('#feed-list')
    assert page.locator('#feed-list details[open]').count() == 0
    page.click('#tab-events')
    assert page.input_value('#log-profile') == 'beta'


def test_scoped_feed_and_runs_follow_profile_changes_with_equal_run_ids(journal, window):  # noqa: F811
    from yara_app.run_activity import profile_activity

    app, _ = journal
    page, _, _ = window
    for key in ('alpha', 'beta'):
        history(app, key,
                {'event': 'target_result', 'target': key + ' recipient', 'timestamp': 100, 'success': False},
                {'event': 'run_finished', 'timestamp': 100, 'status': 'failed'})

    def serve(route):
        url = urlparse(route.request.url)
        key = parse_qs(url.query).get('profile_key', [''])[0]
        data = journal_feed(app, key) if url.path.endswith('journal-feed') else profile_activity(app, key)
        route.fulfill(json={'ok': True, 'data': data})

    page.route('**/api/journal-feed?*', serve)
    page.route('**/api/run-activity?*', serve)
    page.evaluate('state.autoRefresh = false; applyUiMode("advanced"); activateView("logs")')
    page.wait_for_function('document.querySelectorAll("#feed-list details").length === 2')
    page.select_option('#feed-profile', 'alpha')
    page.wait_for_function('document.querySelectorAll("#feed-list details").length === 1')
    page.click('#feed-list summary')
    assert 'alpha recipient' in page.inner_text('#feed-list')
    pending = []
    page.route('**/api/journal-feed?*', lambda route: pending.append(route), times=1)
    with page.expect_request('**/api/journal-feed?*'):
        page.evaluate('() => { window.lateFeed = loadLogs(); }')
    page.click('#tab-runs')
    page.locator('#run-list details').wait_for()
    page.select_option('#runs-profile', 'beta')
    page.click('#run-list summary')
    assert 'beta recipient' in page.inner_text('#run-list')
    page.fill('#runs-target', 'beta recipient')
    page.click('#tab-feed')
    page.locator('#feed-list details').wait_for()
    late = pending.pop()
    assert 'profile_key=alpha' in late.request.url
    serve(late)
    page.evaluate('window.lateFeed')
    assert page.input_value('#feed-profile') == 'beta'
    assert not page.locator('#feed-list details[open]').count()
    assert 'alpha' not in page.inner_text('#feed-list')
    page.select_option('#feed-profile', 'alpha')
    page.click('#tab-runs')
    assert page.input_value('#runs-profile') == 'alpha'
    assert not page.input_value('#runs-target')
    page.click('#run-list summary')
    assert 'alpha recipient' in page.inner_text('#run-list')


def test_selected_text_source_follows_new_output_until_view_hidden(journal, window):  # noqa: F811
    app, read = journal
    page, _, _ = window
    file = write(app.log_files('alpha')['log'], '12.12.2026 12:10:01 [INFO] Начало')
    watches = []

    def watch(route):
        query = parse_qs(urlparse(route.request.url).query)
        watches.append(query)
        if len(watches) == 1:
            with file.open('a', encoding='utf8') as stream:
                stream.write('12.12.2026 12:10:02 [INFO] Готово\n')
            route.fulfill(json={'ok': True, 'data': {'supported': True, 'changed': True}})
        else:
            route.fulfill(json={'ok': True, 'data': {'supported': False, 'changed': False}})

    page.route('**/api/logs?*', lambda r: r.fulfill(json={'ok': True, 'data': read(urlparse(r.request.url).query)}))
    page.route('**/api/log-watch?*', watch)
    page.keyboard.press('Control+l')
    page.locator('#logs').get_by_text('Готово', exact=False).wait_for()
    assert watches[0]['name'] == ['log'] and watches[0]['profile_key'] == ['alpha']
    assert watches[0]['revision']
    page.click('#tab-feed')
    assert page.is_hidden('#log-live')
    page.evaluate('state.autoRefresh = false')
    count = len(watches)
    page.click('#tab-events')
    page.evaluate('loadLogs()')
    assert len(watches) == count


@pytest.mark.parametrize(('tab', 'source', 'endpoint', 'width', 'theme'), [
    ('feed', None, 'journal-feed', 420, 'dark'),
    ('runs', 'runs', 'run-activity', 820, 'light'),
    ('events', 'log', 'logs', 1280, 'dark'),
])
def test_journal_preserves_position_only_during_transport_failure(window, tab, source, endpoint, width, theme):  # noqa: F811
    page, _, _ = window
    page.set_viewport_size({'width': width, 'height': 820})
    page.evaluate('t=>{applyTheme(t);state.autoRefresh=false;applyUiMode("advanced")}', theme)
    run = {'run_id': 'example', 'at': 1794000000, 'total': 1, 'targets': [],
           'outcome': {'code': 'skipped', 'label': 'Пропущено', 'kind': 'info'}}
    rows = [{'kind': 'info', 'text': f'20.12.2026 10:11:12 [INFO] Строка {i}'} for i in range(120)]
    data = {'feed': {'entries': [{'profile_key': 'alpha', 'at': run['at'], 'run': run}]},
            'runs': {'profile_key': 'alpha', 'runs': [run]},
            'events': {'name': 'log', 'filter': 'all', 'profile_key': 'alpha', 'lines': rows}}[tab]
    status = 200

    def serve(route):
        if not status:
            return route.abort('connectionreset')
        if status != 200:
            return route.fulfill(status=status, json={'ok': False, 'error': 'Доступ закрыт.'})
        route.fulfill(json={'ok': True, 'data': data})

    page.route('**/api/' + endpoint + '?*', serve)
    page.evaluate('s=>activateView("logs",s)', source)
    selector = {'events': '#logs .log-line', 'runs': '#run-list details', 'feed': '#feed-list details'}[tab]
    first = page.locator(selector).first
    first.wait_for()
    if tab == 'events':
        page.eval_on_selector('#logs', 'box=>box.scrollTop=650')
    else:
        first.locator('summary').click()
    first.evaluate('row=>window.selectedRow=row')
    status = 0
    page.evaluate('loadLogs()')
    assert page.evaluate('window.selectedRow.isConnected')
    assert page.is_visible('#journal-retry') and 'Нет связи. Данные на' in page.inner_text('#log-live')
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth+1')
    status = 200
    page.click('#journal-retry')
    page.wait_for_selector('#journal-retry', state='hidden')
    assert first.evaluate('row=>row===window.selectedRow')
    if tab == 'events':
        assert page.eval_on_selector('#logs', 'box=>box.scrollTop') == 650
    else:
        assert first.evaluate('row=>row.open')
    status = 403
    page.evaluate('loadLogs()')
    assert not page.locator(selector).count()
    assert 'Доступ закрыт' in page.inner_text('#view-logs')
