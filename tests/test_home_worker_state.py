"""The main screen separates profile launch controls from the global worker."""
import pytest
from test_desktop_profile_flow import WEB, desktop_page


@pytest.fixture
def home(monkeypatch):
    browsers = WEB.parents[1] / '.playwright-browsers'
    if not browsers.exists():
        pytest.skip('local Chromium not installed')
    monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(browsers))
    with desktop_page() as (page, calls, diag):
        page.set_default_timeout(4000)
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        yield page, diag
        assert not any(method == 'POST' for method, *_ in calls)


@pytest.mark.parametrize('theme', ['light', 'dark'])
def test_stop_all_is_neutral_only_when_idle(home, theme):
    page, diag = home
    page.emulate_media(reduced_motion='reduce')
    page.evaluate('theme => applyTheme(theme)', theme)
    button = page.locator('.home-stop [data-action="stop_all"]')

    def check_color(active):
        page.evaluate('refresh()')
        assert button.is_visible() and button.is_enabled()
        color, neutral, red = button.evaluate('''button => {
            const probe = document.createElement('span');
            probe.style.color = 'var(--red)';
            button.parentElement.append(probe);
            const colors = [button, button.parentElement, probe].map(el => getComputedStyle(el).color);
            probe.remove();
            return colors;
        }''')
        assert neutral != red
        assert color == (red if active else neutral)

    queue = diag['worker_queue']
    check_color(False)
    queue.update(waiting=[{'profile': 'alpha', 'position': 1}])
    check_color(True)
    queue.update(waiting=[], current={'profile': 'beta', 'label': 'Второй'})
    check_color(True)
    queue.update(current=None, awaiting_login=[{'profile': 'beta', 'can_resume': False}])
    check_color(True)
    queue.update(awaiting_login=[])
    check_color(False)


def test_active_worker_and_selected_profile_can_differ(home):
    page, diag = home
    diag['worker_queue'].update(current={'profile': 'beta', 'label': 'Второй'})
    page.evaluate('refresh()')
    running = page.locator('#home-current-state')
    queue = page.locator('#home-queue-status')
    start = page.locator('#launch-selected')
    assert running.inner_text() == 'Идёт отправка · Второй'
    assert running.get_attribute('data-running') == 'true'
    assert 'Второй' not in queue.inner_text()
    assert start.is_enabled() and start.inner_text() == 'В очередь'
    diag['state']['dry_run'] = True
    diag['worker_queue']['waiting'] = [{'profile': 'alpha', 'position': 1}]
    page.evaluate('refresh()')
    assert running.inner_text() == 'Идёт проверка · Второй'
    assert 'Ожидают запуска: 1' in queue.inner_text()
    assert start.is_disabled() and '№1' in start.inner_text()
    page.select_option('#launch-profile', 'beta')
    page.wait_for_function('state.homeReadiness?.key === "beta"')
    assert start.is_disabled() and start.inner_text() == 'Проверка…'


def test_pause_and_stop_take_priority_over_an_idle_selected_profile(home):
    page, diag = home
    diag['state']['paused'] = True
    page.evaluate('refresh()')
    assert 'на паузе' in page.inner_text('#home-queue-status')
    assert page.locator('#launch-selected').is_disabled()
    diag['worker_queue'].update(current={'profile': 'beta', 'label': 'Второй'})
    diag['state']['stop_requested'] = True
    page.evaluate('refresh()')
    assert 'Остановка' in page.inner_text('#home-queue-status')
    assert page.inner_text('#home-current-state') == 'Останавливаем работу · Второй'
    assert page.locator('#launch-selected').is_disabled()


def test_login_hold_is_not_an_empty_queue_or_a_resume_action(home):
    page, diag = home
    held = [{'profile': 'alpha', 'can_resume': False}, {'profile': 'beta', 'can_resume': True}]
    diag['worker_queue'].update(awaiting_login=held)
    page.evaluate('refresh()')
    queue = page.inner_text('#home-queue-status')
    assert 'Ждут входа: 1' in queue and 'Можно продолжить: 1' in queue
    start = page.locator('#launch-selected')
    assert start.is_disabled() and start.inner_text() == 'Нужен вход'
    held[0]['can_resume'] = True
    page.evaluate('refresh()')
    assert start.is_enabled() and start.inner_text() == 'Продолжить'
    assert page.inner_text('#home-queue-status') == 'Можно продолжить: 2'
