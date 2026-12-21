"""Use the desktop's dedicated Chrome login from the legacy Windows shortcut."""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if __name__ == '__main__':
    sys.path.insert(0, str(PROJECT_ROOT))

from yara_app.fileio import file_lock  # noqa: E402
from yara_app.project_adapter import ProjectAdapter  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('profile', nargs='?')
    key = parser.parse_args(argv).profile or os.getenv('TIKTOK_BOT_PROFILE') or 'default'
    try:
        adapter = ProjectAdapter(PROJECT_ROOT)
        with file_lock(adapter.control_dir / 'worker_launch'):
            if not key.strip() or not any(profile.key == key for profile in adapter.get_profiles()):
                raise ValueError('Выберите существующий профиль в разделе «Браузер».')
            result = adapter.begin_dedicated_login(key)
    except (ValueError, RuntimeError) as exc:
        print(str(exc).replace('worker', 'отправку'), file=sys.stderr)
        return 1
    except OSError:
        print('Не удалось открыть профиль. Повторите вход в разделе «Браузер».', file=sys.stderr)
        return 1
    print('Окно Chrome уже открыто.' if result['already_open'] else 'Открылось отдельное окно Chrome.')
    print('После входа закройте окно Chrome. В разделе «Браузер» нажмите «Я вошёл — проверить».')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
