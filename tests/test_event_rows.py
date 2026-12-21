"""Independent event renderer checks, using a local Chromium and synthetic rows."""
import pytest
from test_desktop_profile_flow import WEB


@pytest.fixture
def page(monkeypatch):
    browsers = WEB.parents[1] / '.playwright-browsers'
    if not browsers.exists():
        pytest.skip('local Chromium not installed')
    from playwright.sync_api import sync_playwright

    monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(browsers))
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        page = browser.new_page(viewport={'width': 960, 'height': 600})
        page.route('**/*', lambda route: route.abort())
        page.set_default_timeout(3000)
        page.set_content("""<!doctype html><html lang="ru"><body>
            <input id="log-search"><button id="log-raw" aria-pressed="false">Все строки</button>
            <pre id="logs"></pre></body></html>""")
        page.add_style_tag(path=WEB / 'styles.css')
        page.add_style_tag(content='#logs {height:255px; overflow:auto; margin:0 12px; padding:8px;}')
        page.add_style_tag(path=WEB / 'event_rows.css')
        page.add_script_tag(path=WEB / 'event_rows.js')
        page.evaluate("""() => {
            window.changes = [];
            document.querySelector('#logs').addEventListener('log-grouping-change', e => changes.push(e.detail.grouped));
        }""")
        yield page
        browser.close()


def render(page, rows, technical=False):
    page.evaluate('([rows, technical]) => renderLogLines(rows, technical)', [rows, technical])


def entry(stamp, text, kind='warning'):
    return {'text': f'{stamp} [{kind.upper()}] {text}', 'kind': kind}


def test_only_selected_group_expands_and_keeps_keyboard_focus(page):
    rows = [entry('20.12.2026 10:00:00', 'A'), entry('20.12.2026 10:00:01', 'A'),
            entry('20.12.2026 10:00:02', 'B'), entry('20.12.2026 10:00:03', 'B'),
            entry('20.12.2026 10:00:04', 'B')]
    render(page, rows)
    buttons = page.locator('.log-repeat')
    assert buttons.all_text_contents() == ['×3', '×2']
    buttons.last.focus()
    page.keyboard.press('Enter')
    assert buttons.first.get_attribute('aria-expanded') == 'false'
    assert buttons.last.get_attribute('aria-expanded') == 'true'
    assert buttons.last.evaluate('el => document.activeElement === el')
    assert page.locator('.log-time').all_text_contents() == ['10:00:04', '10:00:01', '10:00:00']
    assert page.get_attribute('#logs', 'data-grouped') == '2'
    assert page.get_attribute('#log-raw', 'aria-pressed') == 'false'
    render(page, rows + [entry('20.12.2026 10:05:00', 'C')])
    assert buttons.last.get_attribute('aria-expanded') == 'true'
    page.keyboard.press('Enter')
    assert page.locator('.log-time').all_text_contents() == ['10:05:00', '10:00:04', '10:00:01']
    assert page.evaluate('changes') == [2, 3]


def test_original_sanitized_text_for_copying_each_visible_entry(page):
    rows = [entry(f'20.12.2026 10:00:0{i}', '✅ Готово [скрыто]', 'success') for i in range(3)]
    rows.append({'text': '   next\tline'})
    visible = page.locator('#logs > .log-line')

    def copied_text():
        return visible.evaluate_all('nodes => nodes.map(node => node.logItem.text)')

    render(page, rows)
    assert copied_text() == [rows[3]['text'], rows[2]['text']]
    page.locator('.log-repeat').click()
    assert copied_text() == [row['text'] for row in reversed(rows)]
    render(page, rows, True)
    assert copied_text() == [row['text'] for row in rows]


@pytest.mark.parametrize('theme', ['dark', 'light'])
def test_group_dates_times_and_narrow_columns(page, theme):
    page.evaluate('theme => document.documentElement.dataset.theme = theme', theme)
    rows = [entry('19.12.2026 23:59:59', 'Ошибка', 'error'),
            entry('20.12.2026 00:00:01', 'Сообщение'),
            entry('2026-12-20 00:00:02.123456', 'Сообщение'),
            entry('20.12.2026 00:02:09', '✅ Готово', 'success'),
            entry('20.12.2026 00:02:10.123', 'текст' * 40, 'info')]
    render(page, rows)
    assert page.locator('.log-day').all_text_contents() == ['20.12.2026', '19.12.2026']
    assert page.locator('.log-time').all_text_contents()[0] == '00:02:10.123'
    assert page.locator('.log-level').all_text_contents() == ['Инфо', 'Успех', 'Внимание', 'Ошибка']
    assert page.locator('.log-message').nth(1).inner_text() == 'Готово'
    for width in (960, 490, 300):
        page.set_viewport_size({'width': width, 'height': 600})
        if width == 300:
            page.locator('#logs').evaluate('el => el.style.width = "236px"')
            page.locator('.log-repeat').click()
            assert page.locator('.log-level').evaluate_all("""labels => labels.every(el =>
                el.getBoundingClientRect().height <= parseFloat(getComputedStyle(el).lineHeight) + 1)""")
        assert page.locator('#logs').evaluate('el => el.scrollWidth <= el.clientWidth + 1')
        assert page.locator('.log-event').evaluate_all("""rows => rows.every(el => {
            const items = [...el.children].map(node => node.getBoundingClientRect());
            return items.every((a, i) => items.slice(i + 1).every(b =>
                a.right <= b.left || a.left >= b.right || a.bottom <= b.top || a.top >= b.bottom));
        })""")


def test_literal_search_preserves_raw_text_indent_and_order(page):
    text = '20.12.2026 10:01:02 [INFO] [x]? <img> [X]?'
    rows = [{'text': text, 'kind': 'info'}, {'text': '   next\tstep'}, {'text': 'RuntimeError: example'}]
    page.fill('#log-search', '[x]?')
    render(page, rows, True)
    assert page.locator('#logs mark').all_text_contents() == ['[x]?', '[X]?']
    assert not page.locator('#logs img, #logs .log-level').count()
    assert page.locator('.log-line').all_text_contents() == [row['text'] for row in rows]
    render(page, [rows[0], rows[0]])
    assert page.locator('#logs mark').count() == 4
    page.fill('#log-search', '')
    page.locator('#log-raw').evaluate('el => el.setAttribute("aria-pressed","true")')
    render(page, [rows[0], rows[0]])
    assert page.locator('.log-line').all_text_contents() == [text, text]


def test_nine_hundred_rows_reuse_nodes_and_follow_only_when_at_end(page):
    rows = [entry('20.12.2026 10:02:01', f'Строка {n}', 'info') for n in range(900)]
    render(page, rows)
    assert page.locator('#logs').evaluate('el => el.childElementCount') == 900
    page.locator('#logs').evaluate('el => {el.scrollTop = 5000; window.kept = el.children[145]}')
    before = page.evaluate('kept.getBoundingClientRect().top')
    render(page, [*rows[1:], entry('20.12.2026 10:03:00', 'Новое')])
    assert page.evaluate('kept === document.querySelector("#logs").children[146]')
    assert abs(page.evaluate('kept.getBoundingClientRect().top') - before) <= 1
    render(page, rows, True)
    page.locator('#logs').evaluate('el => {el.scrollTop = 800; window.kept = el.children[37]}')
    before = page.evaluate('kept.getBoundingClientRect().top')
    render(page, rows[1:], True)
    assert page.evaluate('kept.isConnected')
    assert abs(page.evaluate('kept.getBoundingClientRect().top') - before) <= 1
    page.locator('#logs').evaluate('el => {el.scrollTop = el.scrollHeight}')
    render(page, [*rows[1:], {'text': 'Ещё строка'}], True)
    assert page.locator('#logs').evaluate('el => el.scrollHeight - el.scrollTop - el.clientHeight <= 2')


def test_shorter_list_discards_pending_measurements_for_reused_rows(page):
    rows = [entry('20.12.2026 10:02:01', f'Строка {n}', 'info') for n in range(900)]
    result = page.evaluate("""async rows => {
        const output = document.querySelector('#logs');
        renderLogLines(rows, false);
        const first = output.firstElementChild;
        // Change the list after layout, before the next animation frame.
        await new Promise(resolve => {
            const observer = new ResizeObserver(() => {
                observer.disconnect();
                renderLogLines(rows.slice(-40), false);
                requestAnimationFrame(() => resolve());
            });
            observer.observe(first);
        });
        return [first === output.firstElementChild, output.childElementCount,
                [...output.children].some(el => el.style.contentVisibility || el.style.containIntrinsicBlockSize)];
    }""", rows)
    assert result == [True, 40, False]


def test_large_events_keep_exact_height_through_wrap_search_and_repeat(page):
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    rows = [entry(f'{20 + i // 100}.12.2026 10:02:01', f'Строка {i} ' + 'слово ' * (i % 22))
            for i in range(450)]
    rows.insert(1, rows[0])
    output = page.locator('#logs')

    def check_height():
        page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
        page.wait_for_function("""() => [...document.querySelectorAll('#logs .log-event')]
          .every(row => row.style.contentVisibility === 'auto')""")
        result = output.evaluate("""async el => {
            const frame = () => new Promise(requestAnimationFrame);
            await frame();
            const top = el.scrollHeight;
            el.scrollTop = top;
            await frame();
            await frame();
            const bottom = el.scrollHeight;
            const copy = el.cloneNode(true);
            copy.querySelectorAll('.log-line').forEach(row => row.removeAttribute('style'));
            el.after(copy);
            const full = copy.scrollHeight;
            copy.remove();
            return [top, bottom, full];
        }""")
        assert result[0] == result[1] == result[2], result

    render(page, rows)
    check_height()
    page.set_viewport_size({'width': 380, 'height': 600})
    check_height()
    output.locator('.log-repeat').click()
    check_height()
    page.fill('#log-search', 'слово')
    render(page, rows)
    check_height()
    page.set_viewport_size({'width': 1024, 'height': 600})
    check_height()
    render(page, rows[:40])
    assert output.locator('[style*="content-visibility"]').count() == 0
    assert not errors


@pytest.mark.parametrize('change', ['older', 'new_repeat', 'new_event', 'trim', 'slide'])
def test_open_repeat_survives_history_and_live_updates(page, change):
    group = [entry(f'20.12.2026 10:00:{n:02}', 'Ожидание сети') for n in range(10, 23)]
    render(page, group[1:-1])
    toggle = page.locator('.log-repeat')
    toggle.focus()
    page.keyboard.press('Enter')
    assert toggle.get_attribute('aria-expanded') == 'true'
    page.locator('#logs').evaluate('el => {el.scrollTop = 90}')
    row = page.get_by_text('10:00:17', exact=True)
    top = row.bounding_box()['y']
    updated = {'older': group[:-1], 'new_repeat': group[1:], 'trim': group[2:-1], 'slide': group[2:],
               'new_event': group[1:-1] + [entry('20.12.2026 10:00:22', 'Сеть доступна')]}[change]
    page.evaluate('rows => renderLogLines(rows, false, true)', updated)
    assert toggle.get_attribute('aria-expanded') == 'true'
    assert page.locator('.log-time').count() == len(updated)
    assert toggle.evaluate('el => document.activeElement === el')
    assert abs(row.bounding_box()['y'] - top) <= 1
    page.keyboard.press('Enter')
    assert toggle.get_attribute('aria-expanded') == 'false'
    assert page.locator('.log-time').count() == (2 if change == 'new_event' else 1)


def test_identical_repeats_in_one_second_expand_independently(page):
    repeated = entry('20.12.2026 10:00:11', 'Подключение')
    between = entry('20.12.2026 10:00:11', 'Ошибка сети')
    rows = [repeated, repeated, between, repeated, repeated]
    render(page, rows)
    toggles = page.locator('.log-repeat')
    toggles.last.focus()
    page.keyboard.press('Enter')
    render(page, rows + [entry('20.12.2026 10:00:12', 'Продолжение')])
    assert toggles.first.get_attribute('aria-expanded') == 'false'
    assert toggles.last.get_attribute('aria-expanded') == 'true'
    assert toggles.last.evaluate('el => document.activeElement === el')
    assert page.get_attribute('#logs', 'data-grouped') == '1'
