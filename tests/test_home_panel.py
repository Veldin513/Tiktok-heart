"""Use the real overview with a synthetic API, including time and profile changes."""
import time

import pytest
from test_desktop_profile_flow import WEB, desktop_page


@pytest.fixture
def panel(monkeypatch):
    browsers = WEB.parents[1] / '.playwright-browsers'
    if not browsers.exists():
        pytest.skip('local Chromium not installed')
    monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(browsers))
    with desktop_page() as (page, calls, diag):
        page.set_default_timeout(4000)
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        data = {
            'profile_key': 'beta', 'label': 'Личный', 'launch_revision': 'rev-beta',
            'readiness': {'kind': 'ok', 'label': 'Можно запустить'},
            'message_summary': {'source': 'personal', 'count': 4},
            'queue': {'target_count': 3, 'ready_count': 2, 'cooldown_count': 1},
        }
        page.route('**/api/profile-overview?profile_key=beta*',
                   lambda r: r.fulfill(json={'ok': True, 'data': data}))
        page.select_option('#launch-profile', 'beta')
        page.wait_for_function('state.homeReadiness?.key === "beta"')
        yield page, diag, data
        assert diag['state']['active_profile'] == 'alpha'
        assert not any(method == 'POST' for method, *_ in calls)


def test_shortcuts_use_the_displayed_profile_without_changing_schedule(panel):
    page, _, _ = panel
    assert '2 из 3' in page.inner_text('#home-targets-info')
    assert page.inner_text('#home-messages-info') == 'Личный набор · 4'
    page.click('#home-targets')
    assert 'beta' in page.inner_text('#target-profile-caption')
    page.click('[data-view="overview"]')
    page.click('#home-messages')
    assert page.input_value('#message-scope') == 'beta'
    page.click('[data-view="overview"]')
    page.select_option('#launch-profile', 'alpha')
    assert page.input_value('#launch-profile') == 'alpha'
    assert 'Личный набор' not in page.text_content('#home-messages-info')


def test_single_home_picker_distinguishes_duplicate_names_and_stacks_on_mobile(panel):
    page, diag, _ = panel
    items = diag['profiles']['items']
    items[0].update(label='Основной · @example · 12345678')
    page.evaluate('refresh()')
    picker = page.locator('#launch-profile')
    assert page.locator('#view-overview select').count() == 1
    assert page.locator('#home-profiles, #home-use-scheduled').count() == 0
    assert picker.locator('option').first.inner_text() == 'Основной · @example'
    items[1].update(label='Основной · @example · 87654321')
    page.evaluate('refresh()')
    assert picker.locator('option').all_text_contents() == [p['label'] for p in items]
    assert picker.input_value() == 'beta'
    page.set_viewport_size({'width': 420, 'height': 820})
    assert page.evaluate('document.querySelector("#launch-selected").getBoundingClientRect().top > '
                         'document.querySelector("#launch-profile").getBoundingClientRect().bottom')
    picker.select_option('alpha')
    assert picker.input_value() == 'alpha'


def test_identical_full_profile_labels_use_keys_and_reuse_unchanged_options(panel):
    page, diag, _ = panel
    for item in diag['profiles']['items']:
        item.update(label='Личный · @example · 12345678')
    page.evaluate('refresh({full:true})')
    names = [f"{item['key']} · {item['label']}" for item in diag['profiles']['items']]
    assert page.locator('#launch-profile option').all_text_contents() == names
    assert page.locator('#message-scope option').all_text_contents()[1:] == names
    assert page.locator('#bot-profile option').all_text_contents() == names
    assert page.locator('.profile-name').all_text_contents() == names
    page.evaluate('renderDiagnosticProfiles(state.diagnostics.profiles.items, "beta")')
    assert page.locator('#diagnostic-profile option').all_text_contents() == names
    page.click('#home-all-runs')
    assert page.locator('#runs-profile option').all_text_contents() == names
    page.click('#tab-events')
    assert page.locator('#log-profile option').all_text_contents() == names
    page.click('[data-view="overview"]')
    assert names[0] in page.inner_text('#home-schedule-profile')
    assert page.get_attribute('#launch-profile', 'title') == names[1]
    original = page.locator('#launch-profile option').last.element_handle()
    page.evaluate('refresh()')
    assert original.evaluate('option => option.isConnected && option.selected')
    diag['profiles']['items'][0].update(label='Другой')
    page.evaluate('refresh()')
    assert page.locator('#launch-profile option').all_text_contents() == ['Другой', 'Личный · @example']
    assert page.input_value('#launch-profile') == 'beta'


def test_empty_message_action_respects_an_unsaved_shared_draft(panel):
    page, _, data = panel
    page.click('[data-view="messages"]')
    page.wait_for_function("document.querySelector('#message-editor').value === 'Shared text'")
    page.fill('#message-editor', 'unsaved demo')
    data.update(readiness={'kind': 'warn', 'label': 'Добавьте сообщение', 'action': 'messages'},
                message_summary={'source': 'shared', 'count': 0})
    page.click('[data-view="overview"]')
    page.locator('#home-next-step').wait_for()
    assert page.locator('#launch-selected').is_hidden()
    assert 'Добавьте сообщение' in page.inner_text('#queue-value')
    page.click('#home-next-step')
    page.click('#confirm-dialog [value=cancel]')
    assert page.locator('#view-overview').is_visible()
    assert page.input_value('#message-editor') == 'unsaved demo'
    page.click('#home-next-step')
    page.click('#confirm-dialog [value=confirm]')
    page.locator('#view-messages').wait_for()
    assert page.input_value('#message-scope') == 'beta'


def test_first_run_prompts_to_create_a_profile_without_posting(panel):
    page, diag, _ = panel
    diag['profiles'].update(items=[], total=0)
    page.evaluate('refresh()')
    assert page.locator('#home-editors').is_hidden()
    assert page.locator('#launch-profile').is_hidden()
    assert page.inner_text('#home-next-step') == 'Создать профиль'
    page.click('#home-next-step')
    assert page.locator('#new-profile-key').evaluate('el => document.activeElement === el')


@pytest.mark.parametrize(('width', 'height', 'theme', 'mode'), [
    (360, 640, 'light', 'simple'), (490, 340, 'dark', 'advanced'), (426, 273, 'dark', 'simple'),
    (640, 410, 'light', 'advanced'), (653, 453, 'dark', 'simple'),
])
def test_compact_first_setup_shows_the_next_control_after_each_step(monkeypatch, width, height, theme, mode):
    browsers = WEB.parents[1] / '.playwright-browsers'
    if not browsers.exists():
        pytest.skip('local Chromium not installed')
    monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(browsers))
    with desktop_page() as (page, calls, diag):
        page.set_default_timeout(4000)
        page.set_viewport_size({'width': width, 'height': height})
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        page.evaluate('args => {applyTheme(args[0]); applyUiMode(args[1]);}', [theme, mode])
        diag.update(profiles={'items': [], 'total': 0}, state={}, browser_profile={})
        page.evaluate('refresh({full:true})')
        profile = {'key': 'demo', 'label': 'demo', 'active': True, 'enabled': True, 'targets': [], 'target_count': 0}

        def add(route):
            if route.request.url.endswith('profile-action'):
                diag.update(profiles={'items': [profile], 'total': 1}, state={'active_profile': 'demo'},
                            browser_profile={'profile_key': 'demo'})
            else:
                profile.update(target_count=1, targets=[{'name': 'Пример', 'url': 'https://www.tiktok.com/@demo',
                                                         'state': {'streak_count': 0, 'ready': True}}])
            route.fulfill(json={'ok': True, 'data': {'key': 'demo'}})

        def visible(selector):
            assert page.locator(selector).evaluate("""el => {
                const r = el.getBoundingClientRect();
                const top = parseFloat(getComputedStyle(document.documentElement).scrollPaddingTop) || 0;
                return r.width > 0 && r.left >= 0 && r.right <= innerWidth && r.top >= top && r.bottom <= innerHeight;
            }"""), selector

        page.route('**/api/profile-action', add)
        page.route('**/api/target-action', add)
        visible('#home-next-step')
        page.click('#home-next-step')
        visible('#create-profile-form button')
        page.keyboard.type('demo')
        page.click('#create-profile-form button')
        page.locator('[data-profile-select="demo"]').wait_for()
        assert page.evaluate('document.activeElement.id') == 'new-target-name'
        visible('#new-target-name')
        visible('#add-target-form button')
        page.fill('#new-target-name', 'Пример')
        page.fill('#new-target-url', '@demo')
        page.click('#add-target-form button')
        page.locator('.target-item').wait_for()
        assert page.evaluate('document.activeElement.id') == 'profile-import-shortcut'
        visible('#profile-import-shortcut')
        visible('#target-create-status')
        assert not any(method == 'POST' for method, *_ in calls)


def test_queue_warning_takes_priority_over_saved_waiting_entry(panel):
    page, diag, _ = panel
    diag['worker_queue'].update(waiting=[{'profile': 'beta', 'position': 1}], paused=True)
    page.evaluate('refresh()')
    assert page.inner_text('#queue-value') == 'Общая пауза'
    assert page.locator('#home-status').get_attribute('data-tone') == 'warn'
    assert 'Продолжите работу' in page.inner_text('#queue-meta')
    assert 'Место в очереди: 1' in page.inner_text('#queue-meta')
    assert page.inner_text('#home-next-step') == 'К очереди'
    diag['worker_queue'].update(paused=False)
    page.evaluate('refresh()')
    assert page.inner_text('#queue-value') == 'В очереди'
    assert page.locator('#home-status').get_attribute('data-tone') == 'info'
    assert page.locator('#launch-selected').is_disabled()


def test_deadline_refreshes_only_once_and_never_launches(panel):
    page, _, data = panel
    page.click('#refresh-toggle')
    data['queue'].update(ready_count=0, cooldown_count=3, next_send_at=time.time() + 1800)
    page.evaluate('refresh()')
    assert 'Через' in page.inner_text('#queue-value')
    assert 'пропущена' in page.inner_text('#queue-meta')
    assert 'Можно запустить' not in page.inner_text('#home-readiness')
    calls = []

    def reply(route):
        calls.append(route)
        route.fulfill(json={'ok': True, 'data': data})

    page.route('**/api/profile-overview?profile_key=beta*', reply)
    data['queue'].update(next_send_at=time.time() - 3, ready_count=1, cooldown_count=2)
    with page.expect_response('**/api/profile-overview?profile_key=beta*'):
        page.evaluate('at => {state.homeQueue.next_send_at = at; renderHomeQueue()}', data['queue']['next_send_at'])
    page.wait_for_function('state.homeQueue.ready_count === 1')
    assert '1 из 3' in page.inner_text('#home-targets-info')
    page.evaluate('() => {for (let i=0; i<10; i++) renderHomeQueue()}')
    assert len(calls) == 1
    data['queue'].update(ready_count=3, cooldown_count=0, next_send_at=None)
    page.evaluate('loadHomeProfile()')
    assert page.inner_text('#queue-value') == 'Можно отправить'
    assert '3 из 3' in page.inner_text('#home-targets-info')


def test_wrong_profile_data_clears_the_overview_and_allows_retry(panel):
    page, _, data = panel
    data['queue']['profile_key'] = 'alpha'
    page.evaluate('refresh()')
    assert page.locator('#home-editors').is_hidden()
    assert page.locator('#launch-selected').is_disabled()
    assert page.inner_text('#home-next-step') == 'Повторить'
    data['queue']['profile_key'] = 'beta'
    page.click('#home-next-step')
    page.locator('#launch-selected').wait_for()
    assert page.locator('#launch-selected').is_enabled()


def test_layout_with_long_worker_name_and_small_window(panel):
    page, diag, _ = panel
    diag['worker_queue'].update(current={'profile': 'alpha', 'label': 'А' * 64})
    page.evaluate('refresh()')
    assert 'добавить в очередь' in page.inner_text('#queue-value')
    for width in (420, 680, 720, 980, 1041, 1280):
        page.set_viewport_size({'width': width, 'height': 820})
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), width
        assert page.locator('.home-stop').evaluate('''el => {
            const rect = el.getBoundingClientRect();
            return [...el.children].every(child => child.getBoundingClientRect().right <= rect.right + 1);
        }'''), width
        if width >= 680:
            assert page.locator('.home-history').bounding_box()['y'] < 600
            assert page.locator('.home-schedule').bounding_box()['y'] < 300
