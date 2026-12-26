from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from yara_app.project_adapter import ProjectAdapter


PHASE_HISTORY_LIMIT = 220
SLOW_PHASE_MS = 5000


def duration(item: dict) -> float:
    try:
        value = float(item.get("elapsed_ms"))
    except (TypeError, ValueError, OverflowError):
        return 0
    return value if math.isfinite(value) else 0


class PerformanceService:
    """Builds UI and worker performance summaries from existing local logs."""

    def __init__(self, adapter: ProjectAdapter) -> None:
        self.adapter = adapter

    @staticmethod
    def _parse_perf_line(line: str) -> dict[str, Any] | None:
        parts = line.rsplit(" ", 4)
        if len(parts) < 5:
            return None
        elapsed_text = parts[-1]
        if not elapsed_text.endswith("ms"):
            return None
        try:
            elapsed_ms = float(elapsed_text[:-2])
        except ValueError:
            return None
        return {
            "time": " ".join(parts[:2]),
            "method": parts[2],
            "path": parts[3],
            "elapsed_ms": elapsed_ms,
            "line": line,
        }

    @staticmethod
    def _timings(events: list[dict], warning_ms: int, critical_ms: int) -> dict[str, Any]:
        worst = max(events, key=duration, default=None)
        warnings = sum(duration(item) >= warning_ms for item in events)
        return {
            "warning_count": warnings,
            "latest": events[-1] if events else None,
            "worst": worst,
            "events": events[-8:][::-1],
            "status": "critical" if worst and duration(worst) >= critical_ms else "warning" if warnings else "ok",
        }

    def app_shell_summary(self) -> dict[str, Any]:
        events = [
            parsed
            for line in self.adapter.tail_file(self.adapter.app_shell_perf_log_path, lines=120)
            if (parsed := self._parse_perf_line(line)) is not None
        ]
        return {
            "exists": self.adapter.app_shell_perf_log_path.exists(),
            "path": str(self.adapter.app_shell_perf_log_path),
            "slow_count": len(events),
            **self._timings(events, 1000, 2500),
        }

    def worker_phase_summary(self, profile_key: str | None = None, *, history=None) -> dict[str, Any]:
        if history is None:
            history = self.adapter.get_run_history(profile_key, limit=PHASE_HISTORY_LIMIT)
        phases = [item for item in history if item.get("event") == "phase_timing" and item.get("elapsed_ms") is not None]
        return {"phase_count": len(phases), **self._timings(phases, SLOW_PHASE_MS, 15000)}

    def summary(self, profile_key: str | None = None, *, history=None) -> dict[str, Any]:
        ui = self.app_shell_summary()
        worker = self.worker_phase_summary(profile_key, history=history)
        status_rank = {"ok": 0, "warning": 1, "critical": 2}
        status = max((ui.get("status", "ok"), worker.get("status", "ok")), key=lambda item: status_rank.get(str(item), 0))
        return {**ui, "status": status, "ui": ui, "worker": worker}
