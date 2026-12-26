"""Both views of converted worker events use the same local, synthetic snapshot."""
from urllib.parse import parse_qs, urlparse

import pytest


def _row(text, kind='info', **fields):
    filters = {'error': ['errors', 'important'], 'warning': ['warnings', 'important']}
    return {'text': text, 'kind': kind, 'filters': filters.get(kind, []), **fields}


def _open(page, source, parts):
    requests = []

    def serve(route):
        query = parse_qs(urlparse(route.request.url).query)
        index = int(query.get('before', ['0'])[0])
        requests.append(index)
        route.fulfill(json={'ok': True, 'data': {
            'name': source, 'profile_key': 'alpha', 'filter': 'all', 'exists': True,
            'older': str(index + 1) if index + 1 < len(parts) else '', **parts[index],
        }})

    page.route('**/api/logs?*', serve)
    page.evaluate("""source => {
        Object.defineProperty(navigator, 'clipboard', {value: {writeText: async text => window.saved = text}});
        state.autoRefresh = true;
        activateView('logs', source);
    }""", source)
    page.wait_for_function('eventSnapshot !== null')
    return requests


@pytest.mark.parametrize(('source', 'theme', 'width'), [
    ('worker_stdout', 'light', 640), ('log', 'dark', 1280),
    ('worker_stdout', 'dark', 1280), ('log', 'light', 640),
])
def test_worker_table_and_source_filter_and_copy_their_own_rows(desktop, source, theme, width):
    page = desktop
    page.set_viewport_size({'width': width, 'height': 410 if width == 640 else 820})
    page.evaluate('theme => applyTheme(theme)', theme)
    failure = _row('    RuntimeError: example', 'error')
    raw = [_row('worker start'), _row('legacy step <redacted>'), failure]
    lines = [_row('20.12.2026 10:11:12 [WARNING] Повторная проверка', 'warning', converted=True, raw_index=1),
             {**failure, 'raw_index': 2}]
    calls = _open(page, source, [{'lines': lines, 'raw_lines': raw}])
    toggle = page.locator('#log-raw')
    assert toggle.inner_text() == 'Исходный текст'
    assert page.inner_text('.log-message') == 'Повторная проверка'
    assert page.text_content('.log-plain') == failure['text']
    assert '2 из 2' in page.inner_text('#logs-meta')
    page.click('#log-copy')
    ordered = lines if source == 'worker_stdout' else lines[::-1]
    assert page.evaluate('window.saved') == '\n'.join(row['text'] for row in ordered)
    page.select_option('#log-filter', 'warnings')
    assert page.locator('.log-line').count() == 1
    toggle.click()
    assert toggle.inner_text() == 'К таблице'
    assert '0 из 3' in page.inner_text('#logs-meta')
    assert page.is_disabled('#log-copy')
    assert '(0)' in page.text_content('#log-filter option[value="warnings"]')
    toggle.click()
    assert '1 из 2' in page.inner_text('#logs-meta')
    page.select_option('#log-filter', 'all')
    page.fill('#log-search', 'legacy')
    page.locator('#logs.log-empty').wait_for()
    toggle.click()
    assert page.inner_text('#logs mark') == 'legacy'
    assert '1 из 3' in page.inner_text('#logs-meta')
    page.click('#log-copy')
    assert page.evaluate('window.saved') == raw[1]['text']
    page.fill('#log-search', '')
    page.wait_for_function('document.querySelectorAll(".log-line").length === 3')
    page.click('#log-copy')
    ordered = raw if source == 'worker_stdout' else raw[::-1]
    assert page.evaluate('window.saved') == '\n'.join(row['text'] for row in ordered)
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    assert calls == [0]


@pytest.mark.parametrize('source', ['log', 'worker_stdout'])
def test_paused_switch_preserves_middle_row_and_exact_return_position(desktop, source):
    page = desktop
    lines = [_row(f'20.12.2026 10:11:12 [INFO] Этап {i}', converted=True, raw_index=i + 1) for i in range(60)]
    raw = [_row('start')] + [_row(f'step {i}') for i in range(60)]
    calls = _open(page, source, [{'lines': lines, 'raw_lines': raw}])
    page.click('#log-pause')
    logs = page.locator('#logs')
    logs.evaluate('el => el.scrollTop = 850')
    position = 'el => [el.scrollTop, firstVisibleLogRow(el, el.children).logItem.raw_index]'
    before = logs.evaluate(position)
    page.click('#log-raw')
    assert logs.evaluate(position)[1] == before[1]
    page.click('#tab-feed')
    page.click('#tab-events')
    assert logs.evaluate(position)[1] == before[1]
    page.click('#log-raw')
    assert logs.evaluate(position) == before
    assert page.get_attribute('#log-pause', 'aria-pressed') == 'true'
    assert calls == [0]


@pytest.mark.parametrize('source', ['log', 'worker_stdout'])
def test_empty_table_and_mixed_pages_use_complete_source_in_file_order(desktop, source):
    page = desktop
    parts = [
        {'lines': [], 'raw_lines': [_row('start 3')]},
        {'lines': [_row('unchanged 2')]},
        {'lines': [_row('20.12.2026 10:11:12 [INFO] Этап 1', converted=True, raw_index=1)],
         'raw_lines': [_row('start 1'), _row('detail 1')]},
        {'lines': [_row('unchanged 0')]},
    ]
    calls = _open(page, source, parts)
    assert 'исходный текст' in page.inner_text('#logs')
    page.click('#log-pause')
    page.click('#log-raw')
    assert page.inner_text('#logs') == 'start 3'
    for i in range(1, 4):
        page.click('#log-extend')
        page.wait_for_function('!document.querySelector("#logs").hasAttribute("aria-busy")')
        expected = [r['text'] for part in reversed(parts[max(0, i - 2):i + 1])
                    for r in part.get('raw_lines', part['lines'])]
        if source == 'log':
            expected.reverse()
        assert page.locator('.log-line').all_text_contents() == expected
        page.click('#log-copy')
        assert page.evaluate('window.saved') == '\n'.join(expected)
        page.click('#log-raw')
        assert page.locator('.log-line').count() == i
        page.click('#log-raw')
    assert calls == [0, 1, 2, 3]


def test_legacy_mirrors_are_searchable_without_an_extra_read(desktop):
    page = desktop
    line = _row('20.12.2026 10:11:12 [WARNING] Проверка чата', 'warning', mirrored=True)
    calls = _open(page, 'worker_stdout', [{'lines': [line, _row('RuntimeError: example', 'error')]}])
    assert page.inner_text('#log-raw') == 'Показать копии'
    assert 'Скрыто копий' in page.inner_text('#logs-meta')
    assert '1 из 1' in page.inner_text('#logs-meta')
    warning_count = page.locator('#log-filter option[value="warnings"]')
    assert '(0)' in warning_count.text_content()
    page.click('#log-raw')
    assert '(1)' in warning_count.text_content()
    assert page.inner_text('#log-raw') == 'Скрыть копии'
    assert page.locator('.log-line').count() == 2
    page.click('#log-raw')
    page.fill('#log-search', 'чата')
    page.locator('#logs mark').wait_for()
    assert line['text'] in page.inner_text('#logs')
    assert calls == [0]
