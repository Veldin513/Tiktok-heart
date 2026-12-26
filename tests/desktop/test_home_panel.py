"""Use the real overview with a synthetic API, including time and profile changes."""
import time

import pytest

from tests import BROWSERS
from tests.support.desktop import desktop_page


@pytest.fixture
def panel(monkeypatch):
    browsers = BROWSERS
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
    page.set_viewport_size(dict(width=395, height=598))
    page.focus('#home-targets')
    page.keyboard.press('Enter')
    assert 'beta' in page.inner_text('#target-profile-caption')
    assert page.evaluate("document.activeElement.id === 'profile-targets'")
    page.keyboard.press('Tab')
    assert page.evaluate("document.activeElement.id === 'back-to-profiles'")
    page.click('[data-view="overview"]')
    page.click('#home-open-queue')
    assert page.evaluate("document.activeElement.id === 'worker-queue-status'")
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


def test_setup_steps_follow_the_profile_and_yield_to_problems(panel):
    page, _, data = panel
    page.set_viewport_size({'width': 1041, 'height': 680})
    data.update(history_revision='empty', run={})
    data['message_summary']['count'] = 0
    steps = page.locator('.home-steps')
    for count, action, label in [(0, 'profiles', 'Адресат'), (1, 'browser', 'Вход'), (1, 'messages', 'Текст')]:
        data['queue'] = {'target_count': count}
        data['readiness'] = {'kind': 'warn', 'action': action, 'label': label}
        page.evaluate('loadHomeProfile()')
        assert steps.is_visible()
        assert steps.locator('[aria-current=step]').inner_text() == label
        assert steps.evaluate('el => el.scrollWidth <= el.clientWidth')
        assert page.get_attribute('#home-next-step', 'data-destination') == action
    data['message_summary']['error'] = 'Недоступно'
    page.evaluate('loadHomeProfile()')
    assert steps.is_hidden()
    assert page.inner_text('#home-next-step') == 'К сообщениям'
    data['message_summary'].update(count=1, error=None)
    data['readiness'] = {'kind': 'ok', 'label': 'Можно запустить'}
    page.evaluate('loadHomeProfile()')
    assert steps.is_hidden() and page.is_visible('#launch-selected')


def test_first_run_prompts_to_create_a_profile_without_posting(panel):
    page, diag, _ = panel
    diag['profiles'].update(items=[], total=0)
    page.evaluate('refresh()')
    assert page.locator('#home-editors').is_hidden()
    assert page.locator('#launch-profile').is_hidden()
    assert page.inner_text('#home-next-step') == 'Создать профиль'
    assert page.inner_text('.home-steps [aria-current=step]') == 'Профиль'
    assert page.inner_text('#home-queue-status') == 'Нет ожидающих запусков'
    page.click('#home-next-step')
    assert page.locator('#new-profile-key').evaluate('el => document.activeElement === el')


@pytest.mark.parametrize(('width', 'height', 'theme'), [
    (360, 640, 'light'), (490, 340, 'dark'), (426, 273, 'dark'),
    (640, 410, 'light'), (653, 453, 'dark'),
])
def test_compact_first_setup_shows_the_next_control_after_each_step(monkeypatch, width, height, theme):
    browsers = BROWSERS
    if not browsers.exists():
        pytest.skip('local Chromium not installed')
    monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(browsers))
    with desktop_page() as (page, calls, diag):
        page.set_default_timeout(4000)
        page.set_viewport_size({'width': width, 'height': height})
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        page.evaluate('theme => applyTheme(theme)', theme)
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


def test_home_clock_wakes_only_when_display_can_change(panel):
    page, _, data = panel
    page.evaluate('state.autoRefresh = false')
    data['queue'].update(ready_count=0, cooldown_count=3, next_send_at=0, next_send_in_s=7240)
    page.evaluate('loadHomeProfile()')
    # Control this countdown only. Avoid waiting for a real hour to pass.
    delays = page.evaluate("""() => {
        const original = window.setTimeout;
        const now = Date.now;
        const delays = [];
        try {
            Date.now = () => state.homeQueue.receivedAt;
            window.setTimeout = (fn, delay) => {
                if (fn === renderHomeQueue) delays.push(delay);
                else return original(fn, delay);
            };
            for (const left of [7240, 7200, 3599, 0]) {
                state.homeQueue.next_send_in_s = left;
                renderHomeQueue();
            }
        } finally {
            window.setTimeout = original;
            Date.now = now;
        }
        return delays;
    }""")
    assert delays == [41000, 1000, 1000]
    page.evaluate('loadHomeProfile()')
    assert page.evaluate('Boolean(state.homeTimer)')
    page.click('[data-view="profiles"]')
    assert not page.evaluate('Boolean(state.homeTimer)')
    data['queue'].update(ready_count=3, cooldown_count=0, next_send_in_s=0)
    page.click('[data-view="overview"]')
    page.wait_for_function('state.homeQueue.ready_count === 3')
    assert not page.evaluate('Boolean(state.homeTimer)')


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


def test_deadline_during_queue_refresh_does_not_read_profile_twice(panel):
    page, diag, data = panel
    calls = []

    def respond(route):
        calls.append(route.request.url)
        route.fulfill(json={'ok': True, 'data': data})

    page.route('**/api/profile-overview?profile_key=beta*', respond)
    diag['worker_queue']['paused'] = True
    page.evaluate('''() => {
        state.autoRefresh = false;
        state.homeQueue.next_send_at = Date.now() / 1000 - 1;
        return refresh();
    }''')
    assert page.inner_text('#queue-value') == 'Общая пауза'
    assert len(calls) == 1


def test_wrong_profile_data_clears_the_overview_and_allows_retry(panel):
    page, _, data = panel
    page.focus('#launch-selected')
    data['queue']['profile_key'] = 'alpha'
    page.evaluate('refresh()')
    assert page.evaluate("document.activeElement.id === 'launch-profile'")
    assert page.locator('#home-editors').is_hidden()
    assert page.locator('#launch-selected').is_disabled()
    assert page.inner_text('#home-next-step') == 'Повторить'
    data['queue']['profile_key'] = 'beta'
    page.keyboard.press('Tab')
    assert page.evaluate("document.activeElement.id === 'home-next-step'")
    page.keyboard.press('Enter')
    page.locator('#launch-selected').wait_for()
    assert page.locator('#launch-selected').is_enabled()
    page.wait_for_function("document.activeElement.id === 'launch-profile'", timeout=1000)


def test_streaks_and_pauses_belong_to_visible_recipients(panel):
    page, _, data = panel
    until = int(time.time()) + 3600
    data['queue'].update(target_count=4, ready_count=2, cooldown_count=1, unconfirmed_count=1,
                         next_send_at=until, recipients=[
                             {'name': '<Оля>', 'streak': 21, 'ready': True},
                             {'name': 'Маша', 'streak': 11, 'unconfirmed': True},
                             {'name': 'Дима', 'streak': None, 'ready': True},
                             {'name': 'Коля', 'streak': 182, 'next_send_at': until, 'cooldown_progress_percent': 75},
                         ])
    page.evaluate('loadHomeProfile()')
    rows = page.locator('#availability-list .availability-row')
    assert rows.count() == 3
    assert '11 дней' in rows.nth(0).inner_text() and 'Проверьте чат' in rows.nth(0).inner_text()
    assert '<Оля>' in rows.nth(1).inner_text() and '21 день' in rows.nth(1).inner_text()
    assert '182 дня' in rows.nth(2).inner_text() and 'Пауза до' in rows.nth(2).inner_text()
    assert rows.locator('progress').get_attribute('value') == '75'
    assert page.inner_text('#availability-open') == 'Все (4)'
    assert page.evaluate('''() => {
        const bottom = s => document.querySelector(s).getBoundingClientRect().bottom;
        return Math.abs(bottom('.home-history') - bottom('.home-services')) <= 1;
    }''')
    data['queue'].update(target_count=1, ready_count=0, unconfirmed_count=0,
                         recipients=[{'name': 'Дима', 'streak': None, 'next_send_at': until}])
    page.evaluate('loadHomeProfile()')
    assert rows.count() == 1
    assert rows.locator('.home-streak').get_attribute('title') == 'Длина серии неизвестна'
    assert rows.locator('progress').count() == 0
    assert page.is_hidden('#queue-until')
    page.select_option('#launch-profile', 'alpha')
    page.wait_for_function('state.homeReadiness?.key === "alpha"')
    assert page.is_hidden('.home-availability')


def test_home_skips_incomplete_counts_and_keeps_real_zero(panel):
    page, _, data = panel
    now = int(time.time())
    skipped = dict(code='skipped', kind='info', label='Пропущено')
    data.update(history_revision='short', run=dict(run_id='latest', completed_at=now, outcome=skipped))
    history = dict(profile_key='beta', runs=[
        dict(run_id='old', at=now - 60, outcome=skipped, total=1),
        dict(run_id='complete', at=now - 120, outcome=dict(skipped, confirmed_count=0), total=1),
    ])
    page.route('**/api/run-activity?*', lambda r: r.fulfill(json={'ok': True, 'data': history}))
    page.evaluate('refresh()')
    page.locator('#home-earlier .prior-run').first.wait_for()
    assert page.locator('#home-earlier .run-count').all_text_contents() == ['', '0 из 1']
    assert page.locator('.home-history .result-skipped').count() == 3
    assert page.locator('.home-history').evaluate('''card => {
        const layout = card.closest('.home-layout').getBoundingClientRect();
        const services = document.querySelector('.home-services').getBoundingClientRect();
        const history = card.getBoundingClientRect();
        return history.width === layout.width && history.top >= services.bottom;
    }''')


def test_history_refresh_keeps_the_focused_run_until_new_data_arrives(panel):
    page, _, data = panel
    run = dict(run_id='older', at=int(time.time()), outcome=dict(code='accepted', label='Принято', kind='ok'))
    history = dict(profile_key='beta', runs=[run])
    page.route('**/api/run-activity?*', lambda r: r.fulfill(json={'ok': True, 'data': history}))
    page.evaluate("d => activity.showHome('beta', d)", dict(data, history_revision='first'))
    page.focus('#home-earlier .prior-run')
    for revision in ('same', 'added'):
        if revision == 'added':
            history['runs'].insert(0, dict(run, run_id='new'))
        assert page.evaluate("""async d => {
            const request = activity.showHome('beta', d);
            const pending = document.activeElement.dataset.run;
            await request;
            return [pending, document.activeElement.dataset.run];
        }""", dict(data, history_revision=revision)) == ['older', 'older']
    assert page.locator('#home-earlier .prior-run').count() == 2


def test_home_with_a_report_and_partial_history_fits_desktop(panel):
    page, diag, data = panel
    now = int(time.time())
    outcome = {'code': 'accepted', 'kind': 'ok', 'label': 'TikTok принял сообщение', 'confirmed_count': 1}
    data.update(history_revision='partial', run={'run_id': 'current', 'completed_at': now,
                'outcome': outcome, 'notification': {'ok': True, 'sent_count': 1}})
    data['queue'].update(target_count=1, ready_count=0, next_send_at=now + 9600,
                         recipients=[{'name': 'Адресат', 'next_send_at': now + 9600}])
    diag['worker_schedule'].update(next_run_time='2099-12-01 08:04:59')
    history = {'profile_key': 'beta', 'notice': 'Часть истории не удалось прочитать.',
               'runs': [{'run_id': str(i), 'at': now - 60 * i, 'outcome': outcome, 'total': 1}
                        for i in range(1, 4)]}
    page.route('**/api/run-activity?*', lambda r: r.fulfill(json={'ok': True, 'data': history}))
    page.evaluate('refresh()')
    page.locator('#home-earlier .hint').wait_for()
    assert 'Telegram' in page.inner_text('#home-notification')
    assert page.locator('#home-earlier button').count() == 3
    label = page.locator('#home-earlier button strong').first
    label.hover()
    assert label.evaluate('''el => getComputedStyle(el).textDecorationLine === "none"
        && getComputedStyle(el, "::before").textDecorationLine === "none"
        && getComputedStyle(el.querySelector("span")).textDecorationLine === "underline"''')
    for width, height in ((980, 680), (875, 720), (990, 755), (1280, 745), (1280, 765), (1280, 820)):
        page.set_viewport_size({'width': width, 'height': height})
        assert page.locator('.home-system-summary').evaluate('el => el.getBoundingClientRect().bottom <= innerHeight')
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')


def test_two_column_home_keeps_status_above_launch_in_short_windows(panel):
    page, _, data = panel
    data['queue']['recipients'] = [{'name': 'Адресат', 'streak': 182, 'ready': True}]
    page.emulate_media(reduced_motion='reduce')
    page.evaluate('loadHomeProfile()')
    for theme in ('light', 'dark'):
        page.evaluate('theme => applyTheme(theme)', theme)
        for width, height in ((680, 680), (780, 680), (1280, 600), (1280, 601)):
            page.set_viewport_size(dict(width=width, height=height))
            assert page.evaluate('''() => {
                const box = s => document.querySelector(s).getBoundingClientRect();
                const banner = box('.home-next'), card = box('.home-control');
                return banner.top - card.top <= 2 && banner.bottom <= box('#launch-profile').top
                    && Math.abs(box('#launch-profile').top - box('#launch-selected').top) < 1
                    && box('.heart-pulse').height <= banner.height
                    && box('.home-system-summary').bottom <= innerHeight
                    && document.documentElement.scrollWidth <= innerWidth;
            }'''), (theme, width, height)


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
