"""Failure and recovery of the desktop UI, using only synthetic browser routes."""
import pytest

from tests import BROWSERS
from tests.support.desktop import desktop_page


@pytest.fixture
def window(monkeypatch):
    browsers = BROWSERS
    if not browsers.exists():
        pytest.skip('local Chromium not installed')
    monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(browsers))
    with desktop_page() as (page, calls, diag):
        page.set_default_timeout(4000)
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        page.evaluate("state.autoRefresh = false")
        yield page, calls, diag


@pytest.mark.parametrize(('theme', 'width', 'height'), [
    ('dark', 1280, 820), ('light', 640, 410), ('dark', 640, 410), ('light', 1024, 656),
])
def test_offline_refresh_explains_loss_of_connection_and_recovers_in_every_view(window, theme, width, height):
    page, calls, _ = window
    page.set_viewport_size({'width': width, 'height': height})
    page.evaluate('theme => applyTheme(theme)', theme)
    pattern = '**/api/diagnostics?*'

    def check_controls(view):
        for selector in ('#refresh-state', '#refresh-button'):
            element = page.locator(selector)
            assert element.is_visible()
            assert element.evaluate('''el => {
                const rect = el.getBoundingClientRect();
                return rect.left >= -1 && rect.right <= innerWidth + 1 &&
                    el.scrollWidth <= el.clientWidth + 1 && el.scrollHeight <= el.clientHeight + 1;
            }'''), (view, selector, theme, width)
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')

    raw_errors = {}
    views = ('overview', 'browser', 'messages', 'profiles', 'services', 'diagnostics', 'logs')
    pending = []
    for number, view in zip((1, 2, 3, 4, 6, 7, 8), views, strict=True):
        page.keyboard.press(f'Control+{number}')
        assert page.evaluate('state.activeView') == view
        page.wait_for_function('!state.refreshInFlight')
        pending.clear()
        page.route(pattern, lambda route: pending.append(route))
        cold_start = width == 1280
        page.evaluate('cold => { state.lastRefreshAt = cold ? 0 : Date.now() - 3_720_000; }', cold_start)
        with page.expect_request(pattern):
            page.keyboard.press('F5')
        assert 'обновление' in page.inner_text('#refresh-state')
        check_controls(view)
        pending[0].abort('connectionfailed')
        page.wait_for_function("document.documentElement.dataset.connection === 'offline' && !state.refreshInFlight")
        status = page.locator('#refresh-state').inner_text().lower()
        notice = page.locator('#toast').inner_text().lower()
        assert 'связ' in status and ('назад' in status) != cold_start, (view, status)
        assert 'обновить' in notice, (view, notice)
        check_controls(view)
        if 'backend' in status or 'failed to fetch' in notice:
            raw_errors[view] = (status, notice)
        page.unroute(pattern)
        page.locator('#refresh-button').click()
        page.wait_for_function("document.documentElement.dataset.connection === 'online' && !state.refreshInFlight")
        assert page.evaluate('state.activeView') == view
        assert 'связ' not in page.locator('#refresh-state').inner_text().lower()
    assert not [path for method, path, _ in calls if method != 'GET']
    assert not raw_errors


@pytest.mark.parametrize('theme', ['dark', 'light'])
def test_offline_first_read_retries_from_keyboard_without_offering_a_new_profile(window, theme):
    page, calls, diag = window
    page.set_viewport_size({'width': 640, 'height': 410})
    page.emulate_media(reduced_motion='reduce')
    page.evaluate('theme => applyTheme(theme)', theme)
    page.route('**/api/live?*', lambda route: route.abort('connectionreset'))
    page.reload()
    page.wait_for_function("document.documentElement.dataset.connection === 'offline' && !state.refreshInFlight")
    assert page.evaluate('state.diagnostics === null')
    page.evaluate('renderHomeQueue()')  # Next clock tick, still without the first snapshot.
    assert 'Создайте первый профиль' not in page.inner_text('#home-status')
    assert 'Загрузка' not in page.inner_text('#launch-readiness')
    assert 'Проверяем' not in page.inner_text('#view-overview')
    assert 'Отправка и очередь' in page.inner_text('#home-status')
    assert page.locator('#toast.show').count() == 0
    assert page.locator('#view-overview [data-action="stop_all"]').is_visible()
    assert page.locator('.home-history').is_hidden()
    assert page.locator('#launch-selected').is_disabled()
    page.keyboard.press('Control+1')
    page.keyboard.press('Tab')
    retry = page.locator('#home-next-step')
    assert retry.evaluate('el => el.matches(":focus-visible") && el.getBoundingClientRect().bottom <= innerHeight')
    assert retry.inner_text() == 'Повторить'
    page.unroute('**/api/live?*')
    diag['worker_queue']['waiting'] = [{'profile': 'alpha', 'label': 'alpha', 'position': 1}]
    page.keyboard.press('Enter')
    page.wait_for_function("state.fullDiagnosticsLoaded && !state.refreshInFlight")
    assert page.input_value('#launch-profile') == 'alpha'
    assert 'В очереди' in page.inner_text('#launch-selected')
    assert retry.is_hidden()
    assert page.locator('.home-history').is_visible()
    assert page.locator('.home-system-summary').is_visible()

    # A later outage must not replace the known queue with an empty setup screen.
    page.route('**/api/diagnostics?*', lambda route: route.abort('connectionreset'))
    page.keyboard.press('F5')
    page.wait_for_function("document.documentElement.dataset.connection === 'offline' && !state.refreshInFlight")
    assert page.input_value('#launch-profile') == 'alpha'
    assert 'В очереди' in page.inner_text('#launch-selected')
    assert page.locator('#launch-selected').is_disabled()
    assert page.locator('#view-overview [data-action="stop_all"]').is_enabled()
    assert page.locator('#refresh-button').is_enabled()
    assert retry.is_hidden()
    assert not any(method == 'POST' for method, *_ in calls)


def test_stop_before_first_snapshot_is_never_replayed_after_a_lost_reply(window):
    page, _, _ = window
    page.set_viewport_size({'width': 390, 'height': 440})
    requests = []

    def lost(route):
        requests.append(route.request.post_data_json)
        route.abort('connectionreset')

    page.route('**/api/action', lost)
    page.route('**/api/live?*', lambda route: route.abort('connectionreset'))
    page.route('**/api/diagnostics?*', lambda route: route.abort('connectionreset'))
    page.reload()
    page.wait_for_function("document.documentElement.dataset.connection === 'offline' && !state.refreshInFlight")
    stop = page.locator('#view-overview [data-action="stop_all"]')
    stop.click()
    page.click('#confirm-accept')
    warning = page.locator('#home-stop-error')
    warning.wait_for()
    page.wait_for_function('!state.refreshInFlight')
    assert 'Остановка не подтверждена' in warning.inner_text()
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    page.unroute('**/api/diagnostics?*')
    page.unroute('**/api/live?*')
    page.click('#home-next-step')
    page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
    assert requests == [{'action': 'stop_all'}]
    assert stop.is_enabled()
    assert page.locator('.home-history').is_visible()


@pytest.mark.parametrize(('view', 'field', 'endpoint'), [
    (3, '#message-editor', 'message-pool'),
    (6, '#telegram-token', 'telegram/settings'),
])
@pytest.mark.parametrize('move_away', [False, True])
def test_refresh_returns_keyboard_to_the_field_unless_user_moved(window, view, field, endpoint, move_away):
    page, _, _ = window
    page.keyboard.press(f'Control+{view}')
    page.locator(field + ':enabled').wait_for()
    page.focus(field)
    if field == '#message-editor':
        page.locator(field).evaluate('el => el.setSelectionRange(2, 5)')

    def during_refresh(route):
        if move_away:
            page.focus('#theme-toggle')
        route.fallback()

    page.route(f'**/api/{endpoint}?*', during_refresh)
    with page.expect_request_finished(lambda req: f'/api/{endpoint}?' in req.url):
        page.keyboard.press('F5')
    page.locator(field + ':enabled').wait_for()
    page.wait_for_function('!state.refreshInFlight')
    expected = '#theme-toggle' if move_away else field
    assert page.locator(expected).evaluate('el => document.activeElement === el')
    if field == '#message-editor' and not move_away:
        assert page.locator(field).evaluate('el => [el.selectionStart, el.selectionEnd]') == [2, 5]


@pytest.mark.parametrize(('theme', 'width'), [
    ('light', 360), ('dark', 640),
    ('dark', 820), ('light', 1280),
])
def test_offline_home_and_reordered_recipient_draft_recover_together(window, theme, width):
    page, calls, diag = window
    page.set_viewport_size({'width': width, 'height': 650})
    page.evaluate('theme => applyTheme(theme)', theme)
    profile = diag['profiles']['items'][0]
    profile.update(target_count=2, targets=[
        {'name': name, 'url': 'https://www.tiktok.com/@' + name, 'state': {'streak_count': 5, 'ready': True}}
        for name in ('one', 'two')
    ])
    page.evaluate('refresh({full:true})')
    overview = '**/api/profile-overview?*'
    page.route(overview, lambda route: route.abort('connectionreset'))
    assert page.evaluate('syncSetup()') is False
    assert page.locator('#launch-selected').is_disabled()
    assert 'связ' in page.inner_text('#refresh-state')
    assert page.get_attribute('#home-next-step', 'data-destination') == 'retry'
    page.unroute(overview)
    page.click('#home-next-step')
    page.wait_for_function("document.documentElement.dataset.connection === 'online' && !state.refreshInFlight")
    assert 'Через' in page.inner_text('#home-status')

    page.click('[data-view="profiles"]')
    field = page.locator('.target-item').filter(has_text='one').locator('[data-streak-input]')
    field.fill('327')
    field.evaluate('el => el.scrollIntoView({block: "end"})')
    failed = '**/api/diagnostics?*'
    page.route(failed, lambda route: route.abort('connectionreset'))
    page.keyboard.press('F5')
    page.wait_for_function("document.documentElement.dataset.connection === 'offline' && !state.refreshInFlight")
    assert 'связ' in page.inner_text('#toast')
    assert field.evaluate("""el => {
        const field = el.getBoundingClientRect();
        const toast = document.querySelector('#toast').getBoundingClientRect();
        return field.right <= toast.left || field.bottom <= toast.top || field.top >= toast.bottom;
    }""")
    page.unroute(failed)
    profile['targets'].reverse()
    page.keyboard.press('F5')
    page.wait_for_function("document.documentElement.dataset.connection === 'online' && !state.refreshInFlight")
    assert not page.locator('#toast.show').count()
    assert page.locator('[data-streak-input]').first.input_value() == '5'
    assert field.input_value() == '327' and field.evaluate('el => el === document.activeElement')
    assert field.evaluate('el => el.getBoundingClientRect().bottom <= innerHeight')
    assert page.locator('[data-remove-target]').evaluate_all('els => els.map(el => el.dataset.removeTarget)') == ['0', '1']
    assert not any(method == 'POST' for method, *_ in calls)


def test_late_messages_cannot_reopen_a_removed_profile(window):
    page, _, diag = window
    page.keyboard.press('Control+3')
    editor = page.locator('#message-editor')
    page.locator('#message-editor:enabled').wait_for()
    pending = []
    page.route('**/api/profile-messages?*', lambda route: pending.append(route))
    with page.expect_request('**/api/profile-messages?*'):
        page.select_option('#message-scope', 'beta')
    page.keyboard.press('Control+2')
    page.keyboard.press('Control+3')
    assert editor.is_disabled()
    assert page.input_value('#message-scope') == 'beta'
    diag['profiles']['items'] = [p for p in diag['profiles']['items'] if p['key'] != 'beta']
    diag['profiles']['total'] = 1
    page.evaluate('refresh({full:true})')
    with page.expect_request_finished(lambda req: req == pending[0].request):
        pending[0].fulfill(json={'ok': True, 'data': {
            'profile_key': 'beta', 'text': 'old beta text', 'revision': 'beta-v1', 'source': 'personal'}})
    page.evaluate('() => new Promise(requestAnimationFrame)')
    assert len(pending) == 1
    assert editor.input_value() != 'old beta text'
    assert page.locator('#message-use-shared').is_hidden()
    assert page.locator('#message-save').is_disabled()
    assert page.locator('#message-scope').is_enabled()


def test_target_disappears_while_user_confirms_leaving_a_draft(window):
    page, calls, diag = window
    page.keyboard.press('Control+3')
    editor = page.locator('#message-editor')
    editor.fill('Shared draft')
    page.select_option('#message-scope', 'beta')
    page.locator('#confirm-dialog[open]').wait_for()
    diag['profiles']['items'] = [p for p in diag['profiles']['items'] if p['key'] != 'beta']
    diag['profiles']['total'] = 1
    page.evaluate('refresh({full:true})')
    page.click('#confirm-accept')
    page.wait_for_function('!document.querySelector("#confirm-dialog").dataset.confirming')
    assert editor.input_value() == 'Shared draft'
    assert page.input_value('#message-scope') == ''
    assert page.locator('#message-save').is_enabled()
    assert not [path for _, path, _ in calls if path == '/api/profile-messages']


@pytest.mark.parametrize('saving', [False, True])
def test_removed_profile_keeps_only_its_unsaved_draft_for_copying(window, saving):
    page, calls, diag = window
    page.keyboard.press('Control+3')
    page.select_option('#message-scope', 'beta')
    editor = page.locator('#message-editor')
    editor.fill('Draft for beta')
    pending = []
    if saving:
        page.route('**/api/profile-messages', lambda route: pending.append(route))
        with page.expect_request('**/api/profile-messages'):
            page.click('#message-save')
        assert pending[0].request.post_data_json['profile_key'] == 'beta'
    diag['profiles']['items'] = [p for p in diag['profiles']['items'] if p['key'] != 'beta']
    diag['profiles']['total'] = 1
    page.evaluate('refresh({full:true})')
    if saving:
        with page.expect_request_finished(lambda req: req == pending[0].request):
            pending[0].fulfill(json={'ok': True, 'data': {
                'profile_key': 'beta', 'text': 'old beta text', 'revision': 'beta-v2', 'source': 'personal'}})
    page.locator('#message-scope:enabled').wait_for()
    assert editor.input_value() == 'Draft for beta'
    assert editor.is_enabled() and not editor.is_editable()
    assert page.locator('#message-save').is_disabled()
    assert page.locator('#message-next').is_hidden()
    assert 'черновик' in page.inner_text('#message-editor-state').lower()
    page.select_option('#message-scope', 'alpha')
    page.locator('#confirm-dialog[open]').wait_for()
    page.keyboard.press('Escape')
    page.wait_for_function('document.querySelector("#message-scope").value === "beta"')
    assert editor.input_value() == 'Draft for beta'
    page.select_option('#message-scope', 'alpha')
    page.click('#confirm-accept')
    page.wait_for_function('document.querySelector("#message-editor").value === "Own text"')
    assert editor.is_editable()
    assert page.input_value('#message-scope') == 'alpha'
    assert not [path for method, path, _ in calls if method != 'GET']


@pytest.mark.parametrize(('scope', 'decision', 'width'), [
    ('', 'keep', 1280), ('beta', 'keep', 420), ('beta', 'load', 980),
])
def test_dirty_refresh_compares_revisions_and_waits_for_explicit_choice(window, scope, decision, width):
    page, _, _ = window
    page.set_viewport_size({'width': width, 'height': 720})
    page.evaluate('t => applyTheme(t)', 'light' if width == 420 else 'dark')
    page.keyboard.press('Control+3')
    if scope:
        page.select_option('#message-scope', scope)
    editor = page.locator('#message-editor')
    editor.fill('Local draft')
    endpoint = 'profile-messages' if scope else 'message-pool'
    writes = []

    def external(route):
        data = {'revision': 'external', 'text': 'New version <b>safe</b>', 'profile_key': scope, 'source': 'personal'}
        if route.request.method == 'POST':
            writes.append(route.request.post_data_json)
            data.update(text=writes[-1]['text'], revision='saved', cancelled_jobs=int(bool(scope)))
        route.fulfill(json={'ok': True, 'data': data})

    page.route('**/api/' + endpoint + '**', external)
    page.keyboard.press('F5')
    page.locator('#message-comparison').wait_for()
    assert editor.input_value() == 'Local draft'
    assert page.input_value('#message-stored') == 'New version <b>safe</b>'
    assert page.locator('#message-save').is_disabled()
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth+1')
    assert not writes
    if decision == 'load':
        page.click('#message-load-stored')
        page.keyboard.press('Escape')
        page.locator('#confirm-dialog[open]').wait_for(state='hidden')
        assert editor.input_value() == 'Local draft' and page.is_visible('#message-comparison')
        page.click('#message-load-stored')
        page.click('#confirm-accept')
        page.locator('#message-comparison').wait_for(state='hidden')
        assert editor.input_value() == 'New version <b>safe</b>'
        assert page.is_disabled('#message-save') and not writes
    else:
        editor.evaluate("e => e.setSelectionRange(1, 5, 'backward')")
        page.locator('#message-keep-draft').press('Enter')
        assert editor.input_value() == 'Local draft' and not writes
        assert editor.evaluate('e => [e.matches(":focus"), e.selectionStart, e.selectionEnd, e.selectionDirection]') == [
            True, 1, 5, 'backward']
        page.click('#message-save')
        page.wait_for_function("document.querySelector('#message-editor-state').textContent.startsWith('Сохранено')")
        assert len(writes) == 1
        assert writes[0]['revision'] == 'external' and writes[0]['profile_key'] == scope
        assert writes[0]['text'] == 'Local draft'
        if scope:
            assert 'очеред' in page.inner_text('#message-editor-state')


@pytest.mark.parametrize('scope', ['', 'beta'])
def test_message_save_lost_reply_can_be_verified_without_repeating_post(window, scope):
    page, _, _ = window
    page.keyboard.press('Control+3')
    if scope:
        page.select_option('#message-scope', scope)
    editor = page.locator('#message-editor')
    editor.fill('New draft')
    writes = []

    def lost_reply(route):
        if route.request.method == 'POST':
            writes.append(route.request.post_data_json)
            route.abort('connectionfailed')
        else:
            route.fulfill(json={'ok': True, 'data': {'text': 'New draft' if scope else 'New draft\n',
                          'profile_key': scope, 'source': 'personal', 'revision': 'saved'}})

    page.route('**/api/' + ('profile-messages' if scope else 'message-pool') + '**', lost_reply)
    page.click('#message-save')
    page.locator('#message-compare').wait_for()
    assert editor.input_value() == 'New draft'
    page.click('#message-compare')
    page.wait_for_function("document.querySelector('#message-editor-state').textContent.includes('уже сохранён')")
    assert page.is_disabled('#message-save') and page.is_hidden('#message-comparison')
    assert len(writes) == 1 and page.evaluate('state.messageRevision') == 'saved'


def test_profile_disappears_during_message_comparison(window):
    page, calls, diag = window
    page.keyboard.press('Control+3')
    page.select_option('#message-scope', 'beta')
    editor = page.locator('#message-editor')
    editor.fill('Local draft')
    pending = []
    page.route('**/api/profile-messages?*', lambda r: pending.append(r))
    with page.expect_request('**/api/profile-messages?*'):
        page.keyboard.press('F5')
    page.locator('#message-scope:disabled').wait_for()
    diag['profiles']['items'] = [p for p in diag['profiles']['items'] if p['key'] != 'beta']
    diag['profiles']['total'] = 1
    page.wait_for_function('!state.refreshInFlight')
    page.evaluate('refresh({full:true})')
    pending[0].fulfill(json={'ok': True, 'data': {'profile_key': 'beta', 'text': 'Private old profile',
                                                 'revision': 'late', 'source': 'personal'}})
    page.locator('#message-scope:enabled').wait_for()
    assert editor.input_value() == 'Local draft' and not editor.is_editable()
    assert not page.input_value('#message-stored')
    assert page.is_hidden('#message-comparison') and page.is_disabled('#message-save')
    assert not [path for method, path, _ in calls if method != 'GET']


def test_compare_offline_retry_preserves_draft_and_ctrl_s_only_saves_once(window):
    page, calls, _ = window
    page.keyboard.press('Control+3')
    editor = page.locator('#message-editor')
    editor.fill('Preserve draft')
    page.route('**/api/message-pool?*', lambda r: r.abort('connectionfailed'))
    page.keyboard.press('F5')
    page.locator('#message-compare').wait_for()
    assert editor.input_value() == 'Preserve draft' and editor.is_editable()
    page.unroute('**/api/message-pool?*')
    page.click('#message-compare')
    page.locator('#message-editor:enabled').wait_for()
    assert editor.input_value() == 'Preserve draft' and page.is_hidden('#message-comparison')
    editor.press('Control+s')
    page.wait_for_function("document.querySelector('#message-editor-state').textContent === 'Сохранено'")
    editor.press('Control+s')
    assert [path for method, path, _ in calls if method == 'POST'] == ['/api/message-pool']


@pytest.mark.parametrize('flow', ['empty', 'lost', 'offline', 'changed'])
def test_return_to_shared_previews_real_pool_and_preserves_draft_on_failure(window, flow):
    page, _, _ = window
    page.set_viewport_size({'width': 420, 'height': 820})
    page.keyboard.press('Control+3')
    page.select_option('#message-scope', 'beta')
    editor = page.locator('#message-editor')
    editor.fill('Local notes')
    writes = []
    pool = ' # blank\n\n' if flow == 'empty' else 'One\nTwo\n# comment\nOne'

    def profile(route):
        if route.request.method == 'POST':
            writes.append(route.request.post_data_json)
            if flow == 'changed':
                return route.fulfill(status=400, json={'ok': False, 'error': 'Общий набор изменился.'})
            return route.abort('connectionreset')
        if flow == 'offline':
            return route.abort('connectionreset')
        route.fulfill(json={'ok': True, 'data': {'profile_key': 'beta', 'source': 'shared',
                      'text': 'One\nTwo', 'revision': 'applied'}})

    page.route('**/api/profile-messages**', profile)
    page.route('**/api/message-pool?*', lambda r: r.fulfill(json={'ok': True, 'data': {
        'text': pool, 'revision': 'preview'}}))
    page.click('#message-use-shared')
    status = page.locator('#message-editor-state')
    if flow == 'empty':
        page.get_by_text('В общем наборе нет сообщений.', exact=False).first.wait_for(timeout=1500)
        assert not writes and page.is_hidden('#confirm-dialog')
        assert editor.input_value() == 'Local notes'
        return
    page.wait_for_selector('#confirm-dialog[open]')
    label = page.inner_text('#confirm-message')
    assert 'beta' in label and '2' in label and 'черновик' in label.lower()
    assert not page.evaluate('document.documentElement.scrollWidth > window.innerWidth')
    page.click('#confirm-accept')
    page.wait_for_selector('#message-editor:enabled')
    if flow == 'offline':
        page.wait_for_selector('#message-compare')
        assert editor.input_value() == 'Local notes'
        assert page.is_disabled('#message-save') and page.is_disabled('#message-use-shared')
        flow = 'lost'
        page.click('#message-compare')
    if flow == 'lost':
        page.wait_for_function('state.messageRevision === "applied"')
        assert editor.input_value() == 'One\nTwo'
        assert 'общий набор' in status.inner_text().lower()
        assert page.is_disabled('#message-save') and page.is_hidden('#message-use-shared')
    else:
        assert editor.input_value() == 'Local notes' and page.is_enabled('#message-save')
        assert 'изменился' in status.inner_text()
    assert len(writes) == 1 and writes[0]['shared_revision'] == 'preview'
    assert writes[0]['profile_key'] == 'beta' and writes[0]['use_shared'] is True


def test_lost_personal_save_recognizes_normalized_lines_without_another_write(window):
    page, _, _ = window
    page.keyboard.press('Control+3')
    page.select_option('#message-scope', 'beta')
    editor = page.locator('#message-editor')
    editor.fill(' First \nFirst\n# Comment\n\nSecond')
    writes = []

    def lost_reply(route):
        if route.request.method == 'POST':
            writes.append(route.request.post_data_json)
            return route.abort('connectionreset')
        route.fulfill(json={'ok': True, 'data': {'text': 'First\nSecond',
                      'profile_key': 'beta', 'source': 'personal', 'revision': 'saved'}})

    page.route('**/api/profile-messages**', lost_reply)
    page.click('#message-save')
    page.wait_for_selector('#message-compare')
    assert page.is_disabled('#message-save')
    editor.press('Control+s')
    page.click('#message-compare')
    page.wait_for_function('state.messageRevision === "saved"')
    assert len(writes) == 1
    assert page.is_hidden('#message-comparison') and page.is_disabled('#message-save')
    assert editor.input_value() == 'First\nSecond'


@pytest.mark.parametrize('flow', ['lost', 'unknown', 'queue_locked', 'refresh'])
def test_remove_recipient_reports_saved_changes_without_reposting(window, flow):
    page, _, diag = window
    profile = diag['profiles']['items'][0]
    profile.update(target_count=1, targets=[{'name': 'Alice', 'url': 'https://www.tiktok.com/@alice'}])
    page.evaluate('refresh({full:true})')
    page.click('[data-view="profiles"]')
    writes = []

    def remove(route):
        writes.append(route.request.post_data_json)
        if flow != 'unknown':
            profile.update(target_count=0, targets=[])
        if flow in {'lost', 'unknown'}:
            return route.abort('connectionreset')
        route.fulfill(json={'ok': True, 'data': {'removed': True, 'queue_update_failed': flow == 'queue_locked'}})

    page.route('**/api/target-action', remove)
    if flow == 'refresh':
        page.route('**/api/diagnostics?*', lambda r: r.abort('connectionreset'))
    page.click('[data-remove-target]')
    page.click('#confirm-accept')
    notice = {'lost': 'больше нет', 'unknown': 'не подтверждено', 'queue_locked': 'Не удалось обновить очередь',
              'refresh': 'Обновите список адресатов'}[flow]
    page.wait_for_function('t => document.querySelector("#toast").textContent.includes(t)', arg=notice)
    assert len(writes) == 1 and writes[0]['profile_key'] == 'alpha'
    if flow == 'refresh':
        assert page.is_hidden('#targets-list')
    else:
        assert page.locator('.target-item').count() == int(flow == 'unknown')


@pytest.mark.parametrize(('theme', 'width'), [('dark', 420), ('light', 1160)])
def test_queue_warning_is_visible_after_saving_and_opens_affected_profile(window, theme, width):
    page, _, _ = window
    page.set_viewport_size({'width': width, 'height': 660})
    page.evaluate('t=>applyTheme(t)', theme)
    page.keyboard.press('Control+3')
    page.select_option('#message-scope', 'beta')
    page.fill('#message-editor', 'Edited')
    page.route('**/api/profile-messages', lambda route: route.fulfill(json={'ok': True, 'data': {
        'profile_key': 'beta', 'text': 'Edited', 'source': 'personal', 'revision': 'saved',
        'queue_update_failed': True}}))
    page.click('#message-save')
    note = page.locator('#message-queue-note')
    note.wait_for(timeout=1500)
    assert 'Не удалось обновить очередь' in note.inner_text()
    page.wait_for_function("""() => {
        const notice = document.querySelector('#message-queue-note');
        if (notice.getAnimations().length) return false;
        const rect = notice.getBoundingClientRect();
        const top = parseFloat(getComputedStyle(document.documentElement).scrollPaddingTop) || 0;
        return rect.top >= top && rect.bottom <= innerHeight;
    }""")
    assert page.input_value('#message-editor') == 'Edited'
    assert page.is_disabled('#message-save') and page.is_hidden('#message-next')
    page.fill('#message-editor', 'New draft')
    assert 'предыдущем сохранении' in note.inner_text()
    assert page.is_enabled('#message-save')
    assert not page.evaluate('document.documentElement.scrollWidth > window.innerWidth')
    note.get_by_role('button', name='Открыть очередь').click()
    assert page.evaluate('state.selectedProfileKey') == 'beta'
    assert page.locator('#view-profiles').is_visible()
    assert page.evaluate('state.launchProfileKey') == 'alpha'
    page.click('[data-view="messages"]')
    assert page.input_value('#message-scope') == 'beta'
    assert page.input_value('#message-editor') == 'New draft'
