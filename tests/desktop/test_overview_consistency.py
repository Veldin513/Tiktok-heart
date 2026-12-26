"""Verify schedule and storage labels against simulated system data."""
import pytest

from app_shell.server import AppShellHandler
from yara_app.desktop_diagnostics import DesktopDiagnostics
from yara_app.project_adapter import ProjectAdapter


@pytest.mark.parametrize(('extra', 'label', 'export'), [
    ({'enabled': False}, 'Выключен', 'no'),
    ({'available': False}, 'Нет данных', 'unknown'),
])
def test_health_and_export_agree_on_inactive_tasks(tmp_path, extra, label, export):
    adapter = ProjectAdapter(tmp_path)
    status = {'installed': True, 'next_run_time': 'obsolete', **extra}
    health = DesktopDiagnostics(adapter).build_health(False, False, False, {}, [], {}, {}, worker_schedule=status)
    signals = {signal['key']: signal['state'] for signal in health['signals']}
    assert signals['schedule'] == label
    assert signals['worker'] != 'Ожидает'
    handler = object.__new__(AppShellHandler)
    report = handler._build_diagnostics_text({'worker_schedule': status})
    assert 'enabled: ' + export in report and 'next run: —' in report


def test_worker_health_prioritizes_stop_and_pause_over_schedule(tmp_path):
    diagnostics = DesktopDiagnostics(ProjectAdapter(tmp_path))
    for state, expected in [({'stop_requested': True, 'paused': True}, 'Остановка'), ({'paused': True}, 'На паузе')]:
        health = diagnostics.build_health(False, False, False, {}, [], state, {}, worker_schedule={'installed': True})
        worker = next(signal for signal in health['signals'] if signal['key'] == 'worker')
        assert worker['state'] == expected


def test_next_run_shows_local_time_and_clears_the_date_when_unavailable(window):
    page, calls, diag = window
    schedule = diag['worker_schedule']
    schedule.update(installed=True, enabled=True, every_12_hours=True, next_run_time='2099-11-06 08:04:59')
    page.evaluate('refresh()')
    assert page.inner_text('#schedule-clock') == '08:04'
    assert '6 ноя' in page.inner_text('#schedule-day')
    assert page.get_attribute('#schedule-value', 'title') == schedule['next_run_time']
    assert page.text_content('#schedule-next strong') == page.text_content('#schedule-clock')
    assert page.text_content('#schedule-next span') == page.text_content('#schedule-day')
    assert page.get_attribute('#schedule-next', 'title') == schedule['next_run_time']
    schedule.update(next_run_stale=True)
    page.evaluate('refresh()')
    assert page.inner_text('#schedule-value') == 'Проверьте время'
    assert page.get_attribute('#schedule-next', 'hidden') is not None
    assert not page.text_content('#schedule-next strong')
    assert page.locator('#schedule-day').is_hidden()
    schedule.update(next_run_time='', next_run_stale=False)
    page.evaluate('refresh()')
    assert page.inner_text('#schedule-value') == 'Включён'
    assert not any(method == 'POST' for method, *_ in calls)


def test_disabled_and_unknown_tasks_are_not_shown_as_enabled(window):
    page, calls, diag = window
    assert 'при входе в Windows' in page.locator('#setup-report').text_content()
    diag['worker_schedule'].update(enabled=False, next_run_stale=True, next_run_time='old time')
    page.evaluate('refresh()')
    for selector in ('#schedule-value', '#setup-summary', '#setup-report', '#schedule-pill'):
        assert 'Выключен' in page.locator(selector).text_content()
    assert 'Ожидаем' not in page.locator('#worker-pill').text_content()
    assert 'old time' not in page.locator('#schedule-meta').text_content()
    page.click('#home-edit-schedule')
    assert page.locator('#schedule-enabled').is_visible()
    assert not page.locator('#schedule-enabled').is_checked()
    diag['worker_schedule'].update(available=False, enabled=True)
    page.evaluate('refresh()')
    assert page.locator('#schedule-save').is_disabled()
    assert page.locator('#schedule-value').text_content() == 'Нет данных'
    assert not any(method == 'POST' for method, *_ in calls)


def test_schedule_draft_survives_refresh_and_busy_save(window):
    page, _, _ = window
    page.route('**/api/schedule', lambda r: r.fulfill(json={'ok': True, 'data': {'busy': True}}))
    page.click('#home-edit-schedule')
    page.locator('#schedule-12h').uncheck()
    page.evaluate('refresh()')
    assert not page.locator('#schedule-12h').is_checked()
    page.click('#schedule-save')
    page.locator('#schedule-result').get_by_text('не применены', exact=False).wait_for()
    assert page.locator('#schedule-save').is_enabled()
    assert not page.locator('#schedule-12h').is_checked()


@pytest.mark.parametrize('lost', [False, True])
def test_unconfirmed_schedule_keeps_draft_without_a_second_write(window, lost):
    page, _, _ = window
    posted = []

    def respond(route):
        posted.append(route.request.post_data_json)
        if lost:
            return route.abort()
        route.fulfill(json={'ok': True, 'data': {'state': 'unknown', 'save_confirmed': False}})

    page.route('**/api/schedule', respond)
    page.click('#home-edit-schedule')
    page.uncheck('#schedule-12h')
    page.click('#schedule-save')
    page.wait_for_function('!state.scheduleSaveInFlight')
    assert posted == [{'enabled': True, 'every_12_hours': False}]
    assert page.evaluate('state.scheduleDirty')
    assert not page.locator('#schedule-12h').is_checked()
    assert page.locator('#schedule-result').get_attribute('data-error') == 'true'
    assert ('Ответ не получен' if lost else 'не подтвердила') in page.inner_text('#schedule-result')


def test_browser_storage_includes_login_backups(window):
    page, _, _ = window
    page.evaluate('renderBrowserStorage({size_bytes: 300, backup_bytes: 100, auth_backup_bytes: 200})')
    assert page.locator('#browser-storage .backup span').evaluate('el => el.style.width') == '50%'
    assert '300 B' in page.locator('#browser-storage .storage-row').last.text_content()


def test_main_action_and_global_stop_are_visible_in_a_tall_compact_window(window):
    page, _, _ = window
    page.set_viewport_size({'width': 980, 'height': 1080})
    assert page.locator('.sidebar').bounding_box()['height'] < 90
    assert page.locator('#view-overview [data-action=stop_all]').bounding_box()['y'] < 500
    assert page.locator('#launch-selected').bounding_box()['y'] < 300
