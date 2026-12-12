from __future__ import annotations

import datetime
import hashlib
import json
import math
import re
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from yara_app.config import (
    CONTROL_DIR,
    CONTROL_STATE_FILE,
    DEFAULT_COOLDOWN_HOURS,
    DEFAULT_MESSAGES,
    DEFAULT_PROFILE_NAME,
    DEFAULT_PROFILES,
    MESSAGE_POOL_FILE,
    PROFILES_FILE,
)
from yara_app.fileio import atomic_write_text, file_lock, read_json, read_text
from yara_app.profile_settings import (
    effective_messages,
    legacy_profile_mapping,
    profile_handle,
    profile_record,
    shared_message_lines,
)


@dataclass(frozen=True)
class Target:
    """One recipient in the active profile."""

    name: str
    profile_url: str | None = None


@dataclass(frozen=True)
class CooldownStatus:
    """Cooldown evaluation for a target."""

    allowed: bool
    hours_passed: float | None
    seconds_left: int


def parse_cooldown_hours(value) -> float:
    hours = float(value or DEFAULT_COOLDOWN_HOURS)
    if not math.isfinite(hours) or hours < 0:
        raise ValueError('Не удалось прочитать интервал отправки.')
    return hours or DEFAULT_COOLDOWN_HOURS


def cooldown_seconds(hours: float) -> int:
    return max(1, math.ceil(parse_cooldown_hours(hours) * 3600))


def remaining_seconds(sent_at: float, duration: int, now: float) -> int:
    # При переводе часов назад обратный отсчёт всё равно ведёт к указанному времени.
    return max(0, math.ceil(sent_at + duration - now))


@dataclass(frozen=True)
class StreakUpdate:
    """Result of updating the streak counter."""

    current_count: int
    is_new_day: bool


@dataclass(frozen=True)
class TargetResult:
    """Processing outcome for one target."""

    target: Target
    success: bool
    skipped: bool = False
    message: str | None = None
    streak_count: int | None = None
    is_new_day: bool = False
    reason: str | None = None
    screenshot_path: Path | None = None
    confirmation: str | None = None
    error: str | None = None


@dataclass
class RunSummary:
    """Aggregated result of a full run."""

    profile_name: str
    total_targets: int
    success_count: int = 0
    skipped_count: int = 0
    failed_count: int = 0
    results: list[TargetResult] = field(default_factory=list)
    duration_seconds: float = 0.0
    run_id: str | None = None
    dry_run: bool = False

    def add(self, result: TargetResult) -> None:
        self.results.append(result)
        if result.success:
            self.success_count += 1
        elif result.skipped or result.reason == 'cooldown':
            self.skipped_count += 1
        else:
            self.failed_count += 1

    def add_result(
        self,
        *,
        target: str,
        success: bool,
        message: str | None = None,
        streak_count: int | None = None,
        skipped: bool = False,
        reason: str | None = None,
        confirmation: str | None = None,
        error: str | None = None,
        screenshot_path: Path | None = None,
    ) -> None:
        """Backward-compatible API kept for legacy tiktok_checker.py.

        Before the merge, ``tiktok_checker.py`` used ``models.RunSummary`` from the
        root module, where results were appended via ``add_result(**kwargs)``.
        The merged project now imports ``RunSummary`` from ``ttbot.models``.
        Keeping this wrapper preserves the old call sites without changing the
        dispatch layer that already uses ``add(TargetResult(...))``.
        """
        effective_reason = 'cooldown' if skipped and reason is None else reason
        self.add(
            TargetResult(
                target=Target(name=target),
                success=success,
                skipped=skipped,
                message=message,
                streak_count=streak_count,
                reason=effective_reason,
                confirmation=confirmation,
                error=error,
                screenshot_path=screenshot_path,
            )
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            'profile_name': self.profile_name,
            'run_id': self.run_id,
            'dry_run': self.dry_run,
            'total_targets': self.total_targets,
            'success_count': self.success_count,
            'skipped_count': self.skipped_count,
            'failed_count': self.failed_count,
            'duration_seconds': round(self.duration_seconds, 2),
            'results': [
                {
                    'target': r.target.name,
                    'profile_url': r.target.profile_url,
                    'success': r.success,
                    'message': r.message,
                    'streak_count': r.streak_count,
                    'is_new_day': r.is_new_day,
                    'reason': r.reason,
                    'confirmation': r.confirmation,
                    'skipped': r.skipped or r.reason == 'cooldown',
                    'screenshot_path': str(r.screenshot_path) if r.screenshot_path else None,
                    'error': r.error,
                }
                for r in self.results
            ],
        }


# Unicode-safe helpers keep user-facing names intact while providing stable
# internal keys for comparisons, matching and file-system state files.

_WHITESPACE_RE = re.compile(r"\s+", re.UNICODE)
_NON_ALNUM_RE = re.compile(r"[\W_]+", re.UNICODE)
_ALLOWED_CONTROL_WHITESPACE = {' ', '\t', '\n', '\r'}


def normalize_display_name(value: str | None) -> str:
    """Return a cleaned display name while preserving its visible meaning.

    - Unicode is normalized with NFKC so compatibility forms become stable.
    - Invisible formatting/control codepoints are removed.
    - Whitespace is collapsed to one space.
    """
    if not value:
        return ''

    normalized = unicodedata.normalize('NFKC', str(value))
    cleaned_chars: list[str] = []
    for char in normalized:
        category = unicodedata.category(char)
        if category in {'Cf', 'Cc', 'Cs'} and char not in _ALLOWED_CONTROL_WHITESPACE:
            continue
        if char == '\xa0':
            char = ' '
        cleaned_chars.append(char)

    collapsed = _WHITESPACE_RE.sub(' ', ''.join(cleaned_chars)).strip()
    return collapsed


DUPLICATE_RECIPIENTS = 'В профиле повторяется имя или ссылка адресата. Проверьте список перед запуском.'


def has_duplicate_recipients(targets: list[dict]) -> bool:
    names = set()
    handles = set()
    for target in targets:
        name = normalize_display_name(target.get('name')).casefold()
        handle = profile_handle(target.get('url'))
        if (name and name in names) or (handle and handle in handles):
            return True
        names.add(name)
        handles.add(handle)
    return False


def legacy_safe_filename(value: str | None) -> str:
    """Historical file-name strategy kept for backwards compatibility."""
    raw = '' if value is None else str(value)
    safe_name = ''.join(c for c in raw if c.isalnum() or c in ('_', '-')).rstrip()
    return safe_name or 'target'


def safe_name_key(value: str | None) -> str:
    """Build a cross-platform stable file key for a target name.

    The visible part stays human-readable when possible, while a short hash keeps
    names unique even after normalization.
    """
    normalized = normalize_display_name(value)
    ascii_slug_source = unicodedata.normalize('NFKD', normalized)
    ascii_slug = ascii_slug_source.encode('ascii', 'ignore').decode('ascii')
    ascii_slug = _NON_ALNUM_RE.sub('_', ascii_slug).strip('_').lower()
    digest_source = normalized or 'target'
    digest = hashlib.sha1(digest_source.encode('utf-8'), usedforsecurity=False).hexdigest()[:10]
    prefix = ascii_slug[:40] if ascii_slug else 'target'
    return f'{prefix}_{digest}'


def target_state_keys(name: str) -> list[str]:
    """Одинаковый приоритет текущего и двух прежних форматов в окне и отправщике."""
    normalized = unicodedata.normalize('NFKC', name)
    slug = unicodedata.normalize('NFKD', normalized).encode('ascii', 'ignore').decode('ascii')
    slug = re.sub(r'[\W_]+', '_', slug).strip('_').lower()[:40] or 'target'
    digest = hashlib.sha1((normalized or 'target').encode('utf-8'), usedforsecurity=False).hexdigest()[:10]
    return list(dict.fromkeys([safe_name_key(name), legacy_safe_filename(name), f'{slug}_{digest}']))


class InvalidSendTime(ValueError):
    def __init__(self, revision=''):
        self.revision = revision
        super().__init__('Не удалось прочитать время отправки. Проверьте чат перед сбросом паузы.')


def read_last_send(paths) -> float | None:
    for path in paths:
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise InvalidSendTime() from exc
        try:
            stamp = float(raw.decode('utf-8-sig').strip())
            if math.isfinite(stamp) and 0 <= stamp < 32_503_680_000:
                return stamp
        except ValueError:
            pass
        raise InvalidSendTime(hashlib.sha256(path.name.encode() + raw).hexdigest())
    return None


class StateStore:
    def __init__(self, state_dir: str | Path, cooldown_hours: float):
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.cooldown_hours = cooldown_hours

    @staticmethod
    def _legacy_safe_name(target_name: str) -> str:
        return legacy_safe_filename(target_name)

    @staticmethod
    def _stable_key(target_name: str) -> str:
        return safe_name_key(target_name)

    def get_target_files(self, target_name: str) -> tuple[Path, Path, Path, Path]:
        stable = self._stable_key(target_name)
        legacy = self._legacy_safe_name(target_name)
        return (
            self.state_dir / f'last_send_{stable}.txt',
            self.state_dir / f'stats_{stable}.txt',
            self.state_dir / f'last_send_{legacy}.txt',
            self.state_dir / f'stats_{legacy}.txt',
        )

    def get_last_send_at(self, target_name: str) -> float | None:
        return read_last_send(self.state_dir / f'last_send_{key}.txt' for key in target_state_keys(target_name))

    def get_cooldown_status(self, target_name: str) -> CooldownStatus:
        sent_at = self.get_last_send_at(target_name)
        if sent_at is None:
            return CooldownStatus(True, None, 0)
        now = time.time()
        seconds_left = remaining_seconds(sent_at, cooldown_seconds(self.cooldown_hours), now)
        return CooldownStatus(seconds_left == 0, max(0, now - sent_at) / 3600, seconds_left)

    def mark_sent_now(self, target_name: str) -> None:
        log_file, _, _, _ = self.get_target_files(target_name)
        atomic_write_text(log_file, str(time.time()))

    def get_streak_count(self, target_name: str) -> int:
        for key in target_state_keys(target_name):
            path = self.state_dir / f'stats_{key}.txt'
            if path.exists():
                try:
                    parts = read_text(path).strip().split('|')
                    return int(parts[0]) if parts and parts[0] else 0
                except Exception:
                    continue
        return 0

    def update_streak_stats(self, target_name: str) -> StreakUpdate:
        _, stats_file, _, _ = self.get_target_files(target_name)
        with file_lock(stats_file):
            return self._update_streak_stats_locked(target_name)

    def _update_streak_stats_locked(self, target_name: str) -> StreakUpdate:
        _, stats_file, _, _ = self.get_target_files(target_name)
        today = datetime.datetime.now().strftime('%Y-%m-%d')
        current_count = 0
        last_send_date = ''
        for key in target_state_keys(target_name):
            path = self.state_dir / f'stats_{key}.txt'
            if path.exists():
                try:
                    parts = read_text(path).strip().split('|')
                    current_count = int(parts[0]) if parts and parts[0] else 0
                    last_send_date = parts[1] if len(parts) > 1 else ''
                    break
                except FileNotFoundError:
                    continue
        is_new_day = last_send_date != today
        if is_new_day:
            current_count += 1
        atomic_write_text(stats_file, f'{current_count}|{today}')
        return StreakUpdate(current_count=current_count, is_new_day=is_new_day)


@dataclass
class ControlState:
    active_profile: str
    cooldown_hours: float
    dry_run: bool
    paused: bool
    stop_requested: bool
    last_run_pid: int | None = None
    last_run_started_at: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            'active_profile': self.active_profile,
            'cooldown_hours': self.cooldown_hours,
            'dry_run': self.dry_run,
            'paused': self.paused,
            'stop_requested': self.stop_requested,
            'last_run_pid': self.last_run_pid,
            'last_run_started_at': self.last_run_started_at,
        }


class ControlStore:
    def __init__(self) -> None:
        CONTROL_DIR.mkdir(parents=True, exist_ok=True)
        self._seed_files()

    def _seed_files(self) -> None:
        with file_lock(PROFILES_FILE):
            if not PROFILES_FILE.exists():
                atomic_write_text(PROFILES_FILE, json.dumps(DEFAULT_PROFILES, ensure_ascii=False, indent=2))
        with file_lock(CONTROL_STATE_FILE):
            if not CONTROL_STATE_FILE.exists():
                state = ControlState(DEFAULT_PROFILE_NAME, DEFAULT_COOLDOWN_HOURS, False, False, False)
                atomic_write_text(CONTROL_STATE_FILE, json.dumps(state.to_dict(), ensure_ascii=False, indent=2))
        with file_lock(MESSAGE_POOL_FILE):
            if not MESSAGE_POOL_FILE.exists():
                atomic_write_text(MESSAGE_POOL_FILE, "\n".join(DEFAULT_MESSAGES) + "\n")

    def load_profiles(self) -> dict[str, list[dict[str, str]]]:
        raw = read_json(PROFILES_FILE)
        if isinstance(raw, list):
            raw = legacy_profile_mapping(raw)
        if not isinstance(raw, dict):
            raise ValueError('Профили должны быть объектом с именами профилей.')
        result = {}
        for key, value in raw.items():
            if isinstance(value, dict) and not value.get('enabled', True):
                result[key] = []
                continue
            targets = value.get('targets', []) if isinstance(value, dict) else value
            if not isinstance(targets, list) or any(not isinstance(item, dict) or not item.get('name') for item in targets):
                raise ValueError(f'Некорректный список адресатов в профиле {key}.')
            result[key] = targets
        return result

    def load_state(self) -> ControlState:
        return self._state_from(read_json(CONTROL_STATE_FILE))

    @staticmethod
    def _state_from(raw) -> ControlState:
        if not isinstance(raw, dict):
            raise ValueError('Состояние worker повреждено; автоматическая перезапись отключена.')
        return ControlState(
            active_profile=raw.get('active_profile', DEFAULT_PROFILE_NAME),
            cooldown_hours=parse_cooldown_hours(raw.get('cooldown_hours')),
            dry_run=bool(raw.get('dry_run', False)),
            paused=bool(raw.get('paused', False)),
            stop_requested=bool(raw.get('stop_requested', False)),
            last_run_pid=raw.get('last_run_pid'),
            last_run_started_at=raw.get('last_run_started_at'),
        )

    def save_state(self, state: ControlState) -> None:
        with file_lock(CONTROL_STATE_FILE):
            raw = read_json(CONTROL_STATE_FILE, {})
            if not isinstance(raw, dict):
                raise ValueError('Состояние worker повреждено; изменения не записаны.')
            atomic_write_text(CONTROL_STATE_FILE, json.dumps({**raw, **state.to_dict()}, ensure_ascii=False, indent=2))

    def update_state(self, **changes: Any) -> ControlState:
        with file_lock(CONTROL_STATE_FILE):
            data = read_json(CONTROL_STATE_FILE)
            new_state = self._state_from(data)
            data.update(changes)
            new_state = self._state_from(data)
            atomic_write_text(CONTROL_STATE_FILE, json.dumps(data, ensure_ascii=False, indent=2))
        return new_state

    def ensure_profile(self, profile_name: str) -> None:
        profiles = self.load_profiles()
        if profile_name not in profiles:
            raise ValueError(f'Профиль {profile_name!r} не найден')
        if has_duplicate_recipients(profiles[profile_name]):
            raise ValueError(DUPLICATE_RECIPIENTS)

    def load_messages(self, profile_name: str | None = None) -> list[str]:
        out = shared_message_lines(read_text(MESSAGE_POOL_FILE))
        if profile_name is not None:
            _, out = effective_messages(profile_record(read_json(PROFILES_FILE), profile_name), out)
        return out
