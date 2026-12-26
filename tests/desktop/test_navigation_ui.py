"""Check navigation against the isolated desktop UI and simulated API."""
from itertools import pairwise

import pytest

from tests.support.desktop import desktop_page

pytestmark = pytest.mark.usefixtures('local_browser')


def test_hidden_window_and_disabled_updates_release_refresh_timer():
    with desktop_page() as (page, calls, _):
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        page.evaluate("""() => {
            const intervals = new Set(), clear = window.clearInterval, start = window.setInterval;
            window.setInterval = (...args) => {
                const id = start(...args);
                if (args[1] === 30000) intervals.add(id);
                return id;
            };
            window.clearInterval = id => { intervals.delete(id); clear(id); };
            window.timers = () => intervals.size;
            window.hideWindow = hidden => {
                Object.defineProperty(document, 'hidden', {value: hidden, configurable: true});
                document.dispatchEvent(new Event('visibilitychange'));
            };
        }""")
        page.evaluate('hideWindow(true); hideWindow(false)')
        page.wait_for_function('!state.refreshInFlight')
        assert page.evaluate('timers()') == 1
        calls.clear()
        page.evaluate('hideWindow(true)')
        assert page.evaluate('timers() === 0 && !state.homeTimer')
        page.click('#refresh-toggle')
        page.evaluate('hideWindow(false)')
        assert page.evaluate('timers()') == 0
        assert not calls
        page.click('#refresh-toggle')
        assert page.evaluate('timers()') == 1


@pytest.mark.parametrize('theme', ['light', 'dark'])
def test_compact_navigation_keeps_labels_apart_with_scrollbar(theme):
    with desktop_page() as (page, _, _):
        page.evaluate('theme => applyTheme(theme)', theme)
        # Reserve the space taken by a non-overlay Windows scrollbar.
        page.add_style_tag(content='html { scrollbar-gutter: stable; }')
        for width in (320, 360, 380, 400, 621, 640, 680, 720, 760, 820, 840, 880, 930):
            page.set_viewport_size({'width': width, 'height': 410})
            labels = page.locator('.nav-item:visible').evaluate_all("""buttons => buttons.map(button => {
                const range = document.createRange();
                range.selectNodeContents(button.lastChild);
                const {top, left, right} = range.getBoundingClientRect();
                return {top, left, right, name: button.innerText};
            })""")
            assert len(labels) == 7
            assert len({r['top'] for r in labels}) == (3 if width < 400 else 2 if width < 840 else 1), width
            for prev, current in pairwise(labels):
                if prev['top'] == current['top']:
                    assert current['left'] - prev['right'] >= 16, (width, prev['name'], current['name'])
            assert page.locator('.nav').evaluate('el => el.scrollWidth <= el.clientWidth')
            assert page.locator('.top-actions').evaluate(
                "el => el.clientHeight === el.querySelector('button').offsetHeight"
            ), width
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')


@pytest.mark.parametrize('theme', ['light', 'dark'])
def test_navigation_is_stable_at_minimum_window_width(theme):
    with desktop_page() as (page, _, _):
        page.set_viewport_size({'width': 980, 'height': 680})
        page.evaluate('theme => applyTheme(theme)', theme)
        assert page.locator('#page-title').inner_text() == 'Главная'
        assert page.locator('#dry-run-button').is_visible()
        items = page.locator('.nav-item:visible')
        assert items.count() == 7
        positions = items.evaluate_all('nodes => nodes.map(n => [n.offsetLeft, n.offsetTop])')
        assert len({y for x, y in positions}) == 1
        page.keyboard.press('Control+4')
        page.keyboard.press('Control+5')
        assert page.locator('.nav-item[aria-current="page"]').inner_text() == 'Профили и очередь'
        assert items.evaluate_all('nodes => nodes.map(n => [n.offsetLeft, n.offsetTop])') == positions
        assert page.locator('.topbar').evaluate('el => el.scrollWidth <= el.clientWidth')
        page.set_viewport_size({'width': 1041, 'height': 680})
        assert page.locator('#page-title').evaluate('el => el.clientHeight < 2 * parseFloat(getComputedStyle(el).lineHeight)')
        assert page.locator('.top-actions').evaluate('el => el.clientHeight === el.querySelector("button").offsetHeight')
        page.keyboard.press('Control+8')
        assert page.locator('#page-title').inner_text() == 'Журнал'
        page.click('[data-view="overview"]')
        assert page.locator('.nav-item[aria-current="page"]').inner_text() == 'Главная'


def test_refresh_shortcut_never_starts_workers_and_keeps_drafts():
    with desktop_page() as (page, calls, diag):
        page.set_default_timeout(4000)
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        page.click('[data-view="messages"]')
        page.fill('#message-editor', 'Черновик')
        # A restart is unavailable until a refresh supplies both mode and profile revision.
        page.keyboard.press('Control+Shift+r')
        assert page.locator('#confirm-dialog').is_hidden()
        assert 'обновите режим и профиль' in page.inner_text('#toast')
        diag['state']['dry_run'] = True
        diag['profiles']['items'][0]['launch_revision'] = 'test-alpha'
        with page.expect_request('**/api/diagnostics?*'):
            page.keyboard.press('Control+r')
        page.wait_for_function('!state.refreshInFlight')
        assert page.input_value('#message-editor') == 'Черновик'
        page.keyboard.press('Control+Shift+r')
        page.locator('#confirm-dialog').wait_for()
        assert 'Проверка без отправки' in page.inner_text('#confirm-message')
        page.keyboard.press('Escape')
        assert page.input_value('#message-editor') == 'Черновик'
        assert not any(method == 'POST' for method, *_ in calls)


@pytest.mark.parametrize('shortcut', ['Control+8', 'Control+l'])
def test_log_shortcuts_open_journal_for_selected_profile(shortcut):
    with desktop_page() as (page, _, _):
        page.click('[data-view="browser"]')
        page.select_option('#bot-profile', 'beta')
        page.keyboard.press(shortcut)
        assert page.locator('#view-logs').is_visible()
        if shortcut == 'Control+8':
            assert page.locator('#tab-feed').get_attribute('aria-pressed') == 'true'
            assert page.locator('#journal-feed').is_visible()
            page.locator('#feed-list').get_by_text('Пока нет записей', exact=False).wait_for(timeout=4000)
            page.click('#tab-events')
        assert page.locator('#tab-events').get_attribute('aria-pressed') == 'true'
        assert page.locator('#log-events').is_visible()
        assert page.input_value('#log-profile') == 'beta'
        if shortcut == 'Control+l':
            assert page.evaluate('document.activeElement.id') == 'log-search'


def test_old_simple_preference_cannot_hide_sections_or_controls():
    with desktop_page() as (page, calls, _):
        page.evaluate('localStorage.setItem("tiktok-heart-ui-mode", "simple")')
        page.reload()
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        assert page.locator('#mode-toggle').count() == 0
        assert page.locator('#dry-run-button').is_visible()
        assert page.locator('[data-view="logs"]').is_visible()
        assert page.locator('#view-overview [data-open-log-source]').is_visible()
        page.click('[data-view="services"]')
        assert page.locator('#service-maintenance summary').is_visible()
        page.click('[data-view="diagnostics"]')
        assert page.locator('#diagnostic-dependencies').is_visible()
        assert not any(method == 'POST' for method, *_ in calls)


def test_keyboard_navigation_is_visible_in_a_short_window():
    with desktop_page() as (page, _, _):
        page.set_viewport_size({'width': 1280, 'height': 460})
        page.emulate_media(reduced_motion='reduce')
        controls = page.locator('.sidebar :is(button, summary):visible')
        assert controls.count() == 9
        for button in controls.all():
            page.keyboard.press('Tab')
            assert button.evaluate('el => document.activeElement === el')
            assert page.evaluate('''() => {
                const el = document.activeElement;
                const rect = el.getBoundingClientRect();
                const style = getComputedStyle(el);
                return el.closest(".sidebar") && parseFloat(style.outlineWidth) >= 2 &&
                    style.transitionDuration === "0s" &&
                    el.contains(document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2));
            }''')
        page.keyboard.press('Control+1')
        page.wait_for_function('document.querySelector(".nav").scrollTop === 0', timeout=2000)
        assert page.locator('.nav-item.active').get_attribute('aria-keyshortcuts') == 'Control+1'


def _prepare_long_names(page, diag):
    page.set_default_timeout(4000)
    page.emulate_media(reduced_motion='reduce')
    page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
    page.evaluate('state.autoRefresh = false')
    name = 'Александра' + 'я' * 33
    label = 'ОсновнойПрофильБезПробелов' * 2 + ' · @friend_test · 1234567890'
    target = {'name': name, 'url': 'https://www.tiktok.com/@' + 'friend_' * 4, 'state': {'streak_count': 123, 'ready': True}}
    for profile in diag['profiles']['items']:
        profile.update(label=label if profile['active'] else 'Очередь' + name, supports_enabled=True,
                       target_count=1, targets=[target])
    diag['app'].update(version='2.3.1')
    diag['browser_profile'].update(profile_key='alpha', latest_auth_backups=[{
        'name': 'auth_backup_' + name + '_20261220_133055.zip', 'kind': 'auth', 'valid': True,
        'encrypted': True, 'modified_at': 1797762655, 'size_bytes': 12348000, 'revision': '42.12348000'}],
        auth_backup_count=1)
    diag['worker_queue'].update(waiting=[{'profile': 'beta', 'label': 'Очередь' + name, 'position': 1}])
    overview = {'profile_key': 'alpha', 'label': label, 'launch_revision': 'rev', 'scheduled': True,
                'readiness': {'kind': 'ok', 'label': 'Можно запустить'},
                'queue': {'target_count': 1, 'ready_count': 1, 'recipients': [{'name': name, 'ready': True}]},
                'message_summary': {'source': 'personal', 'count': 123},
                'run': {'completed_at': 1793556099, 'reason': 'delivery_unconfirmed',
                        'outcome': {'code': 'unknown', 'label': 'Не удалось подтвердить отправку', 'kind': 'warn'}}}
    checks = {'profile_key': 'alpha', 'profiles': diag['profiles']['items'],
              'checks': [{'key': 'session', 'status': 'warning', 'state': 'Проверьте вход в браузере',
                          'details': 'Вход не подтверждён для профиля ' + label, 'title': 'Вход в TikTok', 'action': 'browser'},
                         {'key': 'delivery', 'status': 'info', 'outcome': 'unknown', 'action': 'logs',
                          'state': 'Нет подтверждения', 'details': 'Перед повтором проверьте чат в TikTok.'}]}
    def reply(data):
        return lambda route: route.fulfill(json={'ok': True, 'data': data})

    for path, data in [
        ('browser-profile*', diag['browser_profile']), ('profile-overview*', overview), ('checks?**', checks),
        ('message-pool*', {'text': 'Добрый день! 🌿\n' + name, 'revision': '1'}),
        ('protection?**', {'enabled': True, 'key_available': True}),
        ('logs?**', {'name': 'log', 'profile_key': 'alpha', 'filter': 'all', 'path': 'test.log', 'exists': True,
                     'lines': [{'text': '20.12.2026 10:50:12 [INFO] Проверяем чат с ' + name, 'kind': 'info'}]}),
    ]:
        page.route('**/api/' + path, reply(data))
    page.evaluate('refresh({full:true})')


def _check_tab_order(page, view):
    for index in range(80):
        page.keyboard.press('Tab')
        page.evaluate('() => new Promise(resolve => requestAnimationFrame(() => resolve()))')
        focus = page.evaluate("""() => {
            const el = document.activeElement;
            if (!el.closest('.view.active')) return null;
            const r = el.getBoundingClientRect();
            const top = parseFloat(getComputedStyle(document.documentElement).scrollPaddingTop);
            const fits = r.height + 14 < innerHeight - top;
            const visible = fits ? r.top >= top - 1 && r.bottom <= innerHeight + 1
                                 : r.bottom > top && r.top < innerHeight;
            return [visible, el.id || el.className, r.top, r.bottom, top];
        }""")
        if focus is None:
            assert index > 0, view
            return
        assert focus[0], (view, focus)
    pytest.fail(f'Tab did not leave {view}')


@pytest.mark.parametrize('theme', ['dark', 'light'])
def test_all_sections_with_keyboard_long_names_and_small_viewports(theme):
    views = {1: 'overview', 2: 'browser', 3: 'messages', 4: 'profiles',
             6: 'services', 7: 'diagnostics', 8: 'logs'}
    with desktop_page() as (page, calls, diag):
        _prepare_long_names(page, diag)
        page.evaluate('theme => applyTheme(theme)', theme)
        for width, height in [(1280, 820), (980, 680), (784, 544), (653, 453), (621, 530), (490, 340), (420, 600), (320, 480)]:
            page.set_viewport_size({'width': width, 'height': height})
            page.wait_for_function("""() => {
                const nav = document.querySelector('.sidebar');
                const sticky = nav.offsetWidth >= nav.parentElement.clientWidth - 1 &&
                    getComputedStyle(nav).position === 'sticky';
                return parseFloat(getComputedStyle(document.documentElement).scrollPaddingTop)
                    === (sticky ? nav.offsetHeight : 0);
            }""")
            bar_height = None
            for number, view in views.items():
                page.keyboard.press(f'Control+{number}')
                assert page.evaluate('document.activeElement.id') == 'view-' + view
                bar = page.locator('.topbar').bounding_box()
                if bar_height is None:
                    bar_height = bar['height']
                assert bar['height'] == bar_height, (width, view, bar)
                assert page.locator('#refresh-button').bounding_box()['width'] >= 32, (width, view)
                page.evaluate("document.querySelectorAll('.view.active details').forEach(el => el.open = true)")
                if view == 'overview':
                    box = page.locator('#launch-selected').bounding_box()
                    assert box['y'] + box['height'] <= height
                if view == 'browser' and width <= 620:
                    assert page.locator('#session-request').evaluate('el => parseFloat(getComputedStyle(el).minHeight) <= 180')
                if view == 'logs':
                    page.click('#tab-events')
                    # Check Tab order from the start of the view, including the journal switcher.
                    page.focus('#view-logs')
                    page.locator('#logs').get_by_text('Проверяем чат', exact=False).wait_for()
                    log = page.locator('#logs').bounding_box()
                    assert page.locator('#log-source').bounding_box()['y'] < log['y']
                    for selector in ('#log-folder', '[data-open-current-log]', '#log-lines'):
                        assert page.locator(selector).bounding_box()['y'] >= log['y'] + log['height']
                    if width >= 640:
                        assert log['y'] + 36 <= height, (width, log)
                clipped = page.evaluate("""() => [...document.querySelectorAll(
                    'button,summary,h1,h2,.panel,.view.active select,.view.active input')].filter(el => {
                        const rect = el.getBoundingClientRect();
                        const overflow = !el.matches('select,input') && el.scrollWidth > el.clientWidth + 3 &&
                                         getComputedStyle(el).textOverflow !== 'ellipsis';
                        return el.clientWidth && (overflow || rect.right > innerWidth + 2 || rect.left < -2);
                    }).map(el => el.id || el.className)""")
                assert not clipped, (width, view, clipped)
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                if (width, theme) in [(490, 'dark'), (784, 'light')]:
                    _check_tab_order(page, view)
                else:
                    page.keyboard.press('Tab')
                    assert page.evaluate("!!document.activeElement.closest('.view.active')"), view
        assert not any(method == 'POST' for method, *_ in calls)


def test_russian_shortcuts_use_the_same_confirmations_and_respect_active_dialog():
    with desktop_page() as (page, calls, _):
        page.set_default_timeout(2600)
        page.evaluate("""() => {
            window.copied = [];
            Object.defineProperty(navigator, 'clipboard', {value: {
                writeText: async text => window.copied.push(text)
            }});
            window.shortcut = (key, code, options = {}) => !document.activeElement.dispatchEvent(
                new KeyboardEvent('keydown', {bubbles:true, cancelable:true, ctrlKey:true, key, code, ...options}));
        }""")
        page.keyboard.press('Control+3')
        page.locator('#message-editor:enabled').wait_for()
        page.fill('#message-editor', 'Мой черновик')
        assert page.evaluate("shortcut('ю', 'Period')")
        page.locator('#confirm-dialog').wait_for()
        assert 'Остановить всё' in page.inner_text('#confirm-title')
        assert page.evaluate("shortcut('ы', 'KeyS')")
        assert page.evaluate("shortcut('С', 'KeyC', {shiftKey: true})")
        assert page.evaluate('copied.length') == 0
        page.keyboard.press('Escape')
        page.wait_for_function('!document.querySelector("#confirm-dialog").dataset.confirming')
        assert page.evaluate("shortcut('ю', 'Period', {repeat: true})")
        assert page.is_hidden('#confirm-dialog')
        assert page.input_value('#message-editor') == 'Мой черновик'
        assert page.evaluate("shortcut('С', 'KeyC', {shiftKey: true})")
        assert page.evaluate("shortcut('С', 'KeyC', {shiftKey: true, repeat: true})")
        assert page.evaluate('copied.length') == 1
        assert 'Текст сообщений' in page.evaluate('copied[0]')
        assert page.evaluate("shortcut('д', 'KeyL')")
        assert page.evaluate('document.activeElement.id') == 'log-search'
        assert not any(method == 'POST' for method, *_ in calls)
