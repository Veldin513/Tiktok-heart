"""Runs only while there is queued work; no scheduled polling."""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

if __name__ == "__main__" and any(
    (ROOT / "release" / "source_updates" / name).exists() for name in ("installing.json", "rolling_back.json")
):
    from yara_app.source_updates import recover_entrypoint
    recover_entrypoint(ROOT, __file__)

from yara_app.journal_writer import JournalHandler  # noqa: E402
from yara_app.project_adapter import ProjectAdapter  # noqa: E402
from yara_app.worker_queue import WorkerQueue  # noqa: E402


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--base-dir', type=Path, default=ROOT)
    args = parser.parse_args()
    adapter = ProjectAdapter(args.base_dir)
    logging.basicConfig(level=logging.INFO, force=True, handlers=[
        JournalHandler(adapter.common_logs_dir / 'worker_queue.log'),
    ])
    try:
        WorkerQueue(adapter).run()
    except Exception as exc:
        logging.error('Работа очереди прервана (%s). Проверьте очередь и итоги запусков.', type(exc).__name__)
        raise SystemExit(1) from None


if __name__ == '__main__':
    main()
