"""Build a test installation with inert scripts and disposable control files."""
import json
import time
from pathlib import Path

from yara_app.project_adapter import ProjectAdapter


def write_text(path: Path, text: str = "data") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')


def write_json(path: Path, payload) -> None:
    write_text(path, json.dumps(payload, ensure_ascii=False, indent=2))


def write_telegram_lock(adapter: ProjectAdapter, pid: int) -> None:
    write_json(adapter.telegram_lock_path, {"pid": pid, "updated_at": time.time()})


def setup_project(tmp_path: Path, profile: str = 'test_profile') -> ProjectAdapter:
    (tmp_path / 'tiktok_checker.py').write_text('print("ok")\n', encoding='utf-8')
    (tmp_path / 'telegram_control_bot.py').write_text('print("tg")\n', encoding='utf-8')
    write_json(tmp_path / 'control' / 'profiles.json', {profile: []})
    write_json(tmp_path / 'control' / 'control_state.json', {'active_profile': profile})
    return ProjectAdapter(tmp_path)
