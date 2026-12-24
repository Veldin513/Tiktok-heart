"""Shared profile and process data, plus errors exposed by the project adapter."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass(slots=True)
class ProfileEntry:
    key: str
    label: str
    enabled: bool = True
    active: bool = False
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class WorkerStatus:
    running: bool
    pid: int | None
    started_at: float | None = None
    command: list[str] | None = None
    queued: bool = False
    queue_position: int | None = None


class DamagedSettings(ValueError):
    def __init__(self, path: Path):
        self.settings_file = 'control' if path.name == 'control_state.json' else 'profiles'
        self.revision = hashlib.sha256(path.read_bytes()).hexdigest()
        super().__init__(f'{path.name} повреждён. Исходный файл сохранён. Проверьте резервные копии.')


class StaleWorkerError(ValueError):
    """The running process no longer matches the one in the desktop dialog."""


class QueueControlError(ValueError):
    """A queue change could not be applied to the displayed jobs."""


class WorkerBusyError(RuntimeError):
    """The operation requires the active send or check to finish first."""

    def __init__(self, message: str = 'Дождитесь окончания отправки или проверки и повторите действие.'):
        super().__init__(message)


class PartialStopError(RuntimeError):
    """The adapter has already recorded a single result for all failed steps."""
