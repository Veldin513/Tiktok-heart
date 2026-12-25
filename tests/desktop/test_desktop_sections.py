"""Cross-section checks using only synthetic responses in local Chromium."""
import pytest

from tests import BROWSERS
from tests.support.desktop import desktop_page


@pytest.fixture
def desktop(monkeypatch):
    browsers = BROWSERS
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


@pytest.mark.parametrize('theme', ['light', 'dark'])
def test_summary_fits_minimum_desktop_window(desktop, theme):
    page, diag = desktop
    diag['app']['version'] = '2.2.0'
    page.set_viewport_size({'width': 980, 'height': 680})
    page.evaluate('theme => applyTheme(theme)', theme)
    page.evaluate('refresh({full:true})')
    assert page.locator('.home-system-summary').evaluate(
        'el => el.getBoundingClientRect().bottom <= innerHeight && el.scrollWidth <= el.clientWidth')
    assert page.locator('#view-overview select').count() == 1


def test_navigation_resets_scroll_and_home_sections_open_the_expected_view(desktop):
    page, _ = desktop
    page.set_viewport_size({'width': 990, 'height': 530})
    assert page.locator('[data-view="logs"]').is_visible()
    page.click('[data-view="services"]')
    assert page.locator('#service-dispatch > summary').is_visible()
    page.evaluate('window.scrollTo(0,document.documentElement.scrollHeight)')
    assert page.evaluate('scrollY') > 0
    page.click('[data-view="profiles"]')
    assert page.evaluate('scrollY') == 0
    page.click('[data-view="overview"]')
    assert not page.locator('[data-go-view="protection"], [data-view="protection"], #view-protection').count()
    assert page.locator('.home-system-summary .home-system-item').count() == 2
    page.click('#open-checks')
    assert page.locator('#view-diagnostics').is_visible()


def test_refresh_reloads_only_clean_text_and_preserves_service_drafts(desktop):
    page, _ = desktop
    page.click('[data-view="messages"]')
    page.select_option('#message-scope', 'beta')
    page.wait_for_function('state.messageLoaded && state.messageScope === "beta"')
    page.route('**/api/profile-messages?*', lambda r: r.fulfill(
        json={'ok': True, 'data': {'text': 'New version', 'revision': 'v2', 'source': 'personal', 'profile_key': 'beta'}}))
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
    page.click('[data-view="browser"]')
    with page.expect_request('**/api/protection/recovery'):
        page.click('#protection-recovery')
    page.click('[data-view="overview"]')
    page.click('[data-view="browser"]')
    pending[0].fulfill(json={'ok': True, 'data': {'phrase': 'example only', 'path': 'demo'}})
    page.wait_for_function('!document.querySelector("#protection-recovery").disabled')
    assert page.input_value('#protection-phrase') == ''
    assert page.is_hidden('#protection-recovery-result')
    response.update(automatic=True)
    page.click('#refresh-button')
    page.locator('#legacy-recovery').wait_for(state='hidden')
    assert not page.locator('#protection-enable').count()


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
        route.fulfill(json={'ok': True, 'data': {'running': True, 'pid': 321, 'queued': False}})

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


@pytest.mark.parametrize('saved', [True, False])
def test_profile_after_lost_reply_waits_for_a_new_read(desktop, saved):
    page, diag = desktop
    page.evaluate('state.autoRefresh = false')
    page.click('[data-view="profiles"]')
    pending = []
    writes = []

    def lost_reply(route):
        writes.append(route.request.post_data_json)
        route.abort('connectionreset')

    page.route('**/api/profile-action', lost_reply)
    page.route('**/api/diagnostics?*', lambda route: pending.append(route))
    with page.expect_request('**/api/diagnostics?*'):
        page.click('#refresh-button')
    page.fill('#new-profile-key', 'charlie')
    with page.expect_request('**/api/profile-action'):
        page.click('#create-profile-form button')
    page.wait_for_function('state.refreshQueuedFull')
    with page.expect_request('**/api/diagnostics?*'):
        pending.pop().fulfill(json={'ok': True, 'data': diag})
    assert page.is_disabled('#create-profile-form button')
    assert page.input_value('#new-profile-key') == 'charlie'
    if saved:
        diag['profiles']['items'].append({'key': 'charlie', 'enabled': True, 'targets': []})
    pending.pop().fulfill(json={'ok': True, 'data': diag})
    page.wait_for_function('!document.querySelector("#create-profile-form button").disabled')
    assert writes == [{'action': 'create', 'profile_key': 'charlie'}]
    if saved:
        assert page.input_value('#new-profile-key') == ''
        assert page.inner_text('#target-profile-caption') == 'charlie'
    else:
        assert page.input_value('#new-profile-key') == 'charlie'
        assert 'Нет подтверждения' in page.inner_text('#profile-create-status')
        assert page.inner_text('#target-profile-caption') == 'alpha'


def test_unconfirmed_recipient_keeps_draft_if_saved_name_matches_but_handle_differs(desktop):
    page, diag = desktop
    page.evaluate('state.autoRefresh = false')
    page.click('[data-view="profiles"]')
    page.evaluate('document.querySelector("#add-target-details").open=true')
    page.fill('#new-target-name', 'Test Friend')
    page.fill('#new-target-url', '@new_handle')
    diag['profiles']['items'][0]['targets'] = [{'name': 'Test Friend', 'url': 'https://www.tiktok.com/@different'}]
    page.route('**/api/target-action', lambda route: route.abort('connectionreset'))
    page.click('#add-target-form button')
    page.locator('#target-create-status').get_by_text('Нет подтверждения', exact=False).wait_for()
    assert page.input_value('#new-target-name') == 'Test Friend'
    assert page.input_value('#new-target-url') == '@new_handle'


def test_switch_to_live_ignores_an_old_snapshot_and_keeps_stop_available(desktop):
    page, diag = desktop
    diag['state']['dry_run'] = True
    diag['profiles']['items'][1].update(target_count=1, launch_revision='rev-beta')
    page.evaluate('state.autoRefresh = false; refresh({full:true})')
    page.select_option('#launch-profile', 'beta')
    page.wait_for_function('state.homeReadiness?.key === "beta"')
    pending, writes = [], []

    def switch(route):
        writes.append(route.request.post_data_json)
        route.fulfill(json={'ok': True, 'data': {'dry_run': False}})

    page.route('**/api/action', switch)
    page.route('**/api/diagnostics?*', lambda route: pending.append(route))
    with page.expect_request('**/api/diagnostics?*'):
        page.click('#refresh-button')
    page.click('#home-mode')
    page.click('#confirm-accept')
    page.wait_for_function('state.refreshQueuedFull')
    diag['worker_queue'] = {'current': {'profile': 'alpha', 'pid': 42}}
    with page.expect_request('**/api/diagnostics?*'):
        pending.pop().fulfill(json={'ok': True, 'data': diag})
    assert page.inner_text('#home-mode') == 'Отправка сообщений'
    assert page.is_disabled('#launch-selected')
    assert page.is_disabled('[data-profile-action="start"][data-profile-key="beta"]')
    assert page.is_enabled('[data-profile-action="stop"][data-profile-key="alpha"]')
    pending.pop().abort('connectionreset')
    page.wait_for_function('state.modeChange?.offline')
    assert page.is_disabled('#launch-selected')
    assert page.is_disabled('[data-action="restart_worker"]')
    assert page.is_disabled('[data-action="reset_runtime_flags"]')
    page.keyboard.press('Control+Shift+r')
    assert not page.locator('#confirm-dialog').is_visible()
    assert 'без отправки' not in page.inner_text('#queue-value').lower()
    diag['state']['dry_run'] = False
    diag['worker_queue'] = {}
    page.unroute('**/api/diagnostics?*')
    with page.expect_request('**/api/diagnostics?*'):
        page.evaluate('refresh({silent:true})')
    assert page.is_enabled('#launch-selected')
    assert page.inner_text('#launch-selected') == 'Запустить'
    assert page.is_enabled('[data-action="reset_runtime_flags"]')
    assert writes == [{'action': 'set_dry_run', 'enabled': False}]


@pytest.mark.parametrize(('action', 'dry_run'), [('restart_worker', True), ('restart_all', False)])
def test_restart_prompts_for_scheduled_profile_and_mode(desktop, action, dry_run):
    page, diag = desktop
    diag['state']['dry_run'] = dry_run
    diag['profiles']['items'][0]['launch_revision'] = 'rev-alpha'
    page.evaluate('state.autoRefresh = false; refresh({full:true})')
    page.select_option('#launch-profile', 'beta')
    page.click('[data-view="services"]')
    page.click('#service-dispatch > summary')
    writes = []

    def restart(route):
        writes.append(route.request.post_data_json)
        route.fulfill(json={'ok': True, 'data': {'running': True}})

    page.route('**/api/action', restart)
    page.click(f'[data-action="{action}"]')
    label = page.inner_text('#confirm-message')
    assert '«alpha»' in label and 'beta' not in label
    assert ('без отправки' if dry_run else 'отправка сообщений') in label
    assert ('Очередь будет отменена' in label) is (action == 'restart_all')
    page.keyboard.press('Escape')
    page.wait_for_function('!document.querySelector("#confirm-dialog").dataset.confirming')
    assert not writes
    if action == 'restart_all':
        page.keyboard.press('Control+Shift+r')
    else:
        page.click(f'[data-action="{action}"]')
    with page.expect_request('**/api/action'):
        page.click('#confirm-accept')
    page.wait_for_function('!state.restarting && !state.refreshInFlight')
    assert writes == [{'action': action, 'profile_key': 'alpha', 'dry_run': dry_run, 'launch_revision': 'rev-alpha'}]


@pytest.mark.parametrize(('action', 'failure'), [
    ('start', 'connection'), ('restart_all', 'connection'), ('start', 'truncated'),
    ('restart_all', 'incomplete'), ('start', 'invalid_position'),
])
def test_launch_check_from_profiles_only_reads_receipt_and_keeps_stops(desktop, action, failure):
    page, diag = desktop
    diag['state']['dry_run'] = True
    diag['profiles']['items'][0].update(target_count=1, launch_revision='rev-alpha')
    page.evaluate('state.autoRefresh = false; refresh({full:true})')
    requests = []

    def interrupted(route):
        requests.append((route.request.url.split('/')[-1], route.request.headers['x-launch-id']))
        if len(requests) == 1:
            if failure == 'truncated':
                return route.fulfill(content_type='application/json', body='{"ok":true,"data":')
            if failure == 'incomplete':
                return route.fulfill(json={'ok': True, 'data': {'worker': {}}})
            if failure == 'invalid_position':
                return route.fulfill(json={'ok': True, 'data': {'queued': True}})
        if len(requests) < 3:
            return route.abort('connectionreset')
        route.fulfill(json={'ok': True, 'data': {'status': 'queued', 'queue_position': 3}})

    page.route('**/api/launch-result', interrupted)
    path = 'profile-action' if action == 'start' else 'action'
    page.route('**/api/' + path, interrupted)
    button = page.locator('[data-profile-action="start"][data-profile-key="alpha"]')
    if action == 'start':
        page.click('[data-view="profiles"]')
        button.click()
    else:
        page.keyboard.press('Control+Shift+r')
        page.click('#confirm-accept')
    page.wait_for_function('state.unconfirmedLaunches.size === 1 && !state.restarting')
    page.click('[data-view="profiles"]')
    page.wait_for_selector('#verify-launch')
    assert button.is_disabled()
    assert page.locator('#dry-run-button').is_disabled()
    assert page.locator('[data-action="stop_all"]').first.is_enabled()
    page.click('#verify-launch')
    page.wait_for_function('!state.pendingProfileActions.size && !state.refreshInFlight')
    assert button.is_enabled()
    assert page.locator('#launch-recovery').is_hidden()
    assert page.locator('#dry-run-button').is_enabled()
    assert 'Проверка в очереди. Место: 3' in page.inner_text('#toast')
    assert [item[0] for item in requests] == [path, 'launch-result', 'launch-result']
    assert len({item[1] for item in requests}) == 1


@pytest.mark.parametrize('action', ['stop_worker', 'restart_worker', 'restart_all', 'reset_runtime_flags'])
def test_dialog_keeps_original_worker_and_jobs_during_refresh(desktop, action):
    page, diag = desktop
    diag['state']['dry_run'] = True
    diag['profiles']['items'][0]['launch_revision'] = 'rev-alpha'
    diag['worker_queue'].update(current={'pid': 42, 'started_at': 95.25, 'profile': 'alpha'},
                                waiting=[{'profile': 'beta', 'position': 1}], cancel_token='old-all',
                                resume_token='old-waiting')
    page.evaluate('state.autoRefresh = false; refresh({full:true})')
    page.click('[data-view="services"]')
    page.click('#service-dispatch > summary')
    writes = []

    def reject(route):
        writes.append(route.request.post_data_json)
        route.fulfill(status=409, json={'ok': False, 'error': 'Данные изменились'})

    page.route('**/api/action', reject)
    page.click(f'[data-action="{action}"]')
    page.wait_for_selector('#confirm-dialog[open]')
    diag['worker_queue'].update(current={'pid': 42, 'started_at': 110, 'profile': 'beta'},
                                waiting=[], cancel_token='new-all', resume_token='')
    page.evaluate('refresh({full:true})')
    with page.expect_request('**/api/action'):
        page.click('#confirm-accept')
    page.wait_for_function('!state.refreshInFlight && !document.querySelector("[data-action][aria-busy]")')
    payload, = writes
    if action == 'reset_runtime_flags':
        assert payload['resume_token'] == 'old-waiting'
    else:
        assert payload['worker'] == {'pid': 42, 'started_at': 95.25}
    if action == 'restart_all':
        assert payload['cancel_token'] == 'old-all'
    assert page.inner_text('#toast') == 'Данные изменились'


def test_pause_and_resume_use_the_displayed_intent_and_jobs(desktop):
    page, diag = desktop
    diag['worker_queue'].update(waiting=[{'profile': 'beta', 'position': 1}], resume_token='waiting')
    page.evaluate('state.autoRefresh = false; refresh({full:true})')
    page.click('[data-view="profiles"]')
    writes = []

    def pause(route):
        writes.append(route.request.post_data_json)
        diag['worker_queue']['paused'] = writes[-1]['paused']
        route.fulfill(json={'ok': True, 'data': {'paused': writes[-1]['paused']}})

    page.route('**/api/action', pause)
    for expected in [True, False]:
        page.click('#worker-queue-pause')
        page.wait_for_function('paused => state.diagnostics.worker_queue.paused === paused', arg=expected)
    assert writes == [{'action': 'set_pause', 'paused': True},
                      {'action': 'set_pause', 'paused': False, 'resume_token': 'waiting'}]


@pytest.mark.parametrize('outcome', ['pause', 'resume', 'unchanged', 'error', 'stopping', 'stop', 'replacement'])
def test_controls_read_back_state_after_lost_reply_without_resending(desktop, outcome):
    page, diag = desktop
    stop = outcome in {'stop', 'replacement'}
    job = {'pid': 42, 'started_at': 95.25, 'profile': 'alpha'}
    queue = diag['worker_queue']
    queue.update(waiting=[{'profile': 'beta', 'position': 1}], resume_token='waiting',
                 paused=outcome == 'resume', current=job if stop else None)
    page.evaluate('state.autoRefresh = false; refresh({full:true})')
    writes = []

    def lose_reply(route):
        writes.append(route.request.post_data_json)
        if stop:
            queue['current'] = dict(job, started_at=101) if outcome == 'replacement' else None
        elif outcome == 'stopping':
            diag['state']['stop_requested'] = True
            queue['paused'] = True
        elif outcome == 'error':
            queue.update(paused=True, error='Нет доступа')
        elif outcome != 'unchanged':
            queue['paused'] = outcome == 'pause'
        route.abort('connectionreset')

    page.route('**/api/action', lose_reply)
    if stop:
        page.click('[data-view="services"]')
        page.click('#service-dispatch > summary')
        page.click('[data-action="stop_worker"]')
        page.click('#confirm-accept')
    else:
        page.click('[data-view="profiles"]')
        page.click('#worker-queue-pause')
    page.wait_for_function('!state.refreshInFlight && !document.querySelector("[data-action][aria-busy]")')
    assert len(writes) == 1
    expected = {'pause': 'Общая пауза включена', 'resume': 'Общая пауза снята',
                'stop': 'Задание завершено', 'replacement': 'Уже выполняется другое задание',
                'unchanged': 'Нет связи', 'error': 'Нет связи', 'stopping': 'Остановка ещё не завершена'}
    assert expected[outcome] in page.inner_text('#toast')
