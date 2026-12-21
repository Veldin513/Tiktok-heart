from __future__ import annotations

from pathlib import Path

from tests.support.project import write_json
from yara_app.project_adapter import ProjectAdapter


def test_profiles_dict_structure(tmp_path: Path) -> None:
    write_json(
        tmp_path / "control" / "profiles.json",
        {
            "alpha": {"name": "Alpha", "enabled": True},
            "beta": {"name": "Beta", "enabled": False},
        },
    )
    adapter = ProjectAdapter(tmp_path)
    profiles = adapter.get_profiles()
    assert len(profiles) == 2
    assert profiles[0].label == "Alpha"
    assert profiles[1].enabled is False


def test_toggle_profile_in_list(tmp_path: Path) -> None:
    write_json(
        tmp_path / "control" / "profiles.json",
        [
            {"name": "One", "enabled": True},
            {"name": "Two", "enabled": False},
        ],
    )
    adapter = ProjectAdapter(tmp_path)
    updated = adapter.toggle_profile(1)
    assert updated.enabled is True


def test_mapping_profiles_can_be_selected_by_key_without_fake_toggle(tmp_path: Path) -> None:
    write_json(
        tmp_path / "control" / "profiles.json",
        {
            "alpha": [{"name": "Alpha target", "url": "@alpha"}],
            "beta": [{"name": "Beta target", "url": "@beta"}],
        },
    )
    adapter = ProjectAdapter(tmp_path)

    profiles = adapter.get_profiles()
    assert all(profile.enabled for profile in profiles)
    assert not any(profile.raw["supports_enabled"] for profile in profiles)

    updated = adapter.set_active_profile_key("beta")

    assert updated.key == "beta"
    assert adapter.get_control_state()["active_profile"] == "beta"
    assert next(profile for profile in adapter.get_profiles() if profile.key == "beta").active is True


def test_mapping_profile_with_enabled_flag_can_be_toggled_by_key(tmp_path: Path) -> None:
    write_json(
        tmp_path / "control" / "profiles.json",
        {
            "alpha": {"name": "Alpha", "enabled": True, "targets": []},
            "beta": {"name": "Beta", "enabled": False, "targets": []},
        },
    )
    adapter = ProjectAdapter(tmp_path)

    updated = adapter.toggle_profile_key("beta")

    assert updated.enabled is True
    assert adapter._read_json(adapter.profiles_path, {})["beta"]["enabled"] is True


def test_message_pool_stats(tmp_path: Path) -> None:
    (tmp_path / "message_pool.txt").write_text("hello\n\nworld\n", encoding="utf-8")
    adapter = ProjectAdapter(tmp_path)
    stats = adapter.get_message_pool_stats()
    assert stats["count"] == 2



def test_message_pool_raw_save_and_backup(tmp_path: Path) -> None:
    adapter = ProjectAdapter(tmp_path)
    adapter.save_message_pool_text_raw('hello\nhello\n# keep\n')
    assert (tmp_path / 'message_pool.txt').read_text(encoding='utf-8') == 'hello\nhello\n# keep\n'
    backup = adapter.create_message_pool_backup('manual\nbackup\n')
    assert backup.exists()
    assert backup.read_text(encoding='utf-8') == 'manual\nbackup\n'


def test_current_run_snapshot_reads_active_profile_artifacts(tmp_path: Path) -> None:
    write_json(tmp_path / 'control' / 'profiles.json', {'alpha': []})
    write_json(tmp_path / 'control' / 'control_state.json', {'active_profile': 'alpha'})
    artifacts = tmp_path / 'profiles' / 'alpha' / 'artifacts'
    artifacts.mkdir(parents=True)
    write_json(tmp_path / 'tiktok_checker.py', {'noop': True})
    write_json(artifacts / 'run_state.json', {'status': 'running', 'current_target': 'alice', 'total_targets': 3})
    write_json(artifacts / 'run_summary.json', {
        'profile_name': 'alpha',
        'total_targets': 3,
        'success_count': 1,
        'skipped_count': 1,
        'failed_count': 0,
        'duration_seconds': 42,
        'results': [],
    })

    adapter = ProjectAdapter(tmp_path)
    snapshot = adapter.get_current_run_snapshot()

    assert snapshot['status'] == 'running'
    assert snapshot['current_target'] == 'alice'
    assert snapshot['success_count'] == 1
    assert snapshot['total_targets'] == 3


def test_legacy_render_methods_exist_and_return_text(tmp_path):
    adapter = ProjectAdapter(tmp_path)
    adapter.ensure_runtime_files()

    status = adapter.render_status_text()
    messages = adapter.render_messages_text()
    diagnostics = adapter.render_diagnostics_text()
    page_text, chunk, total_pages = adapter.render_profiles_page(page=0, page_size=6)

    assert 'Worker' in status
    assert 'Telegram' in status
    assert status.count('\n') >= 5
    assert messages.strip()
    assert diagnostics.strip()
    assert page_text.strip()
    assert isinstance(chunk, list)
    assert total_pages >= 1
