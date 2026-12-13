"""Queue and profile cards with a synthetic API and an isolated browser context."""

import pytest
from test_desktop_profile_flow import WEB, desktop_page

pytestmark = pytest.mark.skipif(not (WEB.parents[1] / '.playwright-browsers').exists(), reason='local Chromium not installed')


@pytest.fixture
def queue_page(monkeypatch):
    monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(WEB.parents[1] / '.playwright-browsers'))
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
    page.click('#profile-search-clear')
    assert page.locator('.profile-item:visible').count() == 3
    assert search.evaluate('el => document.activeElement === el')
    search.fill('beta')
    page.click('[data-queue-profile="alpha"]')
    assert search.input_value() == ''
    assert page.inner_text('#target-profile-caption') == 'alpha'
    assert page.input_value('#new-target-name') == 'Первый'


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
    target['state']['ready'] = True
    page.evaluate('refresh({full:true})')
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


def test_pause_error_and_inactive_profile_show_available_actions(queue_page):
    page, diag, queue = queue_page
    queue['paused'] = True
    queue['awaiting_login'][0]['can_resume'] = True
    diag['profiles']['items'][0]['enabled'] = False
    page.evaluate('refresh({full:true})')
    assert page.locator('.profile-item').first.get_by_role('button', name='Включить', exact=True).is_visible()
    assert page.locator('#worker-queue-list').get_by_role('button', name='Продолжить', exact=True).is_disabled()
    assert page.locator('#worker-queue-list').get_by_role('button', name='Отменить', exact=True).first.is_enabled()
    assert page.locator('#worker-queue-pause').is_visible()
    diag['worker_queue'] = {'error': 'Ошибка чтения очереди', 'paused': True}
    page.evaluate('refresh()')
    assert page.locator('.queue-help').is_hidden()
    assert page.locator('#worker-queue-pause').is_hidden()
    assert page.locator('#worker-queue-clear').is_hidden()
    assert page.locator('#worker-queue-status').inner_text() == 'Ошибка чтения очереди'
    assert page.locator('.profile-item').nth(1).locator('.profile-run-status').inner_text() == 'Нет данных'
