from __future__ import annotations

from pathlib import Path

import pytest

from yara_app.desktop_diagnostics import DesktopDiagnostics, summarize_log
from yara_app.project_adapter import ProjectAdapter


def _healthy_browser() -> dict[str, object]:
    return {
        "exists": True,
        "default_profile_exists": True,
        "preferences_exists": True,
        "cookies_exists": True,
        "needs_recovery": False,
        "auth_backoff_left": 0,
        "local_state_exists": True,
        "session_validation": {"valid": True},
    }


@pytest.mark.parametrize('change', [
    {'session_import_required': True},
    {'session_validation': {'valid': False}},
])
def test_health_does_not_mark_cookie_file_as_valid_login(tmp_path, change):
    browser = {**_healthy_browser(), **change}
    health = DesktopDiagnostics(ProjectAdapter(tmp_path)).build_health(
        False, False, True, {'unique_count': 12}, [object()], {}, {'issues': []}, browser, {'installed': True},
    )
    assert health['status'] == 'critical'
    assert health['score'] <= 64
    assert not any(item['key'] == 'browser' and item['severity'] == 'ok' for item in health['signals'])


def test_existing_cookies_without_validation_are_unknown(tmp_path):
    browser = {**_healthy_browser(), 'session_validation': {'valid': None}}
    health = DesktopDiagnostics(ProjectAdapter(tmp_path)).build_health(
        False, False, True, {'unique_count': 12}, [object()], {}, {'issues': []}, browser, {'installed': True},
    )
    assert health['status'] == 'ok'
    assert any(item['key'] == 'browser' and item['state'] == 'Не проверена' for item in health['signals'])


@pytest.mark.parametrize('worker_running', [False, True])
def test_optional_telegram_does_not_change_readiness_score(tmp_path, worker_running):
    adapter = ProjectAdapter(tmp_path)
    reports = [DesktopDiagnostics(adapter).build_health(
        worker_running, False, telegram_ready, {'unique_count': 12}, [object()], {},
        {'issues': []}, _healthy_browser(), {'installed': True},
    ) for telegram_ready in (False, True)]
    assert [report['score'] for report in reports] == [100, 100]
    assert [report['status'] for report in reports] == ['ok', 'ok']
    assert reports[0]['breakdown'] == reports[1]['breakdown']
    assert any(issue['severity'] == 'info' and 'Telegram' in issue['title'] for issue in reports[0]['issues'])


@pytest.mark.parametrize('valid', [True, None])
def test_missing_metadata_alone_does_not_block_working_profile(tmp_path, valid):
    browser = {**_healthy_browser(), 'local_state_exists': False, 'preferences_exists': False,
               'session_validation': {'valid': valid}}
    health = DesktopDiagnostics(ProjectAdapter(tmp_path)).build_health(
        False, False, True, {'unique_count': 12}, [object()], {}, {'issues': []}, browser, {'installed': True},
    )
    assert health['status'] == 'ok'
    assert health['score'] == 100
    assert not any(item['severity'] in ('warning', 'critical') for item in health['issues'])
    assert any(item['key'] == 'profile_metadata' and item['severity'] == 'info' for item in health['signals'])
    assert any(item['key'] == 'browser' and item['severity'] == ('ok' if valid else 'info') for item in health['signals'])


def test_live_and_full_browser_status_preserve_validation_marker(tmp_path):
    import json
    import time

    adapter = ProjectAdapter(tmp_path)
    state_dir = tmp_path / 'profiles' / 'alpha' / 'state'
    state_dir.mkdir(parents=True)
    (state_dir / 'session_import_required.json').write_text('{}')
    (state_dir / 'session_validation.json').write_text(json.dumps({'valid': False, 'checked_at': time.time()}))
    for data in [adapter.browser_profile_summary('alpha'), adapter.browser_profile_live_status('alpha')]:
        assert data['session_import_required'] is True
        assert data['session_validation']['valid'] is False


def test_live_browser_status_matches_details_without_inspecting_backups(tmp_path, monkeypatch):
    adapter = ProjectAdapter(tmp_path)
    browser = tmp_path / 'profiles' / 'alpha' / 'browser'
    (browser / 'user_data' / 'Default').mkdir(parents=True)
    (browser / 'user_data_backup_1').mkdir()
    archive = tmp_path / 'backups' / 'auth' / 'auth_backup_alpha_20260101_120000.zip'
    archive.parent.mkdir(parents=True)
    archive.write_bytes(b'local sample')
    monkeypatch.setattr(adapter, 'validate_auth_backup', lambda *args, **kwargs: {'ok': True})
    full = adapter.browser_profile_summary('alpha')
    assert full['backup_count'] == full['auth_backup_count'] == 1
    assert full['auth_backup_bytes'] == archive.stat().st_size
    assert full['latest_auth_backups'][0]['name'] == archive.name

    def unexpected(*args, **kwargs):
        pytest.fail('A quick status refresh must not measure folders or validate archives')

    monkeypatch.setattr(adapter, '_dir_size_bytes', unexpected)
    monkeypatch.setattr(adapter, 'validate_auth_backup', unexpected)
    monkeypatch.setattr(adapter.backups, 'revision', unexpected)
    original_open = Path.open
    original_iterdir = Path.iterdir
    listings = []

    def checked_open(path, *args, **kwargs):
        assert path != archive
        return original_open(path, *args, **kwargs)

    def checked_iterdir(path):
        listings.append(path)
        return original_iterdir(path)

    monkeypatch.setattr(Path, 'open', checked_open)
    monkeypatch.setattr(Path, 'iterdir', checked_iterdir)
    live = adapter.browser_profile_live_status('alpha')
    assert listings.count(browser) == listings.count(archive.parent) == 1
    assert live == {key: full[key] for key in live}
    assert live['backup_count'] == live['auth_backup_count'] == 1
    assert not {'size_bytes', 'latest_backups', 'latest_auth_backups'} & live.keys()


def test_log_zero_success_count_cannot_hide_a_later_error(tmp_path):
    path = tmp_path / 'worker.log'
    path.write_text('INFO success_count=1\nERROR auth failed\nINFO success_count=0\n', encoding='utf-8')
    summary = summarize_log(ProjectAdapter(tmp_path).tail_file(path, lines=200))
    assert summary['successes'] == 1
    assert summary['latest_result'] == 'error'


def _flatten_text(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        result: list[str] = []
        for item in value.values():
            result.extend(_flatten_text(item))
        return result
    if isinstance(value, list):
        result = []
        for item in value:
            result.extend(_flatten_text(item))
        return result
    return []


def test_health_marks_dry_run_without_treating_scheduled_worker_as_broken(tmp_path: Path) -> None:
    health = DesktopDiagnostics(ProjectAdapter(tmp_path)).build_health(
        worker_running=False,
        telegram_running=False,
        telegram_ready=True,
        message_pool={"unique_count": 12},
        profiles=[object()],
        state={"dry_run": True, "paused": False, "stop_requested": False},
        preflight={"issues": []},
        browser_profile=_healthy_browser(),
        worker_schedule={"available": True, "installed": True, "next_run_time": "2026-04-30 04:58:15"},
        chrome_profiles=[{"id": "Default"}],
    )

    assert health["status"] == "warning"
    assert health["score"] >= 90
    assert any(item["key"] == "worker" and item["severity"] == "ok" for item in health["signals"])
    assert any(item["key"] == "mode" and item["severity"] == "warning" for item in health["signals"])


def test_health_text_is_not_mojibake(tmp_path: Path) -> None:
    health = DesktopDiagnostics(ProjectAdapter(tmp_path)).build_health(
        worker_running=False,
        telegram_running=False,
        telegram_ready=True,
        message_pool={"unique_count": 12},
        profiles=[object()],
        state={"dry_run": False, "paused": False, "stop_requested": False},
        preflight={"issues": []},
        browser_profile=_healthy_browser(),
        worker_schedule={"available": True, "installed": True},
        chrome_profiles=[{"id": "Default"}],
    )

    text = "\n".join(_flatten_text(health))
    assert "Рќ" not in text
    assert "Рџ" not in text
    assert "Р—" not in text
    assert "РІ" not in text
    assert "СЃ" not in text
    assert "вЂ" not in text


def test_health_reports_reinstall_damaged_browser_profile_as_critical(tmp_path: Path) -> None:
    browser = _healthy_browser()
    browser["needs_recovery"] = True

    health = DesktopDiagnostics(ProjectAdapter(tmp_path)).build_health(
        worker_running=False,
        telegram_running=False,
        telegram_ready=True,
        message_pool={"unique_count": 12},
        profiles=[object()],
        state={"dry_run": False, "paused": False, "stop_requested": False},
        preflight={"issues": []},
        browser_profile=browser,
        worker_schedule={"available": True, "installed": True},
        chrome_profiles=[{"id": "Default"}],
    )

    assert health["status"] == "critical"
    assert any(item["key"] == "browser" and item["severity"] == "critical" for item in health["signals"])


def test_schedule_normalization_marks_past_next_run(tmp_path: Path, monkeypatch) -> None:
    adapter = ProjectAdapter(tmp_path)
    now = adapter.scheduler.parse_timestamp("2026-07-20 12:00:00")
    monkeypatch.setattr("yara_app.scheduler.time.time", lambda: now)

    status = adapter.scheduler.normalize_status(
        {
            "installed": True,
            "enabled": True,
            "every_12_hours": True,
            "next_run_time": "2026-07-15 17:44:01",
        }
    )

    assert status["next_run_stale"] is True
    assert status["schedule_warning"] == "next_run_time_is_in_the_past"


def test_health_warns_when_schedule_next_run_is_stale(tmp_path: Path) -> None:
    health = DesktopDiagnostics(ProjectAdapter(tmp_path)).build_health(
        worker_running=False,
        telegram_running=False,
        telegram_ready=True,
        message_pool={"unique_count": 12},
        profiles=[object()],
        state={"dry_run": False, "paused": False, "stop_requested": False},
        preflight={"issues": []},
        browser_profile=_healthy_browser(),
        worker_schedule={
            "available": True,
            "installed": True,
            "next_run_time": "2026-07-15 17:44:01",
            "next_run_stale": True,
        },
        chrome_profiles=[{"id": "Default"}],
    )

    assert health["status"] == "warning"
    assert any(item["key"] == "schedule" and item["severity"] == "warning" for item in health["signals"])


@pytest.mark.parametrize(('flags', 'action'), [
    ({'manual_login_pending': True}, 'Я вошёл — проверить'),
    ({'needs_recovery': True}, 'Открыть TikTok'),
    ({'auth_backoff_left': 5}, 'Открыть TikTok'),
])
def test_browser_health_shows_existing_login_action(tmp_path, flags, action):
    health = DesktopDiagnostics(ProjectAdapter(tmp_path)).build_health(
        False, False, True, {'unique_count': 12}, [object()], {}, {'issues': []},
        {**_healthy_browser(), **flags}, {'installed': True},
    )
    text = ' '.join(health['recommendations'])
    assert action in text and 'импортируй' not in text.lower()
    if flags.get('auth_backoff_left'):
        signal = next(item for item in health['signals'] if item['key'] == 'auth_backoff')
        assert '1 мин' in signal['details']
