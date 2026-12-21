"""Check the keyboard and layout of both journal views with synthetic Chromium responses."""
import pytest
from test_activity_ui import desktop  # noqa: F401


def test_keyboard_retry_keeps_focus_on_failure_and_returns_to_tab_on_success(desktop):  # noqa: F811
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
    page.evaluate('applyUiMode("advanced"); activateView("logs")')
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


def test_immediate_retry_success_moves_focus_from_hidden_button_to_feed(desktop):  # noqa: F811
    page = desktop
    page.route('**/api/journal-feed?*', lambda route: route.abort('connectionreset'))
    page.evaluate('applyUiMode("advanced"); activateView("logs")')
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


def test_zoom_during_history_read_and_raw_toggle_keeps_the_same_event(desktop):  # noqa: F811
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
    page.evaluate('applyUiMode("advanced"); activateView("logs", "worker_stdout")')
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
def test_long_run_details_remain_readable_and_focused(desktop, tab, last_filter, listing):  # noqa: F811
    page = desktop
    reason = 'Не удалось подтвердить отправку. ' + 'ДлиннаяОшибка' * 16
    run = {
        'run_id': 'example', 'at': 1794000000, 'duration': 42, 'reason': reason, 'total': 1,
        'outcome': {'code': 'failed', 'kind': 'bad', 'label': 'Ошибка отправки', 'confirmed_count': 0},
        'targets': [{'name': 'Получатель' * 4, 'label': 'Нет подтверждения'}],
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
    for width in (360, 1280):
        page.set_viewport_size({'width': width, 'height': 750})
        for theme in ('light', 'dark'):
            page.evaluate('theme => applyTheme(theme)', theme)
            page.focus(last_filter)
            page.keyboard.press('Tab')
            assert row.evaluate('el => el.matches(":focus-visible")')
            if tab == 'feed' and width == 360:
                assert row.locator('.feed-title + small').evaluate('el => el.clientHeight < el.scrollHeight')
            page.keyboard.press('Enter')
            assert body.is_visible() and reason in body.inner_text()
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), (width, theme)
            assert body.evaluate('el => el.scrollWidth <= el.clientWidth')
            if width == 360:
                assert body.locator('.run-target').evaluate("""el =>
                    el.lastElementChild.getBoundingClientRect().top >= el.firstElementChild.getBoundingClientRect().bottom
                """)
            run['duration'] += 1
            page.evaluate('loadLogs()')
            assert f"{run['duration']} с" in body.inner_text()
            assert row.evaluate('el => el.matches(":focus-visible")')
            page.keyboard.press('Space')
            assert body.is_hidden()
