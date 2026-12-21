"""Check the profile and message editors with the isolated desktop fixture."""
import pytest

from tests import BROWSERS
from tests.support.desktop import desktop_page
from yara_app.profile_settings import message_pool_stats

pytestmark = pytest.mark.skipif(not BROWSERS.exists(), reason='local Chromium not installed')


@pytest.fixture
def editor_page(monkeypatch):
    monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(BROWSERS))
    with desktop_page() as (page, calls, diag):
        page.evaluate('refresh({ full: true })')
        yield page, diag
        assert not any(method == 'POST' for method, *_ in calls)


def test_target_drafts_are_private_to_the_selected_profile(editor_page):
    page, diag = editor_page
    page.click('[data-view="profiles"]')
    page.fill('#new-target-name', 'First')
    page.fill('#new-target-url', '@first')
    page.click('[data-profile-select="beta"]')
    assert page.input_value('#new-target-name') == page.input_value('#new-target-url') == ''
    page.fill('#new-target-name', 'Second')
    page.click('[data-profile-select="alpha"]')
    assert page.input_value('#new-target-name') == 'First'
    assert page.input_value('#new-target-url') == '@first'
    profile = diag['profiles']['items'].pop()
    page.evaluate('refresh({ full: true })')
    diag['profiles']['items'].append(profile)
    page.evaluate('refresh({ full: true })')
    page.click('[data-profile-select="beta"]')
    assert page.input_value('#new-target-name') == ''


def test_unchanged_profile_cannot_replace_shared_text_or_cancel_a_queued_job(editor_page):
    page, _ = editor_page
    page.route('**/api/profile-messages?profile_key=beta*', lambda r: r.fulfill(json={
        'ok': True, 'data': {'source': 'shared', 'text': 'Общий текст', 'revision': 'v1', 'profile_key': 'beta'}}))
    page.click('[data-view="messages"]')
    page.select_option('#message-scope', 'beta')
    page.locator('#message-editor:enabled').wait_for()
    assert page.is_hidden('#message-use-shared')
    assert page.is_disabled('#message-save')
    page.fill('#message-editor', 'Другой текст')
    assert page.is_enabled('#message-save')
    page.fill('#message-editor', 'Общий текст\nОбщий текст')
    page.click('#message-normalize')
    assert page.is_disabled('#message-save')
    assert not page.evaluate('state.messageDirty')
    page.select_option('#message-scope', 'alpha')
    page.locator('#message-use-shared').wait_for(timeout=3000)
    assert page.is_disabled('#message-save')


def test_cleaning_messages_retains_repeated_comments(editor_page):
    page, _ = editor_page
    page.click('[data-view="messages"]')
    page.fill('#message-editor', '\ufeff# group\nFirst\nFirst\n\n# group\nSecond')
    page.click('#message-normalize')
    assert page.input_value('#message-editor') == '# group\nFirst\n# group\nSecond'


def test_draft_stats_match_saved_stats_and_stay_with_editor(editor_page):
    page, diag = editor_page
    page.click('[data-view="messages"]')
    page.locator('#message-editor:enabled').wait_for()
    for raw in ['', 'a\n\n# test\n', '🙂\n🙂\nтест\n', 'hi\n🙂ж\n', '\n\n\n', '\ufeff\ufeff# header\rhello\u2028hello\r# note\n\nworld']:
        displayed = page.evaluate('text => messageStatsFromText(text)', raw)
        assert displayed == message_pool_stats(raw)
    diag['message_pool_details'] = {'sample': ['Different list']}
    page.evaluate('refresh({ full: true })')
    assert page.locator('#message-sample').inner_text() == page.input_value('#message-editor') == 'Shared text'


@pytest.mark.parametrize('change', ['refresh', 'server', 'dialog'])
def test_external_streak_change_requires_fresh_confirmation(editor_page, change):
    page, diag = editor_page
    page.set_default_timeout(3500)
    page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
    target = {'name': 'demo', 'url': '@demo', 'state': {'streak_count': 5, 'ready': True}}
    diag['profiles']['items'][0].update(targets=[target], target_count=1)
    sent = []

    def save(route):
        data = route.request.post_data_json
        sent.append(data)
        if data['expected_streak'] != target['state']['streak_count']:
            route.fulfill(json={'ok': False, 'error': 'Серия уже изменилась.'})
            return
        target['state']['streak_count'] = data['value']
        route.fulfill(json={'ok': True, 'data': {'value': data['value']}})

    page.route('**/api/target-action', save)
    page.evaluate('refresh({full:true})')
    page.click('[data-view="profiles"]')
    field = page.locator('[data-streak-input]')
    button = page.locator('[data-target-action="set_streak"]')
    field.fill('12')
    target['state']['streak_count'] = 7
    if change == 'server':
        button.click()
        page.wait_for_function('document.querySelector("[data-streak-input]").defaultValue === "7"')
        assert sent.pop()['expected_streak'] == 5
    else:
        page.evaluate('refresh({full:true})')
    assert field.input_value() == '12' and '7' in page.inner_text('.streak-draft')
    button.click()
    dialog = page.locator('#confirm-dialog')
    dialog.wait_for()
    assert '7' in dialog.inner_text() and '12' in dialog.inner_text()
    if change == 'dialog':
        target['state']['streak_count'] = 9
        page.evaluate('refresh({full:true})')
        page.click('#confirm-accept')
    else:
        page.keyboard.press('Escape')
    page.wait_for_function('!document.querySelector("[data-target-action=set_streak]").disabled')
    assert not sent and field.input_value() == '12'
    button.click()
    page.click('#confirm-accept')
    page.wait_for_function('document.querySelector(".streak-draft").hidden')
    assert len(sent) == 1 and sent[0]['expected_streak'] == (9 if change == 'dialog' else 7)
    assert target['state']['streak_count'] == 12


@pytest.mark.parametrize('draft', ['5', '7'])
def test_streak_save_keeps_next_edit_even_if_it_equals_the_previous_value(editor_page, draft):
    page, diag = editor_page
    page.set_default_timeout(4000)
    page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
    pending = []
    page.route('**/api/target-action', lambda route: pending.append(route))
    target = {'name': 'demo', 'url': '@demo', 'state': {'streak_count': 5, 'ready': True}}
    diag['profiles']['items'][0].update(targets=[target], target_count=1)
    page.evaluate('refresh({full:true})')
    page.click('[data-view="profiles"]')
    field = page.locator('[data-streak-input]')
    field.fill('6')
    with page.expect_request('**/api/target-action'):
        page.click('[data-target-action="set_streak"]')
    assert pending[0].request.post_data_json['profile_url'] == '@demo'
    field.fill(draft)
    target['state']['streak_count'] = 6
    pending[0].fulfill(json={'ok': True, 'data': {'value': 6}})
    page.wait_for_function('!document.querySelector("[data-target-action=set_streak]").disabled')
    assert field.input_value() == draft
    assert field.evaluate('el => document.activeElement === el && el.defaultValue === "6"')
    assert page.locator('.streak-draft').is_visible()
    field.fill('6')
    assert page.locator('.streak-draft').is_hidden()


def test_diagnostics_update_the_open_recipient_panel_and_preserve_unmodified_rows(editor_page):
    page, diag = editor_page
    diag['profiles']['items'][1]['targets'] = [{'name': 'Second', 'state': {'ready': True, 'streak_count': 3}}]
    page.evaluate('refresh({ full: true })')
    page.click('[data-view="profiles"]')
    page.click('[data-view="diagnostics"]')
    page.locator('[data-check-action="messages"]').wait_for()
    page.evaluate("""() => renderAppChecks({...state.diagnosticReport, profile_key: "beta",
        checks: [{action: "profiles", status: "warning"}]})""")
    page.click('[data-check-action="profiles"]')
    assert page.inner_text('#target-profile-caption') == 'beta'
    assert page.locator('#add-target-form').get_attribute('data-profile') == 'beta'
    streak = page.locator('[data-streak-input]')
    streak.fill('9')
    page.evaluate('refresh({ full: true })')
    assert streak.input_value() == '9'
    assert streak.evaluate('field => document.activeElement === field')
    streak.fill('')
    page.click('[data-target-action="set_streak"]')
    assert not streak.evaluate('field => field.checkValidity()')


@pytest.mark.parametrize(('width', 'theme'), [(420, 'dark'), (980, 'light'), (1280, 'dark')])
def test_editor_panels_fit_and_keep_main_actions_near_text(editor_page, width, theme, tmp_path):
    page, diag = editor_page
    page.set_viewport_size({'width': width, 'height': 820})
    page.evaluate('theme => applyTheme(theme)', theme)
    for profile in diag['profiles']['items']:
        profile.update(supports_enabled=True, target_count=1, targets=[
            {'name': 'Маша', 'url': 'https://www.tiktok.com/@masha', 'state': {'streak_count': 17, 'ready': True}}
        ])
    page.evaluate('refresh({ full: true })')
    page.click('[data-view="profiles"]')
    if width >= 980:
        assert page.locator('#profiles-list').bounding_box()['x'] < page.locator('#targets-list').bounding_box()['x']
    page.screenshot(path=str(tmp_path / 'profiles.png'), full_page=True, animations='disabled')
    diag['profiles']['items'][0]['label'] = 'Profile' * 40
    page.evaluate('refresh({ full: true })')
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    page.click('[data-view="messages"]')
    page.fill('#message-editor', 'Привет!\nКак дела?\nХорошего дня!\n\n# Друзьям\nПривет!\n')
    if width >= 980:
        save = page.locator('#message-save').bounding_box()
        assert save['y'] + save['height'] <= 820
    page.screenshot(path=str(tmp_path / 'messages.png'), full_page=True, animations='disabled')
    page.fill('#message-editor', 'x' * 500)
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
