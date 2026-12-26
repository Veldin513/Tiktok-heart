"""Queue and profile cards with a synthetic API and an isolated browser context."""

import pytest
from playwright.sync_api import expect

from tests import BROWSERS
from tests.support.desktop import desktop_page

pytestmark = pytest.mark.skipif(not BROWSERS.exists(), reason='local Chromium not installed')


@pytest.fixture
def queue_page(monkeypatch):
    monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(BROWSERS))
    with desktop_page() as (page, calls, diag):
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        profiles = diag['profiles']['items']
        profiles.append({'key': 'gamma', 'label': 'gamma', 'enabled': True})
        for profile in profiles:
            profile.update(target_count=2, supports_enabled=True, launch_revision='rev-' + profile['key'])
        queue = diag['worker_queue']
        queue.update(current={'profile': 'alpha', 'label': 'alpha', 'pid': 12},
                     waiting=[{'profile': 'beta', 'label': 'beta', 'position': 1, 'cancel_token': 'token'}],
                     awaiting_login=[{'profile': 'gamma', 'label': 'gamma', 'can_resume': False}])
        page.evaluate('refresh({full:true})')
        page.click('[data-view="profiles"]')
        yield page, diag, queue
        assert not any(method == 'POST' for method, *_ in calls)


@pytest.mark.parametrize(('width', 'theme'), [(420, 'dark'), (980, 'light'), (1280, 'dark')])
def test_long_names_fit_without_cutting_off_queue_actions(queue_page, width, theme):
    page, diag, queue = queue_page
    page.set_viewport_size({'width': width, 'height': 850})
    page.evaluate('theme => applyTheme(theme)', theme)
    for profile, row in zip(diag['profiles']['items'], [queue['current'], *queue['waiting'], *queue['awaiting_login']], strict=True):
        profile['label'] = row['label'] = profile['key'] * 24
    page.evaluate('refresh({full:true})')
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    assert page.locator('#worker-queue-list .worker-queue-row').count() == 3
    buttons = page.locator('#worker-queue-list button, .profile-item button')
    assert buttons.evaluate_all('nodes => nodes.every(b => b.getBoundingClientRect().right <= innerWidth)')
    assert 'По расписанию' in page.locator('.profile-item').first.inner_text()
    assert 'Выбран для расписания' not in page.locator('.profile-item').first.inner_text()


@pytest.mark.parametrize(('width', 'theme'), [(420, 'light'), (1280, 'dark')])
def test_search_keeps_profile_and_draft_until_selection(queue_page, width, theme):
    page, diag, _ = queue_page
    page.set_viewport_size({'width': width, 'height': 850})
    page.evaluate('theme => applyTheme(theme)', theme)
    diag['profiles']['items'][1]['label'] = 'Рабочий'
    page.evaluate('refresh({full:true})')
    search = page.locator('#profile-search')
    page.fill('#new-target-name', 'Первый')
    search.fill('  РАБОЧ  ')
    page.evaluate('refresh({full:true})')
    assert page.locator('.profile-item:visible').count() == 1
    assert page.inner_text('#target-profile-caption') == 'alpha'
    assert page.input_value('#new-target-name') == 'Первый'
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    search.fill('BET')
    page.click('[data-profile-select="beta"]')
    assert page.inner_text('#target-profile-caption') == 'Рабочий'
    assert page.input_value('#new-target-name') == ''
    search.fill('нет совпадений')
    assert page.inner_text('#profile-search-summary') == 'Профили не найдены'
    assert page.is_visible('#profile-search-help') and page.is_hidden('.profile-guide')
    assert page.inner_text('#target-profile-caption') == 'Рабочий'
    page.click('#profile-search-clear')
    assert page.is_hidden('#profile-search-help')
    assert page.locator('.profile-item:visible').count() == 3
    assert search.evaluate('el => document.activeElement === el')
    search.fill('beta')
    page.click('[data-queue-profile="alpha"]')
    assert search.input_value() == ''
    assert page.inner_text('#target-profile-caption') == 'alpha'
    assert page.input_value('#new-target-name') == 'Первый'


@pytest.mark.parametrize(('cancel_from', 'confirmed'), [('queue', True), ('profile', False)])
def test_telegram_access_change_replaces_login_or_resume_with_cancellation(queue_page, cancel_from, confirmed):
    page, diag, queue = queue_page
    page.set_default_timeout(4000)
    page.set_viewport_size({'width': 420, 'height': 820})
    page.evaluate('theme => applyTheme(theme)', 'dark' if confirmed else 'light')
    job = queue['awaiting_login'][0]
    job.update(can_resume=confirmed, cancel_token='old-request')
    diag['profile_login_confirmed'] = {'gamma': confirmed}
    page.evaluate('refresh({full:true})')
    row = page.locator('#worker-queue-list .worker-queue-row').last
    previous = row.get_by_role('button', name='Продолжить' if confirmed else 'Войти в TikTok', exact=True)
    assert previous.is_visible()
    previous.evaluate('button => window.previousAction = button')
    page.click('[data-view="overview"]')
    page.select_option('#launch-profile', 'gamma')
    page.wait_for_function("state.homeReadiness?.key === 'gamma'")

    job.update(access_changed=True, can_resume=False)
    page.evaluate('refresh()')
    reason = 'Изменились права в Telegram'
    assert page.inner_text('#queue-value') == reason
    assert 'Отмените старую заявку' in page.inner_text('#queue-meta')
    assert page.is_hidden('#launch-selected') and page.is_disabled('#launch-selected')
    assert page.inner_text('#home-next-step') == 'К очереди'
    assert reason in page.inner_text('#home-queue-status')
    page.click('#home-next-step')
    assert page.is_visible('#view-profiles')
    for selector in ('#home-queue-status', '#worker-queue-status'):
        summary = page.text_content(selector)
        assert reason + ': 1' in summary
        assert 'Ждут входа' not in summary and 'Можно продолжить' not in summary
    assert reason in row.inner_text()
    assert row.locator('.worker-queue-actions button').all_inner_texts() == ['Отменить заявку']
    profile = page.locator('.profile-item[data-profile-key="gamma"]')
    assert profile.locator('.profile-run-status').inner_text() == reason
    assert profile.locator('.profile-run-actions button').all_inner_texts() == ['Отменить заявку']
    assert page.locator('#profile-import-shortcut').is_hidden()
    page.evaluate('() => { previousAction.click(); document.querySelector("#profile-import-shortcut").click(); }')
    assert page.is_visible('#view-profiles')
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')

    requests = []

    def cancel(route):
        requests.append(route.request.post_data_json)
        queue['awaiting_login'] = []
        route.fulfill(json={'ok': True, 'data': {}})

    if cancel_from == 'queue':
        page.route('**/api/worker-queue/cancel', cancel)
        row.get_by_role('button', name='Отменить заявку').press('Enter')
        expected = {'profile': 'gamma', 'cancel_token': 'old-request'}
    else:
        page.route('**/api/profile-action', cancel)
        profile.get_by_role('button', name='Отменить заявку').click()
        expected = {'profile_key': 'gamma', 'cancel_token': 'old-request',
                    'action': 'cancel_queue', 'launch_revision': 'rev-gamma'}
    page.wait_for_selector('[data-queue-profile="gamma"]', state='detached')
    assert requests == [expected]
    if cancel_from == 'queue':
        assert page.evaluate('document.activeElement.id') == 'worker-queue-status'
    assert page.is_visible('[data-queue-profile="beta"]')
    assert page.is_visible('#profile-import-shortcut') == (not confirmed)


def test_long_queue_keeps_profiles_reachable_and_preserves_scroll(queue_page):
    page, diag, queue = queue_page
    page.set_viewport_size({'width': 980, 'height': 680})
    for i in range(2, 11):
        key = f'queued{i}'
        diag['profiles']['items'].append({'key': key, 'enabled': True, 'target_count': 1})
        queue['waiting'].append({'profile': key, 'position': i, 'cancel_token': key})
    page.evaluate('refresh({full:true})')
    box = page.locator('#worker-queue-list')
    assert page.locator('#profiles-list').bounding_box()['y'] < 540
    assert box.evaluate('el => el.scrollHeight > el.clientHeight')
    last = box.locator('[data-queue-profile="gamma"]')
    last.focus()
    position = box.evaluate('el => el.scrollTop')
    assert position > 0
    page.evaluate('refresh()')
    assert last.evaluate('el => el === document.activeElement')
    assert box.evaluate('el => el.scrollTop') == position
    queue.update(waiting=[], awaiting_login=[])
    page.evaluate('refresh()')
    assert box.evaluate('el => el.scrollHeight === el.clientHeight && el.scrollTop === 0')


def test_held_job_has_one_status_across_home_queue_and_card(queue_page):
    page, diag, queue = queue_page
    job = queue['awaiting_login'][0]
    job['can_resume'] = True
    profile = diag['profiles']['items'][-1]
    row = page.locator('#worker-queue-list .worker-queue-row').last
    card = page.locator('#profiles-list .profile-item').last
    for reason in ('paused', 'disabled', 'empty', 'duplicates', 'messages', 'review', 'ready'):
        queue['paused'] = reason == 'paused'
        profile.update(enabled=reason != 'disabled', target_count=0 if reason == 'empty' else 1,
                       duplicate_targets=reason == 'duplicates', messages_ready=reason != 'messages',
                       targets=[{'name': 'demo', 'state': {'delivery_unconfirmed': True}}] if reason == 'review' else [])
        page.evaluate('refresh({full:true})')
        allowed = reason == 'ready'
        for selector in ('#home-queue-status', '#worker-queue-status'):
            status = page.locator(selector).text_content()
            assert ('Можно продолжить: 1' in status) == allowed, (reason, selector, status)
            assert ('Приостановлено: 1' in status) != allowed
        assert ('Можно продолжить' in card.locator('.profile-run-status').text_content()) == allowed
        for parent in (row, card):
            assert parent.locator('[data-profile-action="start"]').is_enabled() == allowed
        assert row.locator('[data-queue-cancel]').is_enabled()


def test_live_login_state_and_missing_profile_are_distinct(queue_page):
    page, diag, queue = queue_page
    diag['profile_login_confirmed'] = {'alpha': True, 'beta': False}
    queue['waiting'][0]['created_at'] = 1_800_000_000
    queue['awaiting_login'][0]['created_at'] = 'broken'
    page.evaluate('refresh()')
    login = page.locator('.profile-item .profile-login')
    assert login.all_inner_texts() == ['Вход подтверждён', 'Вход не подтверждён', 'Нет данных о входе']
    assert 'Ждут входа: 1' in page.inner_text('#worker-queue-status')
    assert page.locator('#worker-queue-list time').get_attribute('datetime') == '2027-01-15T08:00:00.000Z'
    queue['awaiting_login'][0]['can_resume'] = True
    diag['profile_login_confirmed'] = {'gamma': True}
    page.evaluate('refresh()')
    assert login.first.inner_text() == 'Нет данных о входе'
    assert login.last.inner_text() == 'Вход подтверждён'
    assert 'Можно продолжить: 1' in page.inner_text('#worker-queue-status')
    queue['awaiting_login'][0]['can_resume'] = False
    diag['profiles']['items'].pop()
    page.evaluate('refresh({full:true})')
    stale = page.locator('#worker-queue-list .worker-queue-row').last
    assert 'Профиль недоступен' in stale.inner_text()
    assert stale.get_by_role('button', name='Войти в TikTok').is_disabled()
    assert stale.get_by_role('button', name='Отменить').is_enabled()


def test_unreadable_streak_is_not_shown_as_zero_or_saved_as_a_draft(queue_page):
    page, diag, _ = queue_page
    target = {'name': 'Demo', 'url': '@demo', 'state': {'streak_count': None, 'ready': True}}
    diag['profiles']['items'][0].update(targets=[target], target_count=1)
    page.evaluate('refresh({full:true})')
    field = page.locator('[data-streak-input]')
    assert field.input_value() == ''
    assert 'Не удалось прочитать серию' in page.inner_text('#targets-list')
    assert page.locator('.streak-draft').is_hidden()
    target['state']['streak_count'] = 7
    page.evaluate('refresh({full:true})')
    assert field.input_value() == '7'
    field.fill('12')
    target['state']['streak_count'] = None
    page.evaluate('refresh({full:true})')
    assert field.input_value() == '12'
    assert page.locator('.streak-draft').is_visible()


def test_streak_draft_survives_countdown_but_never_moves_to_another_target(queue_page):
    page, diag, _ = queue_page
    target = {'name': 'Demo', 'url': '@demo', 'state': {'streak_count': 3, 'cooldown_left_text': '2 мин'}}
    diag['profiles']['items'][0].update(targets=[target], target_count=1)
    page.evaluate('refresh({full:true})')
    field = page.locator('[data-streak-input]')
    field.fill('19')
    assert page.locator('.streak-draft').is_visible()
    target['state']['cooldown_left_text'] = '1 мин'
    page.evaluate('refresh({full:true})')
    assert '1 мин' in page.inner_text('#targets-list')
    assert field.input_value() == '19'
    assert page.locator('.streak-draft').is_visible()
    assert field.evaluate('el => document.activeElement === el')
    copy = page.locator('#targets-list [data-copy-text]').first
    copy.focus()
    target['state']['ready'] = True
    page.evaluate('refresh({full:true})')
    assert copy.evaluate('el => document.activeElement === el')
    assert field.input_value() == '19'
    assert page.locator('[data-target-action="reset_cooldown"]').is_hidden()
    target['url'] = '@other'
    page.evaluate('refresh({full:true})')
    assert field.input_value() == '3'


def test_queue_keeps_focus_and_only_animates_changed_jobs(queue_page):
    page, _, queue = queue_page
    page.emulate_media(reduced_motion='no-preference')
    page.evaluate("""() => {
        window.effects = [];
        const animate = Element.prototype.animate;
        Element.prototype.animate = function(...args) {
            if (this.matches('.worker-queue-row')) effects.push(this.textContent);
            return animate.apply(this, args);
        };
    }""")
    cancel = page.get_by_role('button', name='Отменить', exact=True).first
    cancel.focus()
    page.evaluate('refresh()')
    assert cancel.evaluate('b => b === document.activeElement')
    assert page.evaluate('effects') == []
    queue['awaiting_login'][0]['can_resume'] = True
    page.evaluate('refresh()')
    assert page.evaluate('effects.length === 1 && effects[0].includes("gamma")')
    page.emulate_media(reduced_motion='reduce')
    queue['waiting'][0]['position'] = 2
    page.evaluate('refresh()')
    assert page.evaluate('effects.length') == 1


@pytest.mark.parametrize(('width', 'height', 'theme'), [(360, 530, 'dark'), (640, 410, 'light')])
def test_keyboard_focus_follows_revoked_job_and_queue_error(queue_page, width, height, theme):
    page, diag, queue = queue_page
    page.set_viewport_size({'width': width, 'height': height})
    page.emulate_media(reduced_motion='reduce')
    page.evaluate('theme => applyTheme(theme)', theme)
    job = queue['awaiting_login'][0]
    job.update(can_resume=True, cancel_token='original', label='LongProfile' * 6)
    diag['profiles']['items'][2]['label'] = job['label']
    waiting = queue['waiting'][0]
    waiting['label'] = diag['profiles']['items'][1]['label'] = 'QueuedUser' * 6
    page.evaluate('refresh({full:true})')
    link = page.locator('[data-queue-profile="gamma"]')
    link.focus()
    page.keyboard.press('Tab')
    assert page.evaluate('document.activeElement.innerText') == 'Продолжить'

    job.update(access_changed=True, can_resume=False)
    waiting['access_changed'] = True
    page.evaluate('refresh()')
    assert link.evaluate('el => el === document.activeElement')
    status = link.locator('.queue-job-status')
    assert status.inner_text() == 'Изменились права в Telegram'
    assert page.locator('#worker-queue-list .queue-job-status.warn').evaluate_all("""statuses =>
        statuses.length === 2 && statuses.every(el => {
            const label = document.createRange();
            label.selectNodeContents(el.previousSibling);
            const r = el.getBoundingClientRect();
            return r.top >= label.getBoundingClientRect().bottom && r.left >= 0 && r.right <= innerWidth;
        })""")
    assert status.evaluate("""el => {
        const r = el.getBoundingClientRect();
        return el.contains(document.elementFromPoint(r.x + 4, r.y + r.height / 2));
    }""")
    page.keyboard.press('Tab')
    assert page.evaluate('document.activeElement.innerText') == 'Отменить заявку'

    diag['worker_queue'] = {'error': 'Не удалось прочитать очередь. Проверьте настройки Telegram.', 'paused': True}
    page.evaluate('refresh()')
    assert page.locator('#worker-queue-status').evaluate("""el => {
        const r = el.getBoundingClientRect();
        return el === document.activeElement && el.contains(document.elementFromPoint(r.x + 4, r.y + r.height / 2));
    }""")


@pytest.mark.parametrize('command', ['#worker-queue-clear', '#worker-queue-pause'])
def test_pause_error_and_inactive_profile_show_available_actions(queue_page, command):
    page, diag, queue = queue_page
    queue['paused'] = True
    queue['awaiting_login'][0]['can_resume'] = True
    diag['profiles']['items'][0]['enabled'] = False
    page.evaluate('refresh({full:true})')
    assert page.locator('.profile-item').first.get_by_role('button', name='Включить', exact=True).is_visible()
    assert page.locator('#worker-queue-list').get_by_role('button', name='Продолжить', exact=True).is_disabled()
    assert page.locator('#worker-queue-list').get_by_role('button', name='Отменить', exact=True).first.is_enabled()
    assert page.locator('#worker-queue-pause').is_visible()
    page.focus(command)
    diag['worker_queue'] = {'error': 'Ошибка чтения очереди', 'paused': True}
    page.evaluate('refresh()')
    assert page.locator('.queue-help').is_hidden()
    assert page.locator('#worker-queue-pause').is_hidden()
    assert page.locator('#worker-queue-clear').is_hidden()
    assert page.locator('#worker-queue-status').inner_text() == 'Ошибка чтения очереди'
    assert page.evaluate('document.activeElement.id') == 'worker-queue-status'
    assert page.locator('.profile-item').nth(1).locator('.profile-run-status').inner_text() == 'Нет данных'


def test_queue_login_checks_that_the_profile_is_still_available(queue_page):
    page, _, _ = queue_page
    login = page.locator('#worker-queue-list').get_by_role('button', name='Войти в TikTok')
    page.evaluate('document.querySelector("#bot-profile option[value=gamma]").remove()')
    login.click()
    assert page.evaluate('state.activeView') == 'profiles'
    assert page.input_value('#bot-profile') == 'alpha'
    assert 'Профиль недоступен' in page.inner_text('#toast')
    page.evaluate('refresh({full:true})')
    login.click()
    assert page.input_value('#bot-profile') == 'gamma'
    assert page.evaluate('state.activeView') == 'browser'


def test_profile_login_shortcut_does_not_replace_queue_controls_or_change_schedule(queue_page):
    page, diag, queue = queue_page
    diag['profile_login_confirmed'] = {'alpha': False, 'beta': False, 'gamma': False}
    diag['state']['dry_run'] = True
    diag['worker_schedule']['enabled'] = False
    page.evaluate('refresh()')
    assert 'По расписанию' not in page.locator('.profile-item').first.inner_text()
    assert page.locator('[data-profile-action="stop"][data-profile-key="alpha"]').is_enabled()
    assert page.locator('[data-profile-action="cancel_queue"][data-profile-key="beta"]').is_enabled()
    assert page.locator('[data-profile-action="cancel_queue"][data-profile-key="gamma"]').is_enabled()
    queue.update(current=None, waiting=[], awaiting_login=[])
    page.evaluate('refresh()')
    assert 'не отправляются' in page.inner_text('.queue-help')
    assert page.locator('[data-profile-action="start"]').count() == 0
    page.click('[data-login-profile="beta"]')
    assert page.input_value('#bot-profile') == 'beta'
    assert page.evaluate('state.diagnostics.state.active_profile') == 'alpha'


@pytest.mark.parametrize(('width', 'theme'), [(420, 'dark'), (980, 'light')])
def test_review_buttons_require_confirmation_and_stay_scoped_during_refresh(queue_page, width, theme):
    page, diag, _ = queue_page
    page.set_default_timeout(5000)
    page.set_viewport_size({'width': width, 'height': 850})
    page.evaluate('theme => applyTheme(theme)', theme)
    state = {'delivery_unconfirmed': True, 'guard_revision': 'original', 'can_review_delivery': True}
    target = {'name': 'Alice', 'url': '@alice', 'state': state}
    diag['profiles']['items'][0].update(targets=[target], target_count=1)
    page.evaluate('refresh({full:true})')
    requests = []

    def handle(route):
        requests.append(route.request.post_data_json)
        state.clear()
        state.update(reviewed_pause=True, cooldown_left_text='12 ч')
        route.fulfill(json={'ok': True, 'data': {}})

    page.route('**/api/target-action', handle)
    buttons = page.locator('.target-review')
    buttons.wait_for()
    assert buttons.evaluate('el => el.scrollWidth <= el.clientWidth + 1')
    buttons.get_by_text('Нет, разрешить повтор').click()
    page.locator('#confirm-dialog[open]').wait_for()
    page.keyboard.press('Escape')
    page.locator('#confirm-dialog').wait_for(state='hidden')
    assert not requests
    buttons.get_by_text('Да, есть в чате').click()
    page.locator('#confirm-dialog[open]').wait_for()
    state['guard_revision'] = 'updated'
    page.evaluate('refresh({full:true})')
    page.locator('#confirm-accept').click()
    page.get_by_text('Сообщение найдено в чате.', exact=False).wait_for()
    action, = requests
    assert action['profile_key'] == 'alpha' and action['target_name'] == 'Alice'
    assert action['profile_url'] == '@alice' and action['reviewed_guard'] == 'original'
    assert action['action'] == 'confirm_visible'
    assert not buttons.count()
    assert page.locator('[data-target-action="reset_cooldown"]').is_hidden()


@pytest.mark.parametrize('lost', ['response', 'refresh'])
def test_cooldown_change_reloads_without_replaying_and_hides_stale_actions(queue_page, lost):
    page, diag, queue = queue_page
    queue.update(current=None, waiting=[], awaiting_login=[])
    state = {'cooldown_left_text': '3 ч', 'streak_count': 4}
    target = {'name': 'Alice', 'url': '@alice', 'state': state}
    diag['profiles']['items'][0].update(targets=[target], target_count=1)
    page.evaluate('refresh({full:true})')
    page.fill('[data-streak-input]', '9')
    actions = []

    def reset(route):
        actions.append(route.request.post_data_json['action'])
        state['ready'] = True
        if lost == 'response':
            return route.abort('connectionreset')
        route.fulfill(json={'ok': True, 'data': {'removed': 1}})

    page.route('**/api/target-action', reset)
    if lost == 'refresh':
        page.route('**/api/diagnostics*', lambda route: route.abort('connectionreset'), times=1)
    page.click('[data-target-action="reset_cooldown"]')
    if lost == 'refresh':
        expect(page.locator('#targets-list')).to_be_hidden(timeout=1500)
        expect(page.locator('#target-search-summary')).to_contain_text('Обновить')
        page.click('[data-profile-select="beta"]')
        expect(page.locator('#targets-list')).to_be_visible()
        page.click('[data-profile-select="alpha"]')
        expect(page.locator('#targets-list')).to_be_hidden()
        page.click('#refresh-button')
    expect(page.locator('.target-top .badge')).to_be_visible(timeout=2000)
    expect(page.locator('[data-streak-input]')).to_have_value('9')
    assert actions == ['reset_cooldown']


def test_unconfirmed_mode_blocks_resume_but_keeps_cancellation(queue_page):
    page, diag, queue = queue_page
    queue.update(paused=True)
    queue['awaiting_login'][0]['can_resume'] = True
    page.evaluate('state.autoRefresh = false; refresh({full:true})')
    page.evaluate('state.modeChange = {offline: true, confirmed: null, settled: true}; renderModeChange()')
    assert page.locator('#worker-queue-pause').is_hidden()
    assert page.locator('#worker-queue-list').get_by_role('button', name='Продолжить', exact=True).is_disabled()
    assert page.locator('#worker-queue-list').get_by_role('button', name='Отменить', exact=True).first.is_enabled()
    assert page.locator('#worker-queue-clear').is_visible()
    assert 'Можно продолжить' not in page.locator('#home-queue-status').text_content()
    assert 'Можно продолжить' not in page.locator('#profiles-list').inner_text()
    diag['state']['dry_run'] = True
    page.evaluate('refresh({full:true})')
    assert page.locator('#worker-queue-pause').is_visible()
    assert page.locator('#worker-queue-pause').is_enabled()


def test_stale_waiting_request_is_not_offered_for_resume(queue_page):
    page, diag, queue = queue_page
    page.set_viewport_size({'width': 390, 'height': 670})
    page.set_default_timeout(4000)
    queue.update(current=None, awaiting_login=[], resume_token='resume')
    diag['profile_login_confirmed'] = {'beta': False}
    page.evaluate('state.autoRefresh = false; refresh({full:true})')
    expect(page.locator('#worker-queue-resume')).to_be_visible()
    page.click('[data-view="overview"]')
    page.select_option('#launch-profile', 'beta')
    page.wait_for_function("state.homeReadiness?.key === 'beta'")
    queue['waiting'][0].update(access_changed=True, can_resume=False)
    page.evaluate('refresh()')
    reason = 'Изменились права в Telegram'
    expect(page.locator('#queue-value')).to_have_text(reason)
    expect(page.locator('#home-queue-status')).to_have_text(reason + ': 1')
    expect(page.locator('#launch-selected')).to_be_hidden()
    page.click('#home-next-step')
    expect(page.locator('#worker-queue-resume')).to_be_hidden()
    expect(page.locator('#worker-queue-status')).to_have_text(reason + ': 1.')
    expect(page.locator('.queue-job-status')).to_have_text(reason)
    profile = page.locator('.profile-item[data-profile-key="beta"]')
    expect(profile.locator('.profile-run-status')).to_have_text(reason)
    expect(profile.locator('.profile-run-actions button')).to_have_text('Отменить заявку')
    expect(page.locator('#worker-queue-list .worker-queue-actions button')).to_have_text('Отменить заявку')
    expect(page.locator('#profile-import-shortcut')).to_be_hidden()
    queue['waiting'].append({'profile': 'alpha', 'label': 'alpha', 'position': 2, 'cancel_token': 'other'})
    page.evaluate('refresh()')
    expect(page.locator('#worker-queue-resume')).to_be_visible()
    expect(page.locator('#worker-queue-status')).to_have_text('Ожидают запуска: 1. ' + reason + ': 1.')


def test_one_cancel_across_queue_and_profile_after_refresh(queue_page):
    page, _, queue = queue_page
    page.evaluate('state.autoRefresh = false')
    page.set_default_timeout(4000)
    requests = []
    page.route('**/api/worker-queue/cancel', lambda route: requests.append(route))
    page.route('**/api/profile-action', lambda route: requests.append(route))
    button = page.locator('.worker-queue-row', has=page.locator('[data-queue-profile="beta"]')).locator(
        '.worker-queue-actions button')
    card = page.locator('.profile-item[data-profile-key="beta"] [data-profile-action="cancel_queue"]')
    button.evaluate('el => window.oldCancel = el')
    with page.expect_request('**/api/worker-queue/cancel'):
        button.evaluate('el => { el.click(); el.click(); }')
    queue['waiting'][0]['access_changed'] = True
    page.evaluate('refresh()')
    assert button.is_disabled() and card.is_disabled()
    page.evaluate('oldCancel.click()')
    card.evaluate('el => el.click()')
    button.evaluate('el => el.click()')
    requests[0].fulfill(status=409, json={'ok': False, 'error': 'Очередь уже изменилась.'})
    expect(button).to_be_enabled()
    expect(card).to_be_enabled()
    page.evaluate('oldCancel.click()')
    page.evaluate('refresh()')
    assert len(requests) == 1
