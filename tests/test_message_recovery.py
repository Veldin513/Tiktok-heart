"""Message editor recovery in local Chromium with synthetic responses only."""

import pytest
from playwright.sync_api import expect
from test_desktop_profile_flow import WEB, desktop_page


@pytest.fixture(params=['light', 'dark'])
def editor_window(request, monkeypatch):
    browsers = WEB.parents[1] / '.playwright-browsers'
    if not browsers.exists():
        pytest.skip('local Chromium not installed')
    monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(browsers))
    with desktop_page() as (page, calls, _):
        page.set_default_timeout(3500)
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        page.evaluate('t => { state.autoRefresh = false; applyTheme(t); }', request.param)
        page.keyboard.press('Control+3')
        page.select_option('#message-scope', 'beta')
        expect(page.locator('#message-editor')).to_have_value('Own text')
        yield page
        assert not [path for method, path, _ in calls if method == 'POST']


def personal(text, revision):
    return {'ok': True, 'data': {'profile_key': 'beta', 'source': 'personal', 'text': text, 'revision': revision}}


def test_undo_after_lost_save_remains_a_draft_while_switching_profiles(editor_window):
    page = editor_window
    editor = page.locator('#message-editor')
    writes = []

    def save(route):
        if route.request.method == 'POST':
            writes.append(route.request.post_data_json)
            return route.abort('connectionreset')
        route.fulfill(json=personal('Sent edit', 'new'))

    page.route('**/api/profile-messages**', save)
    editor.fill('Sent edit')
    page.click('#message-save')
    page.locator('#message-compare').wait_for()
    editor.fill('Own text')
    page.click('#message-compare')
    expect(page.locator('#message-stored')).to_have_value('Sent edit')
    page.select_option('#message-scope', 'alpha')
    expect(page.locator('#confirm-dialog')).to_be_visible(timeout=1200)
    page.keyboard.press('Escape')
    expect(page.locator('#message-scope')).to_have_value('beta')
    expect(editor).to_have_value('Own text')
    page.click('#message-keep-draft')
    expect(page.locator('#message-save')).to_be_enabled()
    assert len(writes) == 1


@pytest.mark.parametrize('reply', ['lost', 'truncated'])
def test_failed_switch_to_shared_does_not_claim_personal_text_was_saved(editor_window, reply):
    page = editor_window
    writes = []

    def unchanged(route):
        if route.request.method == 'POST':
            writes.append(route.request.post_data_json)
            if reply == 'truncated':
                return route.fulfill(body='{"ok":true,', content_type='application/json')
            return route.abort('connectionreset')
        route.fulfill(json=personal('Own text', 'rev-beta'))

    page.route('**/api/profile-messages**', unchanged)
    page.click('#message-use-shared')
    page.click('#confirm-accept')
    expect(page.locator('#message-use-shared')).to_be_enabled()
    assert 'личный набор' in page.inner_text('#message-editor-state').lower()
    assert page.input_value('#message-editor') == 'Own text'
    assert len(writes) == 1 and writes[0]['use_shared']


@pytest.mark.parametrize('reply', ['incomplete', 'truncated', 'missing_profile', 'other_text'])
def test_incomplete_save_reply_requires_comparison_without_losing_text(editor_window, reply):
    page = editor_window
    editor = page.locator('#message-editor')
    writes = []

    def incomplete(route):
        if route.request.method == 'GET':
            return route.fulfill(json=personal('My draft', 'new'))
        writes.append(route.request.post_data_json)
        if reply == 'truncated':
            return route.fulfill(body='{"ok":true,', content_type='application/json')
        data = personal('Other text' if reply == 'other_text' else 'My draft', 'new')
        if reply == 'incomplete':
            del data['data']['text']
        if reply == 'missing_profile':
            del data['data']['profile_key']
        route.fulfill(json=data)

    page.route('**/api/profile-messages**', incomplete)
    editor.fill('My draft')
    page.click('#message-save')
    page.locator('#message-editor:enabled').wait_for()
    assert editor.input_value() == 'My draft'
    assert page.is_disabled('#message-save')
    page.click('#message-compare')
    expect(page.locator('#message-editor-state')).to_contain_text('уже сохранён')
    assert len(writes) == 1


def test_delayed_profile_response_cannot_mask_failed_shared_load(editor_window):
    page = editor_window
    pending = []
    page.route('**/api/profile-messages?*', lambda route: pending.append(route))
    page.route('**/api/message-pool?*', lambda route: route.fulfill(
        json={'ok': True, 'data': {'revision': 'broken'}}), times=1)
    with page.expect_request('**/api/profile-messages?*'):
        page.select_option('#message-scope', 'alpha')
    page.select_option('#message-scope', '')
    editor = page.locator('#message-editor')
    status = page.locator('#message-editor-state')
    expect(status).not_to_have_text('Загрузка…')
    with page.expect_request_finished(lambda request: request == pending[0].request):
        pending[0].fulfill(json={'ok': True, 'data': {
            'profile_key': 'alpha', 'source': 'personal', 'text': 'Old alpha text', 'revision': 'rev-alpha'}})
    assert 'Не удалось загрузить' in status.inner_text()
    assert editor.is_disabled() and not editor.input_value()
    page.keyboard.press('F5')
    expect(editor).to_have_value('Shared text')
    expect(editor).to_be_editable()


def test_undo_unconfirmed_shared_edit_requires_consent_before_switching(editor_window):
    page = editor_window
    page.select_option('#message-scope', '')
    editor = page.locator('#message-editor')
    expect(editor).to_have_value('Shared text')
    writes = []

    def incomplete(route):
        if route.request.method == 'POST':
            writes.append(route.request.post_data_json)
            return route.fulfill(json={'ok': True, 'data': {'count': 1}})
        route.fulfill(json={'ok': True, 'data': {'text': 'New shared text\n', 'revision': 'saved'}})

    page.route('**/api/message-pool**', incomplete)
    editor.fill('New shared text')
    page.click('#message-save')
    page.locator('#message-compare').wait_for()
    editor.fill('Shared text')
    page.select_option('#message-scope', 'beta')
    expect(page.locator('#confirm-dialog')).to_be_visible()
    page.keyboard.press('Escape')
    expect(page.locator('#message-scope')).to_have_value('')
    page.click('#message-compare')
    expect(page.locator('#message-stored')).to_have_value('New shared text\n')
    expect(editor).to_have_value('Shared text')
    assert len(writes) == 1 and writes[0]['revision'] == 'original'


def test_profile_load_requires_matching_profile_and_known_source(editor_window):
    page = editor_window
    data = personal('Do not show', 'new')
    del data['data']['profile_key']
    page.route('**/api/profile-messages?*', lambda route: route.fulfill(json=data))
    for missing in ('profile_key', 'source'):
        if missing == 'source':
            data['data']['profile_key'] = 'beta'
            del data['data']['source']
        with page.expect_response('**/api/profile-messages?*'):
            page.click('#refresh-button')
        expect(page.locator('#message-editor-state')).to_contain_text('Не удалось загрузить')
        expect(page.locator('#message-editor')).to_have_value('')
        assert page.is_disabled('#message-save') and page.is_disabled('#message-editor')
        assert page.is_hidden('#message-source-type')


def test_keyboard_save_interrupted_then_verified_without_losing_focus(editor_window):
    page = editor_window
    page.set_viewport_size(dict(width=490, height=340))
    writes = []

    def interrupted(route):
        if route.request.method == 'POST':
            writes.append(route.request.post_data_json)
            return route.abort('connectionreset')
        route.fulfill(json=personal('Hello', 'saved'))

    page.route('**/api/profile-messages**', interrupted)
    editor = page.locator('#message-editor')
    editor.fill('Hello')
    page.focus('#message-save')
    page.keyboard.press('Enter')
    compare = page.locator('#message-compare')
    expect(compare).to_be_focused(timeout=1400)
    expect(compare).to_be_in_viewport(ratio=1)
    status = page.locator('#message-editor-state')
    expect(status).to_be_in_viewport(ratio=1)
    expect(status).to_contain_text('не подтверждено')
    page.keyboard.press('Enter')
    expect(editor).to_be_focused(timeout=1400)
    expect(editor).to_be_in_viewport()
    expect(status).to_have_text('Текст уже сохранён')
    expect(status).to_be_in_viewport(ratio=1)
    expect(page.locator('#toast')).to_be_hidden(timeout=500)
    assert len(writes) == 1


def test_late_shared_preview_does_not_open_confirmation_in_another_section(editor_window):
    page = editor_window
    pending = []
    page.route('**/api/message-pool**', lambda route: pending.append(route))
    with page.expect_request('**/api/message-pool**'):
        page.click('#message-use-shared')
    page.keyboard.press('Control+1')
    page.focus('#launch-profile')
    pending[0].fulfill(json={'ok': True, 'data': {'revision': 's1', 'text': 'Shared text'}})
    page.wait_for_function("""!document.querySelector('#message-scope').disabled ||
                              document.querySelector('#confirm-dialog').open""")
    expect(page.locator('#confirm-dialog')).to_be_hidden(timeout=500)
    expect(page.locator('#launch-profile')).to_be_focused()
    page.keyboard.press('Control+3')
    expect(page.locator('#message-editor')).to_have_value('Own text')
    expect(page.locator('#message-use-shared')).to_be_enabled()


def test_save_error_after_moving_focus_does_not_scroll_away_from_current_control(editor_window):
    page = editor_window
    page.set_viewport_size(dict(width=490, height=340))
    pending = []
    page.route('**/api/profile-messages**', lambda route: pending.append(route))
    page.fill('#message-editor', 'Still drafting')
    with page.expect_request('**/api/profile-messages**'):
        page.keyboard.press('Control+s')
    page.focus('#theme-toggle')
    expect(page.locator('#theme-toggle')).to_be_in_viewport()
    pending[0].abort('connectionreset')
    page.locator('#message-compare').wait_for()
    expect(page.locator('#theme-toggle')).to_be_focused()
    expect(page.locator('#theme-toggle')).to_be_in_viewport(timeout=500)
    expect(page.locator('#message-editor')).to_have_value('Still drafting')


def test_save_reply_before_browser_moves_focus_off_disabled_button(editor_window):
    page = editor_window
    page.fill('#message-editor', 'Fast reply')
    page.evaluate("""() => {
        // A local response can arrive before Chromium has blurred the disabled save button.
        const save = document.querySelector('#message-save');
        const original = window.fetch;
        window.fetch = async (url, opts) => {
            if (!url.startsWith('/api/profile-messages')) return original(url, opts);
            if (opts?.method === 'POST') return new Response('{');
            return new Response(JSON.stringify({ok:true, data:{
                profile_key:'beta', text:'Fast reply', revision:'new', source:'personal'
            }}));
        };
        save.focus();
        save.click();
    }""")
    compare = page.locator('#message-compare')
    expect(compare).to_be_focused(timeout=1000)
    compare.evaluate('button => button.click()')
    expect(page.locator('#message-editor')).to_be_focused(timeout=1000)
    expect(page.locator('#message-editor-state')).to_have_text('Текст уже сохранён')
