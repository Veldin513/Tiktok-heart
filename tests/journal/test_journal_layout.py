"""Check the keyboard and layout of both journal views with synthetic Chromium responses."""
import pytest


def test_keyboard_retry_keeps_focus_on_failure_and_returns_to_tab_on_success(desktop):
    page = desktop
    action = 'fail'

    def serve(route):
        if action == 'move':
            page.focus('#feed-search')
        if action == 'success':
            route.fulfill(json={'ok': True, 'data': {'entries': []}})
        else:
            route.abort('connectionreset')

    page.route('**/api/journal-feed?*', serve)
    page.evaluate('activateView("logs")')
    retry = page.locator('#journal-retry')
    retry.wait_for()
    retry.focus()
    for action in ['fail', 'move', 'success']:
        with page.expect_request('**/api/journal-feed?*'):
            page.keyboard.press('Enter')
        page.wait_for_function('!document.querySelector("#journal-retry").disabled')
        target = {'fail': '#journal-retry', 'move': '#feed-search', 'success': '#tab-feed'}[action]
        assert page.evaluate('selector => document.activeElement.matches(selector)', target)
        if action == 'move':
            retry.focus()


def test_immediate_retry_success_moves_focus_from_hidden_button_to_feed(desktop):
    page = desktop
    page.route('**/api/journal-feed?*', lambda route: route.abort('connectionreset'))
    page.evaluate('activateView("logs")')
    page.locator('#journal-retry').wait_for()
    page.evaluate("""() => {
        const original = window.fetch;
        window.fetch = async (url, opts) => url.startsWith('/api/journal-feed?')
            ? new Response(JSON.stringify({ok:true, data:{entries:[]}})) : original(url, opts);
        const button = document.querySelector('#journal-retry');
        button.focus();
        button.click();
    }""")
    page.wait_for_function('!document.querySelector("#journal-retry").disabled')
    assert page.locator('#log-live').is_hidden()
    assert page.evaluate('document.activeElement.id') == 'tab-feed'


def test_zoom_during_history_read_and_raw_toggle_keeps_the_same_event(desktop):
    page = desktop
    pending = []

    def batch(start):
        lines = [{'text': f'20.12.2026 10:11:12 [INFO] #dec0de01 · Строка {i}', 'kind': 'info',
                  'raw_index': j} for j, i in enumerate(range(start, start + 80))]
        return {'ok': True, 'data': {'name': 'worker_stdout', 'filter': 'all', 'profile_key': 'alpha',
                'older': 'older' if start else '', 'lines': lines, 'raw_lines': [
                    {'text': f'raw {i}'} for i in range(start, start + 80)]}}

    page.route('**/api/logs?*', lambda route: route.fulfill(json=batch(80)))
    page.route('**/api/logs?*before=*', lambda route: pending.append(route))
    page.evaluate('activateView("logs", "worker_stdout")')
    box = page.locator('#logs')
    page.wait_for_function('document.querySelector("#logs").childElementCount === 80')
    with page.expect_request('**/api/logs?*before=*'):
        box.press('Home')
    page.wait_for_function('document.querySelector("#logs").scrollTop === 0')
    page.set_viewport_size({'width': 1050, 'height': 820})
    page.evaluate('document.documentElement.style.zoom = 1.25')
    page.evaluate('new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')
    anchor = box.get_by_text('Строка 80', exact=True).locator('..').locator('time')
    offset = 'el => el.getBoundingClientRect().top - el.closest("#logs").getBoundingClientRect().top'
    before = anchor.evaluate(offset)
    pending.pop().fulfill(json=batch(0))
    page.wait_for_function('document.querySelector("#logs").childElementCount === 160')
    assert abs(anchor.evaluate(offset) - before) < 2
    assert box.evaluate('el => document.activeElement === el')
    box.evaluate('el => el.children[60].scrollIntoView({block:"start"})')
    before = box.locator('.log-line').nth(60).evaluate(offset)
    page.locator('#log-raw').press('Enter')
    assert abs(box.get_by_text('raw 60', exact=True).evaluate(offset) - before) < 2
    page.keyboard.press('Enter')
    assert abs(box.locator('.log-line').nth(60).evaluate(offset) - before) < 2


@pytest.mark.parametrize(('tab', 'last_filter', 'listing'), [
    ('runs', '#runs-target', '#run-list'),
    ('feed', '#feed-search', '#feed-list'),
])
def test_long_run_details_remain_readable_and_focused(desktop, tab, last_filter, listing):
    page = desktop
    reason = 'Не удалось подтвердить отправку. ' + 'ДлиннаяОшибка' * 16
    run = {
        'run_id': 'example', 'at': 1794000000, 'duration': 42, 'reason': reason, 'total': 1,
        'outcome': {'code': 'failed', 'kind': 'bad', 'label': 'Ошибка отправки', 'confirmed_count': 0},
        'targets': [{'name': 'Получатель' * 4, 'label': 'Нет подтверждения. ' * 6}],
        'steps': [{'at': 1794000000, 'label': 'Проверка', 'target': 'Получатель', 'elapsed_ms': 1000}],
    }
    page.route('**/api/run-activity?*', lambda route: route.fulfill(json={'ok': True, 'data': {
        'profile_key': 'alpha', 'runs': [run],
    }}))
    page.route('**/api/journal-feed?*', lambda route: route.fulfill(json={'ok': True, 'data': {
        'entries': [{'profile_key': 'alpha', 'at': run['at'], 'run': run}],
    }}))
    page.keyboard.press('Control+l')
    page.click('#tab-' + tab)
    row = page.locator(listing + ' summary')
    body = page.locator(listing + ' .run-body')
    row.wait_for()
    for width in (360, 790, 1280):
        page.set_viewport_size({'width': width, 'height': 750})
        for theme in ('light', 'dark'):
            page.evaluate('theme => applyTheme(theme)', theme)
            page.focus(last_filter)
            page.keyboard.press('Tab')
            assert row.evaluate('el => el.matches(":focus-visible")')
            if tab == 'feed':
                assert row.locator('.feed-title + small').evaluate('el => el.clientHeight < el.scrollHeight')
            page.keyboard.press('Enter')
            assert body.is_visible() and reason in body.inner_text()
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), (width, theme)
            assert body.evaluate('el => el.scrollWidth <= el.clientWidth')
            assert body.locator('.run-target').evaluate("""el =>
                el.lastElementChild.getBoundingClientRect().top >= el.firstElementChild.getBoundingClientRect().bottom
            """)
            run['duration'] += 1
            page.evaluate('loadLogs()')
            assert f"{run['duration']} с" in body.inner_text()
            assert row.evaluate('el => el.matches(":focus-visible")')
            page.keyboard.press('Space')
            assert body.is_hidden()


@pytest.mark.parametrize('tab', ['feed', 'runs'])
def test_new_runs_keep_open_row_in_place(desktop, tab):
    page = desktop
    runs = [{'run_id': str(i), 'at': 1794000000 - i, 'duration': 42, 'total': 1,
             'outcome': {'code': 'failed', 'kind': 'bad', 'label': 'Ошибка отправки', 'confirmed_count': 0}}
            for i in range(32)]
    page.route('**/api/run-activity?*', lambda r: r.fulfill(json={'ok': True, 'data': {
        'profile_key': 'alpha', 'runs': runs}}))
    page.route('**/api/journal-feed?*', lambda r: r.fulfill(json={'ok': True, 'data': {
        'entries': [{'profile_key': 'alpha', 'at': run['at'], 'run': run} for run in runs]}}))
    page.evaluate('tab => activateView("logs", tab === "runs" ? "runs" : null)', tab)
    row = page.locator('#view-logs article:visible details summary').nth(15)
    row.press('Space')
    row.evaluate('el => el.scrollIntoView({block:"center", behavior:"instant"})')
    top = row.bounding_box()['y']
    runs[:0] = [dict(runs[0], run_id=f'new-{i}') for i in range(6)]
    page.evaluate('loadLogs()')
    focused = page.locator('#view-logs details[open] summary:focus')
    assert abs(focused.bounding_box()['y'] - top) < 2


def test_reset_global_feed_works_offline_without_rereading_or_exposing_other_profiles(desktop):
    page = desktop
    reads = []

    def serve(route):
        reads.append(route.request.url)
        if len(reads) == 1:
            route.fulfill(json={'ok': True, 'data': {'entries': [
                {'message': 'Тест', 'kind': 'success'}, {'message': 'Ошибка', 'kind': 'error'}]}})
        elif 'profile_key=alpha' in reads[-1]:
            route.fulfill(json={'ok': True, 'data': {'entries': [{'profile_key': 'alpha', 'message': 'Профиль'}]}})
        else:
            route.abort('connectionreset')

    page.route('**/api/journal-feed?*', serve)
    page.evaluate('activateView("logs")')
    titles = page.locator('#feed-list .feed-title')
    titles.first.wait_for()
    page.select_option('#feed-filter', 'problem')
    page.fill('#feed-search', 'ошибка')
    page.evaluate('loadLogs()')
    assert titles.all_text_contents() == ['Ошибка'] and page.is_visible('#log-live')
    page.click('#feed-reset')
    assert titles.all_text_contents() == ['Тест', 'Ошибка']
    assert len(reads) == 2 and page.is_visible('#log-live') and page.is_hidden('#feed-reset')
    page.select_option('#feed-profile', 'alpha')
    page.locator('#feed-list').get_by_text('Профиль', exact=True).wait_for()
    page.click('#feed-reset')
    page.locator('#feed-list').get_by_text('Не удалось открыть ленту').wait_for()
    assert not titles.count() and len(reads) == 4 and 'profile_key=alpha' not in reads[-1]


def test_search_includes_recipient_of_interrupted_step_without_result(desktop):
    page = desktop
    step = {'label': 'Открываем чат', 'target': 'Тестовый адресат', 'interrupted': True}
    run = {'run_id': 'example', 'at': 1794000000, 'targets': [], 'steps': [step, step],
           'outcome': {'code': 'failed', 'kind': 'bad', 'label': 'Сбой'}}
    page.route('**/api/run-activity?*', lambda r: r.fulfill(json={'ok': True, 'data': {
        'profile_key': 'alpha', 'runs': [run]}}))
    page.route('**/api/journal-feed?*', lambda r: r.fulfill(json={'ok': True, 'data': {
        'entries': [{'profile_key': 'alpha', 'at': run['at'], 'run': run}]}}))
    page.set_viewport_size({'width': 380, 'height': 720})
    page.evaluate('activateView("logs")')
    page.locator('#feed-list summary').wait_for()
    for query in ('тестовый адресат', 'этап прерван'):
        page.fill('#feed-search', query)
        assert page.locator('#feed-list summary mark').all_text_contents() == [
            'Тестовый адресат' if query.startswith('тест') else query]
    page.click('#tab-runs')
    page.locator('#run-list summary').wait_for()
    page.fill('#runs-target', 'тестовый адресат')
    assert page.locator('#run-list summary mark').all_text_contents() == ['Тестовый адресат']
    page.click('#run-list summary')
    assert page.locator('#run-list .run-steps mark').count() == 2
    assert page.locator('#run-list .run-target').count() == 0
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')


@pytest.mark.parametrize('tab', ['feed', 'runs'])
def test_scroll_without_focus_keeps_visible_record_on_refresh(desktop, tab):
    page = desktop
    rows = [{'run_id': str(i), 'at': 1794000000 - i, 'message': f'Запись {i}',
             'outcome': {'code': 'accepted', 'kind': 'ok', 'label': f'Запись {i}'}} for i in range(50)]
    page.route('**/api/run-activity?*', lambda r: r.fulfill(json={'ok': True, 'data': {
        'profile_key': 'alpha', 'runs': rows}}))
    page.route('**/api/journal-feed?*', lambda r: r.fulfill(json={'ok': True, 'data': {
        'entries': [{'at': row['at'], 'message': row['message']} for row in rows]}}))
    page.evaluate('tab => activateView("logs", tab === "runs" ? "runs" : null)', tab)
    row = page.get_by_text('Запись 25', exact=True)
    row.evaluate('el => el.scrollIntoView({block:"center", behavior:"instant"})')
    top = row.bounding_box()['y']
    rows[:0] = [dict(rows[0], run_id=f'extra-{i}', at=1794000001 + i) for i in range(5)]
    page.evaluate('loadLogs()')
    assert abs(row.bounding_box()['y'] - top) < 2
    assert not page.locator('#view-logs details :focus').count()
