"""Verify schedule and storage labels against simulated system data."""
import pytest
from test_desktop_profile_flow import WEB, desktop_page

from app_shell.server import AppShellHandler
from yara_app.project_adapter import ProjectAdapter


@pytest.mark.parametrize(('extra', 'label', 'export'), [
    ({'enabled': False}, 'Выключен', 'no'),
    ({'available': False}, 'Нет данных', 'unknown'),
])
def test_health_and_export_agree_on_inactive_tasks(tmp_path, extra, label, export):
    adapter = ProjectAdapter(tmp_path)
    status = {'installed': True, 'next_run_time': 'obsolete', **extra}
    health = adapter._build_health(False, False, False, {}, [], {}, {}, worker_schedule=status)
    signals = {signal['key']: signal['state'] for signal in health['signals']}
    assert signals['schedule'] == label
    assert signals['worker'] != 'Ожидает'
    handler = object.__new__(AppShellHandler)
    report = handler._build_diagnostics_text({'worker_schedule': status})
    assert 'enabled: ' + export in report and 'next run: —' in report


@pytest.fixture
def window(monkeypatch):
    browsers = WEB.parents[1] / '.playwright-browsers'
    if not browsers.exists():
        pytest.skip('local Chromium not installed')
    monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(browsers))
    with desktop_page() as (page, calls, diag):
        page.set_default_timeout(4000)
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        yield page, calls, diag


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
    page.locator('#toast').get_by_text('не применены', exact=False).wait_for()
    assert page.locator('#schedule-save').is_enabled()
    assert not page.locator('#schedule-12h').is_checked()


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
