"""Cross-section checks using only synthetic responses in local Chromium."""
import pytest
from test_desktop_profile_flow import WEB, desktop_page


@pytest.fixture
def desktop(monkeypatch):
    browsers = WEB.parents[1] / '.playwright-browsers'
    if not browsers.exists():
        pytest.skip('local Chromium not installed')
    monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(browsers))
    with desktop_page() as (page, _, diag):
        page.set_default_timeout(4000)
        page.emulate_media(reduced_motion='reduce')
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        yield page, diag


@pytest.mark.parametrize(('view', 'selector'), [('browser', '#bot-profile'), ('messages', '#message-scope')])
def test_diagnostics_follow_the_profile_being_edited(desktop, view, selector):
    page, _ = desktop
    page.click(f'[data-view="{view}"]')
    page.select_option(selector, 'beta')
    page.click('[data-view="diagnostics"]')
    page.wait_for_function('state.diagnosticReport?.profile_key === "beta"')
    assert page.input_value('#diagnostic-profile') == 'beta'
    assert page.input_value('#launch-profile') == 'alpha'


@pytest.mark.parametrize('mode', ['simple', 'advanced'])
def test_summary_fits_minimum_desktop_window(desktop, mode):
    page, diag = desktop
    diag['app']['version'] = '2.2.0'
    page.set_viewport_size({'width': 980, 'height': 680})
    page.evaluate('mode => applyUiMode(mode)', mode)
    page.evaluate('refresh({full:true})')
    assert page.locator('.home-system-summary').evaluate(
        'el => el.getBoundingClientRect().bottom <= innerHeight && el.scrollWidth <= el.clientWidth')
    assert page.locator('#view-overview select').count() == 1


def test_navigation_resets_scroll_and_home_sections_open_the_expected_view(desktop):
    page, _ = desktop
    page.set_viewport_size({'width': 990, 'height': 530})
    page.click('#mode-toggle')
    page.click('[data-view="services"]')
    page.evaluate('window.scrollTo(0,document.documentElement.scrollHeight)')
    assert page.evaluate('scrollY') > 0
    page.click('[data-view="profiles"]')
    assert page.evaluate('scrollY') == 0
    page.click('[data-view="overview"]')
    page.click('.home-system-summary [data-go-view="protection"]')
    assert page.locator('#view-protection').is_visible()
    page.click('[data-view="overview"]')
    page.click('#open-checks')
    assert page.locator('#view-diagnostics').is_visible()


def test_refresh_reloads_only_clean_text_and_preserves_service_drafts(desktop):
    page, _ = desktop
    page.click('[data-view="messages"]')
    page.select_option('#message-scope', 'beta')
    page.wait_for_function('state.messageLoaded && state.messageScope === "beta"')
    page.route('**/api/profile-messages?*', lambda r: r.fulfill(
        json={'ok': True, 'data': {'text': 'New version', 'revision': 'v2', 'source': 'personal'}}))
    page.click('#refresh-button')
    page.wait_for_function('state.messageRevision === "v2" && !state.refreshInFlight')
    assert page.input_value('#message-editor') == 'New version'
    page.fill('#message-editor', 'My draft')
    page.click('#refresh-button')
    page.wait_for_function('!state.refreshInFlight')
    assert page.input_value('#message-editor') == 'My draft'
    page.click('[data-view="services"]')
    page.wait_for_function('state.telegramLoaded && !state.telegramBusy')
    page.fill('#telegram-admin', 'Draft')
    page.uncheck('#schedule-12h')
    page.click('#refresh-button')
    page.wait_for_function('!state.refreshInFlight && !state.telegramBusy')
    assert page.input_value('#telegram-admin') == 'Draft'
    assert not page.is_checked('#schedule-12h')
    assert '--' not in page.inner_text('#schedule-meta')


def test_late_recovery_response_does_not_restore_hidden_phrase(desktop):
    page, _ = desktop
    response = {'enabled': True, 'key_available': True}
    page.route('**/api/protection?*', lambda r: r.fulfill(json={'ok': True, 'data': response}))
    pending = []
    page.route('**/api/protection/recovery', lambda r: pending.append(r))
    page.click('[data-view="protection"]')
    with page.expect_request('**/api/protection/recovery'):
        page.click('#protection-recovery')
    page.click('[data-view="overview"]')
    page.click('[data-view="protection"]')
    pending[0].fulfill(json={'ok': True, 'data': {'phrase': 'example only', 'path': 'demo'}})
    page.wait_for_function('!document.querySelector("#protection-recovery").disabled')
    assert page.input_value('#protection-phrase') == ''
    assert page.is_hidden('#protection-recovery-result')
    response.update(enabled=False)
    page.click('#refresh-button')
    page.locator('#protection-enable').wait_for()
    assert 'остановите' not in page.inner_text('#protection-status')


def test_slow_profile_creation_keeps_new_name_and_recipient_selection(desktop):
    page, diag = desktop
    pending = []
    page.route('**/api/profile-action', lambda route: pending.append(route))
    page.click('[data-view="profiles"]')
    page.fill('#new-profile-key', 'charlie')
    with page.expect_request('**/api/profile-action'):
        page.click('#create-profile-form button')
    page.fill('#new-profile-key', 'delta')
    page.click('[data-profile-select="beta"]')
    diag['profiles']['items'].append({'key': 'charlie', 'enabled': True, 'targets': []})
    pending[0].fulfill(json={'ok': True, 'data': {'key': 'charlie'}})
    page.locator('[data-profile-select="charlie"]').wait_for()
    assert page.input_value('#new-profile-key') == 'delta'
    assert page.inner_text('#target-profile-caption') == 'beta'


def test_rebuilt_profile_card_stays_busy_and_result_does_not_move_selection(desktop):
    page, diag = desktop
    pending = []
    page.route('**/api/profile-action', lambda route: pending.append(route))
    profile = diag['profiles']['items'][1]
    profile['supports_enabled'] = True
    page.evaluate('refresh({full:true})')
    page.click('[data-view="profiles"]')
    page.click('[data-profile-select="beta"]')
    disable = page.locator('[data-profile-action="disable"]')
    with page.expect_request('**/api/profile-action'):
        disable.click()
    page.click('[data-profile-select="alpha"]')
    assert disable.is_disabled()
    assert pending[0].request.post_data_json == {'action': 'disable', 'profile_key': 'beta'}
    profile['enabled'] = False
    pending[0].fulfill(json={'ok': True, 'data': {'key': 'beta'}})
    page.locator('[data-profile-action="enable"]').wait_for()
    assert page.inner_text('#target-profile-caption') == 'alpha'


@pytest.mark.parametrize('first', ['overview', 'profiles'])
def test_pending_launch_is_shared_across_views_and_recovers_after_failure(desktop, first):
    page, diag = desktop
    pending = []
    page.route('**/api/profile-action', lambda route: pending.append(route))
    diag['profiles']['items'][1].update(target_count=1, launch_revision='rev-beta')
    page.evaluate('refresh({full:true})')
    page.select_option('#launch-profile', 'beta')
    page.wait_for_function('state.homeReadiness?.key === "beta"')
    launch = {'overview': page.locator('#launch-selected'),
              'profiles': page.locator('[data-profile-action="start"][data-profile-key="beta"]')}
    other = 'profiles' if first == 'overview' else 'overview'
    page.click(f'[data-view="{first}"]')
    with page.expect_request('**/api/profile-action'):
        launch[first].click()
    page.click(f'[data-view="{other}"]')
    page.evaluate('refresh({full:true})')
    assert launch[other].is_disabled()
    pending[0].fulfill(status=409, json={'ok': False, 'error': 'Данные изменились'})
    page.wait_for_function('!state.pendingProfileActions.size && !state.refreshInFlight')
    assert launch[other].is_enabled()
    assert len(pending) == 1


def test_accepted_launch_waits_for_a_new_snapshot_before_reenabling(desktop):
    page, diag = desktop
    diag['profiles']['items'][1].update(target_count=1, launch_revision='rev-beta')
    page.evaluate('refresh({full:true})')
    page.click('[data-view="profiles"]')
    views, launches = [], []

    def launch(route):
        launches.append(route.request.post_data_json)
        route.fulfill(json={'ok': True, 'data': {'profile_key': 'beta'}})

    page.route('**/api/profile-action', launch)
    page.route('**/api/diagnostics?*', lambda route: views.append(route))
    button = page.locator('[data-profile-action="start"][data-profile-key="beta"]')
    with page.expect_request('**/api/diagnostics?*'):
        page.click('#refresh-button')
    button.click()
    page.wait_for_function('state.refreshQueuedFull')
    with page.expect_request('**/api/diagnostics?*'):
        views[0].fulfill(json={'ok': True, 'data': diag})
    page.click('[data-profile-select="beta"]')
    assert button.is_disabled()
    button.evaluate('el => el.click()')
    views[1].fulfill(status=503, json={'ok': False, 'error': 'Недоступно'})
    page.wait_for_function('!state.refreshInFlight')
    assert button.is_disabled()
    with page.expect_request('**/api/diagnostics?*'):
        page.click('#refresh-button')
    views[2].fulfill(json={'ok': True, 'data': diag})
    page.wait_for_function('!state.refreshInFlight')
    assert button.is_enabled()
    assert len(launches) == 1
