"""Profile readiness, launch revisions and worker run history."""
from __future__ import annotations

import hashlib
import json
import math
import re
from codecs import BOM_UTF8
from typing import Any

from yara_app.fileio import file_lock
from yara_app.performance import SLOW_PHASE_MS, duration
from yara_app.profile_settings import active_profile_record, effective_messages, shared_message_lines
from yara_app.run_activity import display_run
from yara_app.run_history import history_revision as run_history_revision
from yara_app.run_history import read_history_tail, run_file_stat
from yara_app.run_results import attempt_reason, is_check_run, outcome
from yara_app.ttbot.models import parse_cooldown_hours


class RunOverview:
    """ProjectAdapter methods shared by desktop, diagnostics and Telegram."""

    def queue_snapshot(self, profile_key: str | None = None, *, include_recipients: bool = False) -> dict[str, Any]:
        # Здесь считаем готовых адресатов одного профиля и время до следующей отправки.
        # Очерёдность запуска самих профилей показывает WorkerQueue.snapshot().
        profiles, _, state = self._profile_snapshot()
        selected_key = str(profile_key or str(state["active_profile"]).strip() or self._active_profile_name())
        profile = next((item for item in profiles if item.key == selected_key), None)
        return self._recipient_queue(selected_key, profile, state, include_recipients=include_recipients)

    def _target_rows(self, profile, state):
        cooldown = parse_cooldown_hours(state.get("cooldown_hours"))
        for target in profile.raw.get("targets") or ():
            name = str(target.get("name") or target.get("url") or "")
            yield {"name": name, "url": target.get("url"),
                   "state": self.get_target_state(name, profile.key, cooldown_hours=cooldown)}

    def _recipient_queue(self, selected_key, profile, state, *, rows=None, include_recipients=False):
        """Use the same recipient readings as the visible cards for this refresh only."""
        if profile is None or profile.raw.get('duplicate_targets'):
            return {
                "profile_key": selected_key or "default",
                "target_count": profile.raw['target_count'] if profile else 0,
                "duplicate_targets": bool(profile),
                "ready_count": 0,
                "cooldown_count": 0,
                "unconfirmed_count": 0,
                "next_target": "",
                "next_send_at": None,
                "next_send_at_text": "",
                "next_send_in_s": 0,
                "next_send_in_text": "проверьте адресатов" if profile else "профиль не найден",
            }

        if rows is None:
            rows = self._target_rows(profile, state)
        ready_count = 0
        cooldown_count = 0
        unconfirmed_count = 0
        next_item: dict[str, Any] = {}
        recipients = []
        for row in rows:
            name, target_state = row["name"], row["state"]
            if include_recipients:
                recipients.append({
                    'name': name, 'ready': bool(target_state.get('ready')),
                    'unconfirmed': bool(target_state.get('delivery_unconfirmed')),
                    'next_send_at': target_state.get('next_send_at'),
                    'streak': target_state.get('streak_count'),
                    'cooldown_progress_percent': target_state.get('cooldown_progress_percent'),
                })
            if target_state.get("ready"):
                ready_count += 1
                continue
            if target_state.get('delivery_unconfirmed'):
                unconfirmed_count += 1
                continue
            cooldown_count += 1
            next_send_at = target_state.get("next_send_at")
            if next_send_at and (not next_item or float(next_send_at) < float(next_item["next_send_at"])):
                next_item = {
                    "target": name,
                    "next_send_at": next_send_at,
                    "next_send_at_text": target_state.get("next_send_at_text") or "",
                    "next_send_in_s": int(target_state.get("cooldown_left_s") or 0),
                    "next_send_in_text": target_state.get("cooldown_left_text") or "",
                }

        return {
            "profile_key": profile.key,
            "target_count": ready_count + cooldown_count + unconfirmed_count,
            **({'recipients': recipients} if include_recipients else {}),
            "ready_count": ready_count,
            "cooldown_count": cooldown_count,
            "unconfirmed_count": unconfirmed_count,
            "next_target": str(next_item.get("target") or ""),
            "next_send_at": next_item.get("next_send_at"),
            "next_send_at_text": str(next_item.get("next_send_at_text") or ""),
            "next_send_in_s": int(next_item.get("next_send_in_s") or 0),
            "next_send_in_text": str(next_item.get("next_send_in_text") or ("сейчас" if ready_count else "нет данных")),
        }

    def _desktop_launch_contexts(self, profiles, state):
        """Read the shared version once per snapshot. Only expose the revision to the UI."""
        from yara_app.worker_queue import launch_revision

        shared_version = ...  # None means the shared file is missing.
        contexts = {}
        for profile in profiles:
            source = profile.raw.get('source')
            settings = source.get('message_settings') if isinstance(source, dict) else None
            if isinstance(settings, dict) and settings.get('source') == 'personal':
                version = settings
            else:
                if shared_version is ...:
                    try:
                        shared_version = self._message_pool_version()
                    except OSError:
                        shared_version = 'unavailable'
                version = shared_version
            revision = launch_revision(profile, {'revision': version}, state.get('dry_run'))
            contexts[profile.key] = (revision, version)
        return contexts

    def _desktop_launch_context(self, profile, state):
        return self._desktop_launch_contexts((profile,), state)[profile.key]

    def _desktop_message_summary(self, profile, version):
        # Сводка и кнопка запуска относятся к одной версии сообщений.
        # Текст личного набора не отправляем в окно при обновлении главной.
        record = profile.raw.get('source')
        try:
            source, values = effective_messages(record if isinstance(record, dict) else {})
            if source == 'personal':
                return {'source': source, 'count': len(values)}
            if version == 'unavailable':
                return {'source': source, 'count': 0, 'error': True}
            cached = self._shared_message_count
            if cached and cached[0] == version:
                count = cached[1]
            else:
                count = len(shared_message_lines(self.get_message_pool_text()))
                if version is not None:
                    self._shared_message_count = (version, count)
            return {'source': source, 'count': count}
        except (OSError, ValueError):
            return {'source': 'personal' if isinstance(version, dict) else 'shared', 'count': 0, 'error': True}

    def active_message_stats(self, profiles, state, *, contexts=None):
        """Counts for the scheduled profile only. Keep personal text out of status responses."""
        profile = next((p for p in profiles if p.key == state.get('active_profile')), None)
        if profile is None:
            return {'source': 'shared', 'count': 0, 'unique_count': 0, 'missing_profile': True}
        _, version = contexts[profile.key] if contexts is not None else self._desktop_launch_context(profile, state)
        summary = self._desktop_message_summary(profile, version)
        return {**summary, 'unique_count': summary['count']}

    @staticmethod
    def _profile_list_revision(profiles, contexts) -> str:
        # Быстрая сводка сообщает окну, когда изменились список или кнопки запуска.
        rows = [(p.key, p.label, p.enabled, p.active, p.raw.get('supports_enabled'),
                 contexts[p.key][0]) for p in profiles]
        return hashlib.sha256(json.dumps(rows, ensure_ascii=False).encode()).hexdigest()[:24]

    def _check_displayed_launch(self, profile_key, revision):
        profiles, _, state = self._profile_snapshot()
        profile = next((p for p in profiles if p.key == profile_key), None)
        if state.get('stop_requested'):
            raise ValueError('Остановка ещё не завершена. Обновите состояние перед запуском.')
        if not profile or self._desktop_launch_context(profile, state)[0] != revision:
            raise ValueError('Настройки изменились. Обновите страницу и проверьте профиль перед запуском.')
        if not profile.raw.get('targets') or not self.get_profile_messages(profile_key)['count']:
            raise ValueError('Добавьте адресата и текст сообщения перед запуском.')
        if not self.profile_login_confirmed(profile_key):
            raise ValueError('Вход не подтверждён. Проверьте профиль в разделе «Браузер».')
        if not profile.enabled or profile.raw.get('duplicate_targets') or state.get('paused'):
            raise ValueError('Запуск недоступен. Проверьте профиль и общую паузу.')

    def start_displayed_profile(self, profile_key, revision):
        with file_lock(self.control_dir / 'worker_launch'):
            self._check_displayed_launch(profile_key, revision)
            return self.start_profile_worker(profile_key)

    def get_profile_overview(self, profile_key: str, *, compact: bool = False) -> dict[str, Any]:
        profiles, _, state = self._profile_snapshot()
        profile = next((p for p in profiles if p.key == profile_key), None)
        if profile is None:
            raise ValueError('Выберите существующий профиль.')
        browser = self.browser_profile_live_status(profile_key)
        queue = self._recipient_queue(profile_key, profile, state, include_recipients=True)
        history = {} if compact else self.get_run_history_snapshot(profile_key)
        history_revision = run_history_revision(self._bot_profile_root(profile_key) / 'artifacts' / 'run_history.jsonl')
        revision, version = self._desktop_launch_context(profile, state)
        if compact:
            messages = {}
            message_summary = self._desktop_message_summary(profile, version)
        else:
            messages = self._messages_from_record(profile_key, active_profile_record(profile.raw['source']))
            message_summary = {'source': messages['source'], 'count': messages['count']}
        if not profile.enabled:
            readiness = {'label': 'Профиль выключен', 'kind': 'warn', 'action': 'profiles'}
        elif profile.raw.get('duplicate_targets'):
            readiness = {'label': 'Адресаты повторяются', 'kind': 'warn', 'action': 'profiles'}
        elif not profile.raw.get('targets'):
            readiness = {'label': 'Добавьте адресата', 'kind': 'warn', 'action': 'profiles'}
        elif browser.get('session_import_required') or not self.profile_login_confirmed(profile_key):
            readiness = {'label': 'Нужен вход в TikTok', 'kind': 'warn', 'action': 'browser'}
        elif queue.get('unconfirmed_count'):
            readiness = {'label': 'Проверьте предыдущую отправку', 'kind': 'warn', 'action': 'profiles'}
        elif not message_summary['count']:
            label = 'Проверьте сообщения' if message_summary.get('error') else 'Добавьте сообщение'
            readiness = {'label': label, 'kind': 'warn', 'action': 'messages'}
        else:
            readiness = {'label': 'Можно запустить', 'kind': 'ok', 'action': None}
        run = self.get_current_run_snapshot(profile_key)
        if history_revision == 'empty' and run.get('run_id') and run.get('completed_at'):
            history_revision = 'summary:' + run['run_id']
        running = self.get_profile_worker_status(profile_key, state=state).running
        return {'profile_key': profile.key, 'label': profile.label, 'enabled': profile.enabled,
                'launch_revision': revision, 'dry_run': bool(state.get('dry_run')),
                'worker_running': running,
                'targets': profile.raw.get('targets') or [], 'readiness': readiness,
                'queue': queue, 'browser': browser, 'run': display_run(self, run, running, revision=history_revision),
                'history': history, 'history_revision': history_revision, 'scheduled': profile.active,
                'messages': messages, 'message_summary': message_summary}

    def get_current_run_snapshot(self, profile_key: str | None = None, *, interruptions=None,
                                 file_checks=None) -> dict[str, Any]:
        profile = str(profile_key or self._active_profile_name() or 'default')
        artifacts_dir = self._bot_profile_root(profile) / 'artifacts'
        run_state_path = artifacts_dir / "run_state.json"
        run_summary_path = artifacts_dir / "run_summary.json"

        def record(value):
            if not isinstance(value, dict) or value.get('profile_name', profile) != profile:
                return {}
            identity = value.get('run_id')
            if identity is not None and not (isinstance(identity, str) and re.fullmatch(r'[a-f0-9]{32}', identity)):
                return {}
            return value

        def number(value, convert=float):
            try:
                parsed = convert(value)
                return parsed if math.isfinite(parsed) and parsed >= 0 else 0
            except (TypeError, ValueError, OverflowError):
                return 0

        def artifact(path):
            # Missing is normal before the first run. A present but unreadable
            # state may belong to a newer attempt than the last good summary.
            info = None
            try:
                info = run_file_stat(path)
                value = record(self._read_json(path, {})) or None
            except FileNotFoundError:
                value = {}
            except (OSError, RecursionError):
                value = None
            if file_checks is not None and path in (run_state_path, run_summary_path):
                file_checks[path] = info, value is not None
            return value

        run_state = artifact(run_state_path)
        run_summary = artifact(run_summary_path)
        state_exists = run_state != {}
        summary_exists = run_summary != {}
        unreadable = run_state is None or (not run_state and run_summary is None)
        if unreadable:
            run_state = {'status': 'unknown', 'reason': 'run_unreadable'}
            run_summary = {}
        elif run_summary is None:
            run_summary = {}
        # Старые файлы без номера запуска совместимы между собой. С данными
        # другой попытки их нельзя объединять, даже если профиль тот же.
        run_id = (run_state or run_summary).get('run_id')
        # The worker writes the final summary first. A failed state write must
        # not leave the same attempt apparently running or claim another run.
        if (run_id and run_summary.get('run_id') == run_id
                and run_state.get('status') in {'starting', 'running'}
                and run_summary.get('status') in {'success', 'partial', 'skipped', 'failed', 'stopped'}
                and number(run_summary.get('completed_at'))):
            run_state = {}
        interrupted = self.worker_queue().interrupted_runs(profile) if interruptions is None else interruptions
        if interrupted and not unreadable:
            latest = interrupted[0]
            current = run_state or run_summary
            last_update = number(current.get('completed_at')) or number(current.get('timestamp'))
            # A late dispatcher restart must not hide a newer manual run.
            if (latest['run_id'] == run_id and not number(current.get('completed_at'))
                    or latest['run_id'] != run_id and latest['started_at'] > last_update):
                run_state = latest
                run_id = latest['run_id']
        summary = {}
        for source in (record(run_state.get('summary')), run_summary):
            if source.get('run_id') == run_id:
                summary.update(source)
        results = summary.get('results')
        results = [item for item in results if isinstance(item, dict)] if isinstance(results, list) else []
        if 'results' in summary:
            summary['results'] = results
        for key in ('success_count', 'skipped_count', 'failed_count', 'total_targets'):
            if key in summary:
                summary[key] = number(summary[key], int)
        if 'duration_seconds' in summary:
            summary['duration_seconds'] = number(summary['duration_seconds'])
        success_count = summary.get("success_count", 0)
        skipped_count = summary.get("skipped_count", 0)
        failed_count = summary.get("failed_count", 0)
        status = str(run_state.get("status") or summary.get("status") or ("idle" if summary else "unknown"))
        if status == "idle" and summary:
            if any(item.get('reason') in ('stop_requested', 'paused') for item in results):
                status = 'stopped'
            elif failed_count or (success_count and skipped_count):
                status = "partial" if success_count else "failed"
            elif success_count:
                status = "success"
            elif skipped_count:
                status = "skipped"
        completed_at = number(run_state.get('completed_at')) or number(summary.get('completed_at'))
        updated_at = completed_at or number(run_state.get("timestamp")) or number(summary.get('timestamp'))
        reason = str(run_state.get('reason') or attempt_reason(summary, results))
        notification = run_state.get('notification') or summary.get('notification')
        if run_id:
            report = artifact(artifacts_dir / f'notification_{run_id}.json') or {}
            if report.get('run_id') == run_id and isinstance(report.get('notification'), dict):
                notification = report['notification']

        result = {**summary, 'status': status, 'reason': reason, 'dry_run': run_state.get('dry_run', summary.get('dry_run'))}
        dry_run = is_check_run(result, results)
        is_active = status in {"starting", "running"}
        return {
            "profile_name": profile,
            "run_id": run_id,
            "dry_run": dry_run,
            "outcome": outcome(result),
            "notification": notification,
            "artifacts_dir": str(artifacts_dir),
            "run_state_path": str(run_state_path),
            "run_summary_path": str(run_summary_path),
            "state_exists": state_exists,
            "summary_exists": summary_exists,
            "status": status,
            "reason": reason,
            "updated_at": updated_at or None,
            "completed_at": completed_at or None,
            "is_active": is_active,
            "current_target": run_state.get("current_target"),
            "total_targets": number(run_state.get("total_targets"), int) or summary.get("total_targets", 0),
            "success_count": success_count,
            "delivery_verified": (bool(run_id) or not is_active) and success_count > 0 and sum(
                1 for result in results if result.get('success') is True
                and result.get('confirmation') == 'server_ack'
            ) == success_count,
            "skipped_count": skipped_count,
            "failed_count": failed_count,
            "duration_seconds": summary.get("duration_seconds", 0),
            "results_count": len(results),
            "summary": summary,
        }

    def get_run_history(self, profile_key: str | None = None, *, limit: int = 40) -> list[dict[str, Any]]:
        return self.get_run_history_snapshot(profile_key, limit=limit)['items']

    def get_run_history_snapshot(self, profile_key: str | None = None, *, limit: int = 40,
                                 status_limit: int | None = None) -> dict[str, Any]:
        """Only report damaged lines in the visible window, even if timing stats need older events."""
        profile = str(profile_key or self._active_profile_name() or "default")
        history_path = self._bot_profile_root(profile) / 'artifacts' / 'run_history.jsonl'
        limit = max(1, min(300, int(limit)))
        items: list[dict[str, Any]] = []
        try:
            raw, truncated, incomplete = read_history_tail(history_path)
        except OSError:
            return {'items': [], 'status': 'unavailable', 'message': 'Не удалось прочитать историю. Не повторяйте отправку без проверки чата.'}
        if not raw and not truncated:
            return {'items': [], 'status': 'empty', 'message': 'Отправок пока нет.'}
        damaged = 0
        # Split bytes so CR/LF delimit records but Unicode separators inside JSON survive.
        for line in reversed(raw.splitlines()):
            line = line.removeprefix(BOM_UTF8)
            if not line.strip(b' \t'):
                continue
            try:
                payload = json.loads(line.decode('utf-8'))
            except (ValueError, RecursionError):
                payload = None
            if isinstance(payload, dict) and payload.get('profile_name', profile) == profile:
                payload.setdefault("profile_name", profile)
                payload['outcome'] = outcome(payload)
                items.append(payload)
                if len(items) == limit:
                    break
            elif status_limit is None or len(items) < status_limit:
                damaged += 1
        items.reverse()
        partial = damaged or incomplete
        return {'items': items, 'status': 'partial' if partial else 'ok' if items else 'empty',
                'message': 'Часть истории не удалось прочитать.' if partial else '',
                'damaged_records': damaged, 'older_records_omitted': truncated}

    def worker_lifecycle_summary(self, profile_key: str | None = None, *, limit: int = 12, history=None) -> dict[str, Any]:
        window = max(limit * 4, 40)
        if history is None:
            history = self.get_run_history(profile_key, limit=window)
        events = [
            item for item in history[-window:]
            if item.get("event") in {"lifecycle", "phase_timing", "run_started", "run_finished", "run_failed"}
        ]
        recent = events[-limit:]
        last = recent[-1] if recent else {}
        slow_count = sum(item.get("event") == "phase_timing" and duration(item) >= SLOW_PHASE_MS for item in recent)
        return {
            "profile_key": str(profile_key or self._active_profile_name() or "default"),
            "last": last,
            "events": recent,
            "event_count": len(recent),
            "slow_count": slow_count,
            "last_stage": str(last.get("stage") or last.get("phase") or last.get("event") or ""),
        }
