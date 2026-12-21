"""Recipient edits in Chromium with temporary profiles and intercepted local API calls."""
import pytest
from test_desktop_profile_flow import WEB, desktop_page

pytestmark = pytest.mark.skipif(not (WEB.parents[1] / '.playwright-browsers').exists(), reason='local Chromium not installed')


@pytest.fixture(params=['light', 'dark'])
def recipients(monkeypatch, request):
    monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(WEB.parents[1] / '.playwright-browsers'))
    with desktop_page() as (page, calls, diag):
        page.set_default_timeout(4000)
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        page.evaluate('theme => { state.autoRefresh = false; applyTheme(theme); }', request.param)
        if request.param == 'dark':
            page.set_viewport_size({'width': 420, 'height': 720})
        profiles = diag['profiles']['items']
        for profile in profiles:
            profile.update(target_count=1, targets=[
                {'name': 'demo', 'url': 'https://www.tiktok.com/@demo', 'state': {'streak_count': 5, 'ready': True}}
            ])
        page.evaluate('refresh({full:true})')
        page.click('[data-view="profiles"]')
        yield page, profiles
        assert not any(method == 'POST' for method, *_ in calls)


def test_streak_draft_keeps_original_profile_and_checks_changes_while_away(recipients):
    page, (alpha, _) = recipients
    field = page.locator('[data-streak-input]')
    field.fill('12')
    page.click('[data-profile-select="beta"]')
    assert field.input_value() == '5'
    field.fill('31')
    alpha['targets'][0]['state']['streak_count'] = 7
    page.evaluate('refresh({full:true})')
    page.click('[data-profile-select="alpha"]')
    assert field.input_value() == '12'
    assert '7' in page.inner_text('.streak-draft')
    page.click('[data-target-action="set_streak"]')
    page.locator('#confirm-dialog').wait_for()
    page.keyboard.press('Escape')
    page.click('[data-profile-select="beta"]')
    assert field.input_value() == '31'
    old = alpha['targets'].pop()
    page.evaluate('refresh({full:true})')
    alpha['targets'].append(old)
    page.evaluate('refresh({full:true})')
    page.click('[data-profile-select="alpha"]')
    assert field.input_value() == '7'
    assert page.locator('.streak-draft').is_hidden()


@pytest.mark.parametrize('reply', ['saved', 'lost'])
def test_pending_streak_follows_recipient_and_never_reposts_after_switch(recipients, reply):
    page, (alpha, _) = recipients
    pending = []
    page.route('**/api/target-action', lambda route: pending.append(route))
    field = page.locator('[data-streak-input]')
    save = page.locator('[data-target-action="set_streak"]')
    field.fill('6')
    with page.expect_request('**/api/target-action'):
        save.click()
    field.fill('5')  # Deliberately change back while the earlier value is still in flight.
    page.click('[data-profile-select="beta"]')
    assert save.is_enabled()
    page.click('[data-profile-select="alpha"]')
    assert save.is_disabled()
    assert field.input_value() == '5'
    save.evaluate('button => button.click()')
    alpha['targets'][0]['state']['streak_count'] = 6
    if reply == 'lost':
        pending[0].abort('connectionreset')
    else:
        pending[0].fulfill(json={'ok': True, 'data': {'value': 6}})
    page.wait_for_function('!document.querySelector("[data-target-action=set_streak]").disabled')
    assert field.input_value() == '5' and field.evaluate('el => el.defaultValue') == '6'
    assert page.locator('.streak-draft').is_visible()
    assert len(pending) == 1


def test_lost_reply_waits_for_a_read_started_after_the_save(recipients):
    page, (alpha, _) = recipients
    reads, posts = [], []
    page.route('**/api/target-action', lambda route: posts.append(route))
    page.route('**/api/diagnostics?*', lambda route: reads.append(route), times=1)
    field = page.locator('[data-streak-input]')
    field.fill('6')
    with page.expect_request('**/api/target-action'):
        page.click('[data-target-action="set_streak"]')
    field.fill('5')
    with page.expect_request('**/api/diagnostics?*'):
        page.evaluate('() => { refresh({full:true}); }')
    posts[0].abort('connectionreset')
    page.wait_for_function('state.refreshQueuedFull')
    locked = page.is_disabled('[data-target-action="set_streak"]')
    stale = page.evaluate('state.diagnostics')
    alpha['targets'][0]['state']['streak_count'] = 6
    reads[0].fulfill(json={'ok': True, 'data': stale})
    page.wait_for_function('!state.refreshInFlight && !document.querySelector("[data-target-action=set_streak]").disabled')
    assert field.input_value() == '5'
    assert field.evaluate('el => el.defaultValue') == '6'
    assert locked and len(posts) == 1


def test_offline_after_save_keeps_next_edit_until_recipient_can_be_read(recipients):
    page, (alpha, _) = recipients
    posts = []
    page.route('**/api/target-action', lambda route: posts.append(route))
    page.route('**/api/diagnostics?*', lambda route: route.abort('connectionreset'), times=1)
    field = page.locator('[data-streak-input]')
    save = page.locator('[data-target-action="set_streak"]')
    field.fill('6')
    with page.expect_request('**/api/target-action'):
        save.click()
    field.fill('5')
    alpha['targets'][0]['state']['streak_count'] = 6
    posts[0].abort('connectionreset')
    page.wait_for_function("document.documentElement.dataset.connection === 'offline' && !state.refreshInFlight")
    page.click('[data-profile-select="beta"]')
    assert save.is_enabled()
    page.click('[data-profile-select="alpha"]')
    locked = save.is_disabled()
    assert 'Обновить' in page.inner_text('.streak-draft')
    page.evaluate('refresh({full:true})')
    assert field.input_value() == '5'
    assert field.evaluate('el => el.defaultValue') == '6'
    assert page.locator('.streak-draft').is_visible()
    assert locked and save.is_enabled() and len(posts) == 1


def test_add_recipient_wait_is_scoped_to_its_original_profile(recipients):
    page, (alpha, _) = recipients
    posts = []
    page.route('**/api/target-action', lambda route: posts.append(route))
    name = page.locator('#new-target-name')
    url = page.locator('#new-target-url')
    save = page.locator('#add-target-form button')
    name.fill('First')
    url.fill('@first')
    with page.expect_request('**/api/target-action'):
        save.click()
    name.fill('Next')
    url.fill('@next')
    page.click('[data-profile-select="beta"]')
    beta_enabled = save.is_enabled()
    name.fill('Private')
    url.fill('@private')
    page.click('[data-profile-select="alpha"]')
    assert save.is_disabled()
    page.eval_on_selector('#add-target-form', 'form => form.requestSubmit()')
    alpha['targets'].append({'name': 'First', 'url': 'https://www.tiktok.com/@first'})
    posts[0].abort('connectionreset')
    page.wait_for_function('!document.querySelector("#add-target-form button").disabled')
    assert name.input_value() == 'Next' and url.input_value() == '@next'
    assert page.locator('.target-item').count() == 2
    page.click('[data-profile-select="beta"]')
    assert name.input_value() == 'Private' and url.input_value() == '@private'
    assert beta_enabled and len(posts) == 1


@pytest.mark.parametrize('reply', ['confirmed', 'incomplete', 'changed'])
def test_acknowledged_streak_cannot_revert_to_a_cached_value(recipients, reply):
    page, (alpha, _) = recipients
    posts = []
    field = page.locator('[data-streak-input]')
    save = page.locator('[data-target-action="set_streak"]')

    def commit(route):
        posts.append(route.request.post_data_json)
        alpha['targets'][0]['state']['streak_count'] = 7 if reply == 'changed' else 6
        route.fulfill(json={'ok': True, 'data': {} if reply == 'incomplete' else {'value': 6}})

    page.route('**/api/target-action', commit)
    if reply != 'changed':
        page.route('**/api/diagnostics?*', lambda route: route.abort('connectionreset'), times=1)
    field.fill('6')
    with page.expect_request('**/api/diagnostics?*'):
        save.click()
    page.wait_for_function('!state.refreshInFlight')
    if reply == 'changed':
        assert '7' in page.inner_text('#toast')
        assert field.input_value() == '6' and field.evaluate('el => el.defaultValue') == '7'
        assert '7' in page.inner_text('.streak-draft')
    else:
        page.click('[data-profile-select="beta"]')
        assert field.input_value() == '5'
        page.click('[data-profile-select="alpha"]')
        assert field.input_value() == '6'
        if reply == 'incomplete':
            assert save.is_disabled() and 'Обновить' in page.inner_text('.streak-draft')
        else:
            assert field.evaluate('el => el.defaultValue') == '6'
            assert page.locator('.streak-draft').is_hidden()
        page.evaluate('refresh({full:true})')
        assert field.evaluate('el => el.defaultValue') == '6'
        assert save.is_enabled()
    assert len(posts) == 1


def test_update_warning_includes_streak_draft_while_another_profile_is_selected(recipients):
    page, _ = recipients
    field = page.locator('[data-streak-input]')
    original = field.input_value()
    field.fill('12')
    page.click('[data-profile-select="beta"]')
    assert page.evaluate('guardUpdateDrafts()') == 'серии'
    page.click('[data-profile-select="alpha"]')
    assert field.input_value() == '12'
    field.fill(original)
    assert not page.evaluate('guardUpdateDrafts()')
