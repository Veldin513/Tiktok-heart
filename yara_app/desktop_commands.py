"""Desktop commands. Validate input and return data without HTTP or UI state."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from yara_app.project_types import StaleWorkerError

if TYPE_CHECKING:
    from yara_app.project_adapter import ProjectAdapter

Payload = dict[str, Any]


def browser_profile_key(adapter: ProjectAdapter, value: Any) -> str:
    # Удалённый или пустой профиль не должен незаметно стать профилем расписания.
    if not isinstance(value, str) or not value.strip() or not any(p.key == value for p in adapter.get_profiles()):
        raise ValueError("Выберите существующий профиль для работы с браузером.")
    return value


def process_action(adapter: ProjectAdapter, payload: Payload) -> Any:
    action = str(payload.get("action") or "").strip()
    if action == "start_all":
        result = adapter.start_all()
    elif action == "stop_all":
        result = adapter.stop_all()
    elif action == "restart_all":
        result = adapter.restart_all(expected=payload)
    elif action == "start_worker":
        result = adapter.start_worker()
    elif action == "stop_worker":
        worker = payload.get('worker')
        if not isinstance(worker, dict):
            raise StaleWorkerError('Обновите данные текущего запуска перед остановкой.')
        result = adapter.stop_displayed_worker(None, worker.get('pid'), worker.get('started_at'))
    elif action == "restart_worker":
        result = adapter.restart_worker(expected=payload)
    elif action == "start_telegram":
        result = adapter.start_telegram_bot()
    elif action == "stop_telegram":
        result = adapter.stop_telegram_bot()
    elif action == "clear_telegram_lock":
        result = adapter.clear_telegram_lock()
    elif action == "reset_runtime_flags":
        result = adapter.reset_runtime_flags(expected_token=str(payload.get('resume_token') or ''))
    elif action == "set_pause":
        paused = payload.get('paused')
        if type(paused) is not bool:
            raise ValueError('Выберите действие с паузой заново.')
        result = adapter.set_paused(paused, expected_token=str(payload.get('resume_token') or ''))
    elif action == "toggle_pause":
        raise ValueError('Окно устарело. Откройте приложение заново.')
    elif action == "set_dry_run":
        requested = payload.get("enabled")
        if type(requested) is not bool:
            raise ValueError("Выберите режим запуска заново.")
        state = adapter.set_dry_run(requested)
        result = {"dry_run": state["dry_run"]}
    elif action == "toggle_dry_run":
        raise ValueError("Окно устарело. Откройте приложение заново и выберите режим запуска.")
    else:
        raise ValueError(f"Unknown action: {action}")
    if action in {"set_pause", "reset_runtime_flags"}:
        result = {"paused": bool(result["paused"]), "stop_requested": bool(result.get("stop_requested"))}
    return result


def profile_action(adapter: ProjectAdapter, payload: Payload) -> Any:
    action = str(payload.get("action") or "").strip()
    key = str(payload.get("profile_key") or "").strip()
    if action == "create":
        return adapter.create_profile(key)
    # Index-only actions can point to another profile after the list changes.
    if not key or action == "toggle":
        raise ValueError("Обновите список и выберите профиль заново.")
    if action in {"rename", "archive", "restore"}:
        revision = payload.get("revision")
        if not isinstance(revision, str) or not revision:
            raise ValueError("Обновите список и выберите профиль заново.")
        if action == "rename":
            entry = adapter.rename_profile(key, payload.get("name"), revision)
        elif action == "archive":
            entry = adapter.archive_profile(key, revision)
        else:
            entry = adapter.restore_profile(key, revision)
        return {"key": entry.key, "label": entry.label}
    if action == "set_active":
        return adapter.set_active_profile_key(key)
    if action in {"enable", "disable"}:
        return adapter.set_profile_enabled(key, action == "enable")
    if action == "start":
        return adapter.start_displayed_profile(key, payload.get("launch_revision"))
    if action == "stop":
        return adapter.stop_displayed_worker(key, payload.get("pid"), payload.get("started_at"))
    if action == "cancel_queue":
        removed = adapter.worker_queue().cancel(key, expected_token=payload.get("cancel_token") or "")
        return {"removed": removed}
    raise ValueError(f"Unknown profile action: {action}")


def message_pool(adapter: ProjectAdapter, payload: Payload) -> Any:
    revision = str(payload.get('revision') or '')
    if not revision:
        raise ValueError('Сначала загрузите общий набор сообщений.')
    text = str(payload.get("text") or "")
    if bool(payload.get("normalize", True)):
        text = adapter.normalize_message_pool_text(text)
    return adapter.save_message_pool_text_raw(
        text, expected_revision=revision, backup=bool(payload.get("backup", True)),
    )


def profile_messages(adapter: ProjectAdapter, payload: Payload) -> Any:
    revision = str(payload.get('revision') or '')
    if not revision:
        raise ValueError('Сначала загрузите сообщения профиля.')
    shared = payload.get('use_shared') is True
    pool_revision = str(payload.get('shared_revision') or '')
    if shared and not pool_revision:
        raise ValueError('Сначала проверьте общий набор и подтвердите переход заново.')
    return adapter.save_profile_messages(
        str(payload.get("profile_key") or ""), str(payload.get("text") or ""),
        use_shared=shared, expected_revision=revision,
        expected_shared_revision=pool_revision if shared else None,
    )


def message_pool_backup(adapter: ProjectAdapter, payload: Payload) -> Any:
    text = payload.get("text")
    backup = adapter.create_message_pool_backup(str(text) if text is not None else None)
    return {"path": str(backup), "name": backup.name}


def target_action(adapter: ProjectAdapter, payload: Payload) -> Any:
    action = str(payload.get("action") or "").strip()
    key = str(payload.get("profile_key") or "")
    name = str(payload.get("target_name") or "").strip()
    if not name:
        raise ValueError("target_name is required")
    url = payload.get("profile_url")
    if action == "add":
        return adapter.add_target(key, name, str(url or ""))
    if action == "remove":
        return adapter.remove_target(key, int(payload.get("index", -1)), expected_name=name, expected_url=url)
    if action not in {"reset_cooldown", "set_streak", "confirm_visible"}:
        raise ValueError(f"Unknown target action: {action}")

    with adapter.displayed_target(key, name, str(url or "")):
        guard = str(payload.get("reviewed_guard") or "")
        if action == "confirm_visible":
            return {"until": adapter.confirm_visible_message(name, key or None, guard)}
        if action == "reset_cooldown":
            removed, path = adapter.reset_target_cooldown(name, key or None, reviewed_guard=guard)
            return {"removed": removed, "path": path}
        if "expected_streak" not in payload:
            raise ValueError("Обновите список адресатов перед сохранением серии.")
        value = payload.get("value")
        written, path = adapter.set_target_streak(name, value, key or None, expected_count=payload["expected_streak"])
        return {"written": written, "path": path, "value": value}


def project_backup(adapter: ProjectAdapter, _payload: Payload) -> Any:
    return adapter.create_public_project_backup()


def auth_backup(adapter: ProjectAdapter, payload: Payload) -> Any:
    return adapter.create_auth_backup(
        profile_key=browser_profile_key(adapter, payload.get("bot_profile_key")),
    )


def import_chrome(adapter: ProjectAdapter, payload: Payload) -> Any:
    return adapter.import_google_chrome_profile(
        chrome_profile_id=str(payload.get("chrome_profile_id") or "Default"),
        bot_profile_key=browser_profile_key(adapter, payload.get("bot_profile_key")),
        copy_mode=str(payload.get("copy_mode") or "tiktok_session"),
    )


def import_chrome_request(adapter: ProjectAdapter, payload: Payload) -> Any:
    return adapter.import_chrome_request(
        request_text=payload.get("request_text", ""),
        bot_profile_key=browser_profile_key(adapter, payload.get("bot_profile_key")),
    )


def compact_browser(adapter: ProjectAdapter, payload: Payload) -> Any:
    return adapter.compact_browser_profile(
        profile_key=browser_profile_key(adapter, payload.get("bot_profile_key")),
        filter_cookies=bool(payload.get("filter_cookies", True)),
    )


def prune_browser_backups(adapter: ProjectAdapter, payload: Payload) -> Any:
    profile_key = browser_profile_key(adapter, payload.get("bot_profile_key"))
    keep_latest = int(payload.get("keep_latest") or 1)
    browser_result = adapter.prune_browser_backups(profile_key=profile_key, keep_latest=keep_latest)
    auth_result = adapter.prune_auth_backups(profile_key=profile_key, keep_latest=keep_latest)
    return {
        **browser_result,
        "removed_count": int(browser_result.get("removed_count") or 0) + int(auth_result.get("removed_count") or 0),
        "freed_bytes": int(browser_result.get("freed_bytes") or 0) + int(auth_result.get("freed_bytes") or 0),
        "browser_backups": browser_result,
        "auth_backups": auth_result,
    }


def delete_backups(adapter: ProjectAdapter, payload: Payload) -> Any:
    raw_items = payload.get("items") or []
    if not isinstance(raw_items, list):
        raise ValueError("items must be a list")
    items = [item for item in raw_items if isinstance(item, dict)]
    return adapter.delete_selected_backups(
        profile_key=browser_profile_key(adapter, payload.get("bot_profile_key")),
        selections=items,
    )


def restore_auth_backup(adapter: ProjectAdapter, payload: Payload) -> Any:
    include_global = payload.get("include_global", False)
    if type(include_global) is not bool:
        raise ValueError("Уточните, нужно ли восстанавливать общие настройки.")
    return adapter.restore_auth_backup(
        profile_key=browser_profile_key(adapter, payload.get("bot_profile_key")),
        backup_name=str(payload.get("name") or ""),
        include_global=include_global,
        expected_revision=payload.get('revision'),
    )


def validate_auth_backup(adapter: ProjectAdapter, payload: Payload) -> Any:
    return adapter.validate_auth_backup(
        profile_key=browser_profile_key(adapter, payload.get("bot_profile_key")),
        backup_name=str(payload.get("name") or ""),
        include_global=bool(payload.get("include_global", False)),
        deep=bool(payload.get("deep", False)),
    )


def maintenance(adapter: ProjectAdapter, payload: Payload) -> Any:
    return adapter.run_maintenance(
        profile_key=browser_profile_key(adapter, payload.get("bot_profile_key")),
    )


def worker_self_test(adapter: ProjectAdapter, payload: Payload) -> Any:
    return adapter.worker_starter_self_test(
        no_browser=bool(payload.get("no_browser", True)),
    )
