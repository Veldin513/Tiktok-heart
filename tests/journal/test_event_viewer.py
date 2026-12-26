"""Event viewer behaviour using disposable logs and a simulated clipboard."""
from urllib.parse import urlparse

import pytest


@pytest.fixture
def viewer(journal, window):
    app, read = journal
    page, _, _ = window
    page.evaluate("""() => {
        Object.defineProperty(navigator, 'clipboard', {value: {writeText: async text => window.saved = text}});
    }""")
    requests = []

    def data(route):
        query = urlparse(route.request.url).query
        requests.append(query)
        route.fulfill(json={'ok': True, 'data': read(query)})

    page.route('**/api/logs?*', data)
    page.route('**/api/log-watch?*', lambda r: r.fulfill(json={'ok': True, 'data': {'supported': False}}))
    return page, app.log_files('alpha'), requests


def test_pausing_display_does_not_stop_writes_and_copy_uses_redacted_visible_lines(viewer):
    page, files, requests = viewer
    file = files['log']
    file.write_text('18.12.2026 10:23:15 [INFO] Вход sessionid=hidden-test-marker\n', encoding='utf8')
    page.evaluate('activateView("logs", "log")')
    page.locator('#logs .log-message').wait_for()
    page.click('#log-pause')
    count = len(requests)
    with file.open('a', encoding='utf8') as stream:
        stream.write('18.12.2026 10:24:11 [ERROR] Чат недоступен\n')
    page.evaluate('refresh({silent:true})')
    assert len(requests) == count
    assert 'паузе' in page.inner_text('#event-mode')
    assert 'Чат' not in page.inner_text('#logs')
    page.click('#log-copy')
    assert page.evaluate('window.saved') == '18.12.2026 10:23:15 [INFO] Вход sessionid=<redacted>'
    page.click('#log-pause')
    page.locator('#logs').get_by_text('Чат недоступен').wait_for()
    page.select_option('#log-filter', 'errors')
    page.wait_for_function('document.querySelectorAll("#logs .log-line").length === 1')
    page.click('#log-copy')
    assert page.evaluate('window.saved') == '18.12.2026 10:24:11 [ERROR] Чат недоступен'


def test_text_mode_is_local_to_source_and_newest_direction_is_correct(viewer):
    page, files, _ = viewer
    rows = '\n'.join(f'18.12.2026 10:24:10 [INFO] Запись {i}' for i in range(120))
    files['log'].write_text(rows, encoding='utf8')
    files['worker_stdout'].write_text(rows.replace('Запись', 'Этап'), encoding='utf8')
    files['auth_debug'].write_text('18.12.2026 10:24:55 [INFO] Вход', encoding='utf8')
    page.evaluate('activateView("logs", "log")')
    page.locator('#logs .log-message').first.wait_for()
    page.eval_on_selector('#logs', 'box => box.scrollTop = 500')
    page.click('#log-jump')
    assert page.eval_on_selector('#logs', 'box => box.scrollTop') == 0
    page.click('#log-raw')
    page.locator('.log-plain').first.wait_for()
    page.select_option('#log-source', 'auth_debug')
    page.locator('#logs .log-message').first.wait_for()
    assert page.get_attribute('#log-raw', 'aria-pressed') == 'false'
    page.select_option('#log-source', 'worker_stdout')
    page.locator('#logs').get_by_text('Этап 119', exact=False).wait_for()
    page.eval_on_selector('#logs', 'box => box.scrollTop = 0')
    page.click('#log-jump')
    assert page.eval_on_selector('#logs', 'box => box.scrollHeight - box.clientHeight - box.scrollTop < 2')
    page.locator('#log-alternate').press('Enter')
    page.locator('#logs').get_by_text('Запись 119', exact=False).wait_for()
    assert page.locator('#log-source').evaluate('el => el.matches(":focus-visible") && el.value === "log"')
    assert page.get_attribute('#log-raw', 'aria-pressed') == 'true'


def test_reset_and_tab_clicks_keep_paused_source_but_never_another_profile(viewer, journal):
    page, files, requests = viewer
    adapter, _ = journal
    rows = [f'20.12.2026 10:11:12 [WARNING] alpha row {i}' for i in range(90)]
    files['auth_debug'].write_text('\n'.join(rows), encoding='utf8')
    beta = adapter.log_files('beta')['auth_debug']
    beta.write_text('20.12.2026 10:11:12 [INFO] beta only', encoding='utf8')
    page.evaluate('activateView("logs", "auth_debug")')
    page.locator('#logs .log-message').first.wait_for()
    request = page.evaluate('state.logRequest')
    page.select_option('#log-filter', 'warnings')
    page.click('#log-reset')
    page.click('#tab-events')
    assert page.evaluate('state.logRequest') == request
    page.click('#log-pause')
    page.click('#log-raw')
    page.locator('#logs').evaluate('el => el.scrollTop = 500')
    files['auth_debug'].write_text('alpha changed', encoding='utf8')
    page.click('#tab-feed')
    page.click('#tab-events')
    assert page.locator('#logs .log-line').first.inner_text() == rows[-1]
    assert page.locator('#logs').evaluate('el => el.scrollTop') == 500
    assert page.get_attribute('#log-pause', 'aria-pressed') == 'true'
    assert len(requests) == 1
    page.click('#tab-feed')
    page.select_option('#feed-profile', 'beta')
    page.click('#tab-events')
    page.locator('#logs').get_by_text('beta only', exact=False).wait_for()
    assert 'alpha' not in page.inner_text('#logs')
    assert len(requests) == 2 and 'profile_key=beta' in requests[-1]
    beta.write_text('beta changed', encoding='utf8')
    page.click('#log-pause')
    page.locator('#logs').get_by_text('beta changed').wait_for()
    assert len(requests) == 3


@pytest.mark.parametrize('theme', ['dark', 'light'])
def test_source_dropdown_keeps_keyboard_focus_and_selection_across_resizes(viewer, theme):
    page, files, _ = viewer
    page.set_viewport_size({'width': 1280, 'height': 820})
    files['log'].write_text('20.12.2026 10:11:12 [INFO] Пример', encoding='utf8')
    page.evaluate('theme => applyTheme(theme)', theme)
    page.evaluate('activateView("logs", "log")')
    page.locator('#logs .log-message').first.wait_for()
    source = page.locator('#log-source')
    page.focus('#log-profile')
    page.keyboard.press('Tab')
    assert source.evaluate('s => s.matches(":focus-visible") && getComputedStyle(s).outlineStyle === "solid"')
    source.press('ArrowDown')
    page.wait_for_function('document.querySelector("#log-source").value === "worker_stdout"')
    page.set_viewport_size({'width': 640, 'height': 720})
    assert source.input_value() == 'worker_stdout'
    assert source.evaluate('s => s.matches(":focus-visible") && getComputedStyle(s).outlineStyle === "solid"')


def test_source_dropdown_stays_beside_profile_and_keeps_viewer_on_screen(viewer):
    page, files, _ = viewer
    page.emulate_media(reduced_motion='reduce')
    files['log'].write_text('18.12.2026 10:24:10 [INFO] Пример', encoding='utf8')
    page.evaluate('activateView("logs", "log")')
    page.locator('#logs .log-message').first.wait_for()
    for width, height in [(1280, 820), (420, 660), (640, 410), (1140, 720)]:
        page.set_viewport_size({'width': width, 'height': height})
        source = page.locator('#log-source').bounding_box()
        profile = page.locator('#log-profile').bounding_box()
        controls = page.locator('#log-filter').bounding_box()
        assert profile['y'] == source['y'] and profile['x'] + profile['width'] < source['x']
        assert source['height'] == controls['height'] < 48
        if width >= 1140:
            assert source['y'] == controls['y']
        assert page.locator('#logs').bounding_box()['y'] < height - 48
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')


def test_search_on_paused_page_uses_only_visible_snapshot_keeps_structure_and_does_not_read_again(viewer):
    page, files, requests = viewer
    file = files['log']
    file.write_text('18.12.2026 10:23:15 [INFO] Проверка чата\n'
                    '18.12.2026 10:23:17 [WARNING] Вход отложен\n', encoding='utf8')
    page.evaluate('activateView("logs", "log")')
    page.locator('#logs .log-message').first.wait_for()
    page.click('#log-pause')
    count = len(requests)
    file.write_text('18.12.2026 10:24:11 [ERROR] Чат недоступен\n', encoding='utf8')
    page.fill('#log-search', 'вход')
    page.locator('#logs .log-message mark').wait_for()
    assert page.inner_text('.log-time') == '10:23:17'
    page.select_option('#log-filter', 'important')
    assert page.inner_text('.log-message') == 'Вход отложен'
    page.click('#log-raw')
    assert '[WARNING]' in page.inner_text('#logs')
    page.click('#log-reset')
    assert 'Проверка чата' in page.inner_text('#logs') and len(requests) == count
    page.click('#log-pause')
    page.locator('#logs').get_by_text('Чат недоступен', exact=False).wait_for()
    assert 'Вход отложен' not in page.inner_text('#logs')
    assert not any('search=' in query for query in requests)


def test_search_reuses_unchanged_fields_and_restores_expanded_group(viewer):
    page, files, requests = viewer
    rows = [f'20.12.2026 10:11:12 [INFO] Строка {i}' for i in range(360)]
    rows[269] = rows[270]
    files['log'].write_text('\n'.join(rows) + '\n', encoding='utf8')
    page.evaluate('''() => {
        $("#log-lines").value = 360;
        activateView("logs", "log");
    }''')
    group = page.locator('#logs .log-repeat')
    group.press('Enter')
    page.wait_for_function('document.querySelectorAll("#logs .log-line").length === 360')
    reads = len(requests)
    result = page.evaluate("""() => {
        const box = $("#logs"), search = $("#log-search");
        const row = box.children[180];
        const message = row.querySelector(".log-message"), time = row.querySelector("time");
        const level = row.querySelector(".log-level");
        row.scrollIntoView({block: "start"});
        const top = row.getBoundingClientRect().top;
        getSelection().selectAllChildren(message);
        search.value = "10:11";
        filterEventPage();
        const selected = getSelection().toString();
        const highlightedTime = time.querySelector("mark")?.textContent;
        search.value = "строка";
        filterEventPage();
        const highlightedText = message.querySelector("mark")?.textContent;
        search.value = "";
        filterEventPage();
        return {selected, highlightedTime, highlightedText, delta: row.getBoundingClientRect().top - top,
            kept: time.isConnected && message.isConnected && level.isConnected};
    }""")
    assert result['selected'] == 'Строка 179'
    assert result['highlightedTime'] == '10:11' and result['highlightedText'] == 'Строка'
    assert result['kept'] and abs(result['delta']) <= 1
    assert group.get_attribute('aria-expanded') == 'true'
    assert not page.locator('#logs mark').count() and len(requests) == reads


def test_technical_steps_have_run_headings_and_keep_verbatim_tracebacks_and_copy(viewer):
    page, files, _ = viewer
    lines = ['18.12.2026 08:11:12 [INFO] #dec0de01 · Начало',
             '18.12.2026 08:11:13 [INFO] #dec0de01 · Открытие чата · 45 мс',
             '    RuntimeError: test',
             '18.12.2026 09:12:34 [INFO] #dec0de02 · Проверка входа']
    files['worker_stdout'].write_text('\n'.join(lines), encoding='utf8')
    page.evaluate('activateView("logs", "worker_stdout")')
    page.locator('.log-run').first.wait_for()
    assert page.locator('.log-run').all_text_contents() == ['Запуск #dec0de01', 'Запуск #dec0de02']
    assert page.locator('.log-message').all_text_contents() == ['Начало', 'Открытие чата · 45 мс', 'Проверка входа']
    assert page.locator('#logs .log-plain').text_content() == lines[2]
    page.click('#log-copy')
    assert page.evaluate('window.saved') == '\n'.join(lines)
    page.click('#log-raw')
    page.wait_for_function('document.querySelectorAll(".log-plain").length === 4')
    assert page.locator('.log-line').all_text_contents() == lines


def test_success_shortcut_filters_loaded_rows_with_keyboard(viewer):
    page, files, requests = viewer
    files['log'].write_text('18.12.2026 10:11:12 [INFO] Чат открыт\n'
                            '18.12.2026 10:11:13 [INFO] ✅ Принято\n'
                            '18.12.2026 10:11:14 [INFO] ✅ Второй чат\n', encoding='utf8')
    page.evaluate('activateView("logs", "log")')
    shortcut = page.locator('#log-success')
    shortcut.wait_for()
    reads = len(requests)
    assert shortcut.locator('span').inner_text() == '2'
    page.fill('#log-search', 'чат')
    page.wait_for_function('document.querySelector("#log-success span").textContent === "1"')
    shortcut.hover()
    assert shortcut.evaluate('el => getComputedStyle(el).textDecorationLine') == 'none'
    shortcut.press('Enter')
    assert page.input_value('#log-filter') == 'success'
    assert page.locator('#log-filter').evaluate('el => el === document.activeElement')
    assert page.locator('#logs .log-message').all_text_contents() == ['Второй чат']
    assert len(requests) == reads


def test_problem_counts_follow_search_and_filter_without_refresh(viewer):
    page, files, requests = viewer
    files['log'].write_text('18.12.2026 10:11:12 [INFO] Проверка чата\n'
                            '18.12.2026 10:11:13 [WARNING] Вход отложен\n'
                            '18.12.2026 10:11:14 [ERROR] Чат не открылся\n', encoding='utf8')
    page.evaluate('activateView("logs", "log")')
    page.locator('#log-problems').wait_for()
    count = len(requests)
    assert page.locator('#log-problems span').all_text_contents() == ['1', '1']
    page.fill('#log-search', 'чат')
    page.wait_for_function('document.querySelectorAll("#log-problems span").length === 1')
    page.click('#log-problems')
    assert page.input_value('#log-filter') == 'problems'
    assert page.locator('#logs .log-message').all_text_contents() == ['Чат не открылся']
    assert page.locator('.log-message mark').inner_text() == 'Чат'
    assert len(requests) == count


@pytest.mark.parametrize('technical', [False, True])
@pytest.mark.parametrize(('theme', 'width', 'height'), [('dark', 1280, 820), ('light', 640, 410)])
def test_scroll_across_large_history_preserves_anchor_and_bounds_the_window(viewer, technical, theme, width, height):
    page, files, requests = viewer
    page.set_viewport_size({'width': width, 'height': height})
    page.evaluate('theme => applyTheme(theme)', theme)
    source = 'worker_stdout' if technical else 'log'

    def row(i):
        return f'20.12.2026 10:11:12 [INFO] #dec0de01 · Строка {i}'

    file = files[source]
    file.write_text('\n'.join(row(i) for i in range(900)) + '\n', encoding='utf8')
    page.evaluate('source => activateView("logs", source)', source)
    page.wait_for_function('document.querySelectorAll(".log-line").length === 160')
    el = page.locator('#logs')
    assert 'из 160 загруженных' in page.inner_text('#logs-meta')

    # Measure screen coordinates once the view's own entrance animation has ended.
    page.eval_on_selector('#view-logs', 'el => Promise.all(el.getAnimations().map(a => a.finished))')

    def at_edge(older):
        el.evaluate("""(box, bottom) => {
            box.scrollTop = bottom ? box.scrollHeight : 0;
            const rect = box.getBoundingClientRect();
            const visible = [...box.querySelectorAll(".log-time")].find(node => {
                const r = node.getBoundingClientRect();
                return r.top >= rect.top && r.bottom < rect.bottom;
            });
            window.anchorText = visible.parentElement.logItem.text;
            window.anchorY = visible.getBoundingClientRect().top;
        }""", older != technical)

    for index in range(1, 6):
        at_edge(True)
        oldest = max(0, 900 - 160 * (index + 1))
        page.wait_for_function('text => [...document.querySelectorAll(".log-line")].some(n => n.logItem.text === text)',
                               arg=row(oldest))
        assert el.evaluate("""box => {
            const node = [...box.children].find(n => n.logItem.text === anchorText);
            return node && Math.abs(node.querySelector(".log-time").getBoundingClientRect().top - anchorY) < 2;
        }""")
        visible = el.locator('.log-line').evaluate_all('nodes => nodes.map(n => n.logItem.text)')
        expected = [row(i) for i in range(oldest, 900 - max(0, index - 2) * 160)]
        assert visible == (expected if technical else expected[::-1])
        assert len(visible) <= 480
        if index == 2:
            with file.open('a', encoding='utf8') as stream:
                stream.write(row(900) + '\n')
            count = len(requests)
            page.evaluate('refresh({silent:true})')
            assert len(requests) == count
    for newest in (579, 739, 899):
        at_edge(False)
        page.wait_for_function('text => [...document.querySelectorAll(".log-line")].some(n => n.logItem.text === text)',
                               arg=row(newest))
    at_edge(False)
    page.wait_for_function('text => [...document.querySelectorAll(".log-line")].some(n => n.logItem.text === text)',
                           arg=row(900))


@pytest.mark.parametrize('theme', ['dark', 'light'])
def test_paused_history_keeps_reading_position_and_focus_during_reflow(viewer, theme):
    page, files, requests = viewer
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.set_viewport_size({'width': 1280, 'height': 820})
    page.evaluate('theme => applyTheme(theme)', theme)
    detail = ' Подробности причины ошибки в журнале.' * 6
    rows = [f'20.12.2026 10:11:12 [INFO] Строка {i}' + (detail if i % 3 == 0 else '') for i in range(480)]
    rows[239] = rows[240]
    files['log'].write_text('\n'.join(rows) + '\n', encoding='utf8')
    page.evaluate('activateView("logs", "log")')
    box = page.locator('#logs')
    page.wait_for_function('document.querySelectorAll("#logs .log-line").length === 160')
    page.click('#log-pause')
    for count in (319, 479):
        box.evaluate('el => el.scrollTop = el.scrollHeight')
        page.wait_for_function('n => document.querySelectorAll("#logs .log-line").length === n', arg=count)
    reads = len(requests)
    group = box.locator('.log-repeat')
    group.press('Enter')
    assert group.get_attribute('aria-expanded') == 'true'
    group.evaluate("""el => {
        el.parentElement.scrollIntoView({block: "start"});
        getSelection().selectAllChildren(el.parentElement.querySelector(".log-message"));
    }""")

    def position():
        # Allow ResizeObserver to remeasure wrapped rows and apply intrinsic heights.
        return group.evaluate("""async el => {
            for (let i = 0; i < 4; i++) await new Promise(requestAnimationFrame);
            const box = el.closest("#logs").getBoundingClientRect();
            const row = el.parentElement;
            const button = el.getBoundingClientRect();
            return {
                offset: row.getBoundingClientRect().top - box.top,
                focused: document.activeElement === el && button.top >= box.top && button.bottom <= box.bottom,
                selection: getSelection().toString(),
                height: row.querySelector(".log-message").getBoundingClientRect().height
            };
        }""")

    initial = position()
    assert initial['selection'] == 'Строка 240' + detail
    assert initial['focused']
    for width, zoom in ((1280, 1.25), (860, 1.25), (860, 1.5), (860, 1), (1280, 1)):
        page.set_viewport_size({'width': width, 'height': 820})
        page.evaluate('zoom => document.documentElement.style.zoom = zoom', zoom)
        current = position()
        assert abs(current['offset']) < 2
        assert current['focused']
        assert current['selection'] == initial['selection']
        if width == 860 and zoom == 1.5:
            assert current['height'] > initial['height'] * zoom
    page.click('#log-copy')
    assert page.evaluate('window.saved') == '\n'.join(reversed(rows))
    assert len(requests) == reads
    assert not errors


def test_scroll_during_rotation_resets_without_mixing_two_files(viewer):
    page, files, _ = viewer
    file = files['log']
    file.write_text('\n'.join(f'Запись {i}' for i in range(200)), encoding='utf8')
    page.evaluate('activateView("logs", "log")')
    page.wait_for_function('document.querySelectorAll(".log-line").length === 160')
    file.write_text('После ротации', encoding='utf8')
    page.eval_on_selector('#logs', 'el => el.scrollTop = el.scrollHeight')
    page.locator('#logs').get_by_text('После ротации').wait_for()
    assert page.locator('.log-line').count() == 1
    assert 'Файл изменился' in page.inner_text('#event-notice')
    assert page.is_hidden('#log-extend')


@pytest.mark.parametrize('action', ['reverse', 'profile', 'retry'])
def test_scrolling_with_a_delayed_read(viewer, journal, action):
    page, files, _ = viewer
    adapter, read = journal
    files['log'].write_text('\n'.join(f'alpha-{i}' for i in range(220)), encoding='utf8')
    adapter.log_files('beta')['log'].write_text('only-beta', encoding='utf8')
    pending = []
    page.route('**/api/logs?*before=*', lambda route: pending.append(route))
    page.evaluate('activateView("logs", "log")')
    el = page.locator('#logs')
    el.get_by_text('alpha-219', exact=True).wait_for()
    el.hover()
    with page.expect_request('**/api/logs?*before=*'):
        page.mouse.wheel(0, 100000)
    assert el.get_attribute('aria-busy') == 'true'
    route = pending.pop()
    if action == 'retry':
        route.abort('connectionfailed')
        page.locator('#event-notice').get_by_text('Прокрутите ещё раз', exact=False).wait_for()
        assert el.locator('.log-line').count() == 160
        page.unroute('**/api/logs?*before=*')
        page.mouse.wheel(0, 400)
        el.get_by_text('alpha-0', exact=True).wait_for()
        assert el.locator('.log-line').count() == 220
        assert page.is_hidden('#event-notice')
        return
    elif action == 'profile':
        page.select_option('#log-profile', 'beta')
        el.get_by_text('only-beta').wait_for()
    else:
        page.mouse.wheel(0, -100000)
        page.wait_for_function('document.querySelector("#logs").scrollTop === 0')
    with page.expect_request_finished(lambda request: 'before=' in request.url):
        route.fulfill(json={'ok': True, 'data': read(urlparse(route.request.url).query)})
    page.locator('#logs[aria-busy]').wait_for(state='detached')
    if action == 'profile':
        assert el.inner_text().strip() == 'only-beta'
    else:
        assert el.locator('.log-line').count() == 160
        assert page.is_hidden('#log-jump')


@pytest.mark.parametrize('failure', ['denied', 'profile'])
def test_older_records_refuse_mismatched_or_denied_data(viewer, failure):
    page, files, _ = viewer
    files['log'].write_text('\n'.join(f'alpha-{i}' for i in range(220)), encoding='utf8')
    page.evaluate('activateView("logs", "log")')
    el = page.locator('#logs')
    el.get_by_text('alpha-219', exact=True).wait_for()

    def reject(route):
        if failure == 'denied':
            route.fulfill(status=403, json={'ok': False, 'error': 'Доступ закрыт.'})
        else:
            route.fulfill(json={'ok': True, 'data': {'profile_key': 'beta', 'name': 'log', 'filter': 'all',
                                                     'lines': [{'text': 'wrong-profile'}]}})

    page.route('**/api/logs?*before=*', reject)
    el.hover()
    with page.expect_response('**/api/logs?*before=*'):
        page.mouse.wheel(0, 100000)
    page.wait_for_function('!document.querySelector("#logs").hasAttribute("aria-busy")')
    assert not el.locator('.log-line').count()
    assert 'wrong-profile' not in el.inner_text()
    assert page.is_disabled('#log-copy') and page.is_disabled('#log-folder')
    assert page.is_visible('#journal-retry')
    page.click('#journal-retry')
    el.get_by_text('alpha-219', exact=True).wait_for()
    assert page.is_hidden('#journal-retry')


def test_watcher_stops_showing_private_rows_on_denial(viewer):
    page, files, _ = viewer
    files['log'].write_text('alpha-only', encoding='utf8')
    pending = []
    page.route('**/api/log-watch?*', lambda route: pending.append(route))
    with page.expect_request('**/api/log-watch?*'):
        page.evaluate('activateView("logs", "log")')
    page.locator('#logs').get_by_text('alpha-only').wait_for()
    pending.pop().fulfill(status=403, json={'ok': False, 'error': 'Доступ закрыт.'})
    page.locator('#logs').get_by_text('Доступ закрыт.').wait_for()
    assert page.is_disabled('#log-copy') and page.is_visible('#journal-retry')
    assert 'alpha-only' not in page.inner_text('#logs')
    page.click('#tab-feed')
    assert page.is_hidden('#journal-retry')


def test_failed_retry_after_changing_profile_cannot_restore_previous_rows(viewer):
    page, files, _ = viewer
    files['log'].write_text('alpha-only', encoding='utf8')
    page.evaluate('activateView("logs", "log")')
    page.locator('#logs').get_by_text('alpha-only').wait_for()
    page.route('**/api/logs?*', lambda route: route.fulfill(status=503, body='temporarily unavailable'))
    page.evaluate('loadLogs()')
    assert 'Данные на' in page.inner_text('#log-live')
    assert 'alpha-only' in page.inner_text('#logs')
    page.select_option('#log-profile', 'beta')
    page.locator('#logs').get_by_text('временно недоступно', exact=False).wait_for()
    assert 'alpha-only' not in page.inner_text('#logs')
    assert page.is_disabled('#log-copy') and 'Данные на' not in page.inner_text('#log-live')
