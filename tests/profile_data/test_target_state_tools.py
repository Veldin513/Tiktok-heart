from __future__ import annotations

import datetime
import json
from pathlib import Path
from unittest.mock import patch

import pytest

import yara_app.project_adapter as project_adapter
from tests.support.project import write_text as _write
from yara_app.project_adapter import ProjectAdapter
from yara_app.ttbot.models import ControlStore, StateStore, legacy_safe_filename, safe_name_key


@pytest.mark.parametrize('hours,elapsed,left', [
    (1.5, 3600, 1800), ('0.5', 30, 1770), (0, 15, 43185),
    (1, 3599.8, 1), (1, 3600, 0), (1, -60, 3660),
])
def test_worker_and_window_agree_on_remaining_time(tmp_path, monkeypatch, hours, elapsed, left):
    raw = {'active_profile': 'alpha', 'cooldown_hours': hours}
    _write(tmp_path / 'control/control_state.json', json.dumps(raw))
    _write(tmp_path / 'control/profiles.json', json.dumps({'alpha': [{'name': 'demo'}]}))
    folder = tmp_path / 'profiles/alpha/state'
    _write(folder / f'last_send_{safe_name_key("demo")}.txt', '10000')
    monkeypatch.setattr(project_adapter.time, 'time', lambda: 10000 + elapsed)
    worker = StateStore(folder, ControlStore._state_from(raw).cooldown_hours).get_cooldown_status('demo')
    adapter = ProjectAdapter(tmp_path)
    view = adapter.get_target_state('demo', 'alpha')
    queue = adapter.queue_snapshot('alpha')
    assert worker.seconds_left == view['cooldown_left_s'] == queue['next_send_in_s'] == left
    assert worker.allowed == view['ready'] == bool(queue['ready_count']) == (left == 0)


def test_reset_target_cooldown_removes_only_active_runtime_last_send_file_for_unicode_name(tmp_path: Path) -> None:
    target = 'ᵉʳ.ᵐⁱⁿᵉ'
    state_dir = tmp_path / 'profiles' / 'test_profile' / 'state'
    stable = state_dir / f'last_send_{safe_name_key(target)}.txt'
    legacy = state_dir / f'last_send_{legacy_safe_filename(target)}.txt'
    _write(stable, '123.0')
    _write(legacy, '456.0')

    adapter = ProjectAdapter(tmp_path)
    removed = adapter.reset_target_cooldown(target, 'test_profile')

    assert removed == (1, str(stable))
    assert not stable.exists()
    assert legacy.exists()


def test_reset_target_cooldown_handles_runtime_key_with_hidden_unicode(tmp_path: Path) -> None:
    target = 'er\u200b.mine'
    state_dir = tmp_path / 'profiles' / 'test_profile' / 'state'
    stable = state_dir / f'last_send_{safe_name_key(target)}.txt'
    _write(stable, '789.0')

    adapter = ProjectAdapter(tmp_path)
    removed = adapter.reset_target_cooldown(target, 'test_profile')

    assert removed == (1, str(stable))
    assert not stable.exists()


def test_set_target_streak_updates_only_active_stats_file_and_preserves_date(tmp_path: Path) -> None:
    target = 'ᵉʳ.ᵐⁱⁿᵉ'
    state_dir = tmp_path / 'profiles' / 'test_profile' / 'state'
    existing_date = '2026-03-10'
    stable = state_dir / f'stats_{safe_name_key(target)}.txt'
    legacy = state_dir / f'stats_{legacy_safe_filename(target)}.txt'
    _write(stable, f'4|{existing_date}')
    _write(legacy, '2|2026-03-01')

    adapter = ProjectAdapter(tmp_path)
    written = adapter.set_target_streak(target, 7, 'test_profile')

    assert written == (1, str(stable))
    assert stable.read_text(encoding='utf-8') == f'7|{existing_date}'
    assert legacy.read_text(encoding='utf-8') == '2|2026-03-01'


def test_repeated_streak_edit_checks_conflict_and_reuses_same_paths(tmp_path):
    adapter = ProjectAdapter(tmp_path)
    _, path = adapter.set_target_streak('Friend', 12, 'one')
    with pytest.raises(ValueError, match='Серия уже изменилась'):
        adapter.set_target_streak('Friend', 12, 'one', expected_count=11)
    with patch.object(adapter, '_iter_target_state_paths', wraps=adapter._iter_target_state_paths) as paths:
        assert adapter.set_target_streak('Friend', 12, 'one', expected_count=12) == (0, path)
    paths.assert_called_once_with('Friend', 'one')


def test_set_target_streak_creates_runtime_files_when_missing(tmp_path: Path) -> None:
    target = 'user\u200b.name'
    state_dir = tmp_path / 'profiles' / 'test_profile' / 'state'

    adapter = ProjectAdapter(tmp_path)
    written = adapter.set_target_streak(target, 3, 'test_profile')

    stable = state_dir / f'stats_{safe_name_key(target)}.txt'
    legacy = state_dir / f'stats_{legacy_safe_filename(target)}.txt'
    today = datetime.date.today().strftime('%Y-%m-%d')
    assert written == (1, str(stable))
    assert stable.read_text(encoding='utf-8') == f'3|{today}'
    assert not legacy.exists()


def test_get_target_state_reports_existing_runtime_files(tmp_path: Path) -> None:
    target = 'ᵉʳ.ᵐⁱⁿᵉ'
    state_dir = tmp_path / 'profiles' / 'test_profile' / 'state'
    stable_send = state_dir / f'last_send_{safe_name_key(target)}.txt'
    stable_stats = state_dir / f'stats_{safe_name_key(target)}.txt'
    _write(stable_send, '123.0')
    _write(stable_stats, '5|2026-03-12')

    adapter = ProjectAdapter(tmp_path)
    state = adapter.get_target_state(target, 'test_profile')

    assert state['streak_count'] == 5
    assert stable_send.as_posix() in [p.replace('\\', '/') for p in state['state_files']['last_send']]
    assert stable_stats.as_posix() in [p.replace('\\', '/') for p in state['state_files']['stats']]


def test_get_target_state_reports_time_until_next_send(tmp_path: Path, monkeypatch) -> None:
    target = 'sample'
    state_dir = tmp_path / 'profiles' / 'test_profile' / 'state'
    stable_send = state_dir / f'last_send_{safe_name_key(target)}.txt'
    _write(stable_send, '1000')
    control_dir = tmp_path / 'control'
    control_dir.mkdir(parents=True)
    (control_dir / 'control_state.json').write_text(
        json.dumps({'active_profile': 'test_profile', 'cooldown_hours': 2}),
        encoding='utf-8',
    )
    monkeypatch.setattr(project_adapter.time, 'time', lambda: 1900)
    monkeypatch.setattr(project_adapter.time, 'localtime', lambda value: project_adapter.time.struct_time((1970, 1, 1, 2, 13, 20, 3, 1, 0)))

    state = ProjectAdapter(tmp_path).get_target_state(target, 'test_profile')

    assert state['ready'] is False
    assert state['cooldown_left_s'] == 6300
    assert '1' in state['cooldown_left_text'] and '45' in state['cooldown_left_text']
    assert state['next_send_at'] == 8200
    assert state['next_send_at_text'] == '1970-01-01 02:13:20'
