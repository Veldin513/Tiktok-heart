"use strict";

// Keep the warning local. Never send or persist form contents during an update.
function guardUpdateDrafts() {
  const sections = [];
  if (state.messageDirty || state.messageUnconfirmed) sections.push("сообщения");
  if ($("#new-profile-key").value.trim()) sections.push("профили");
  if (targetDrafts.size || $("#new-target-name").value || $("#new-target-url").value) sections.push("адресаты");
  const changed = field => field.value !== field.defaultValue || pendingStreakReads.has(field.closest(".target-item"));
  if ($$("#targets-list [data-streak-input]").some(changed) ||
      [...streakEditors.values()].some(rows => rows.some(row => changed(row.querySelector("[data-streak-input]"))))) {
    sections.push("серии");
  }
  if (state.telegramDirty) sections.push("Telegram");
  if (state.scheduleDirty) sections.push("расписание");
  return sections.join(", ");
}

function setUpdateEditingLock(locked, reason) {
  if (!locked && !state.updateEditingLocked) return;
  state.updateEditingLocked = locked;
  // Leave navigation, stopping, the journal and copying message text available.
  for (const form of $$("#create-profile-form, #profile-targets, #telegram-settings-form, .schedule-panel, " +
      "#message-scope, #message-compare, #view-messages .editor-actions, #message-to-check")) {
    form.inert = locked;
  }
  $("#message-editor").readOnly = locked || (state.messageDirty && !state.messageLoaded);
  $("#update-notice").hidden = !locked;
  $("#update-notice-label").textContent = reason === "restart"
    ? "Чтобы снова редактировать данные, закройте и откройте приложение."
    : reason === "unknown" ? "Проверьте результат обновления перед редактированием."
    : "Пока меняются файлы приложения, редактирование приостановлено.";
}

const updates = (() => {
  let snapshot = {};
  let busy = false;
  let unconfirmed = false;
  let recoveryShown = false;

  function showRecovery(message) {
    if (recoveryShown) return;
    recoveryShown = true;
    if (busy || unconfirmed || snapshot.restart_required || snapshot.current_version) return;
    $("#update-message").textContent = message;
    toast(message);
  }

  const progress = {
    check: "Проверяем версию на GitHub…",
    status: "Проверяем резервную копию…",
    install: "Идёт установка. Оставьте приложение открытым.",
    rollback: "Восстанавливаем файлы приложения. Оставьте приложение открытым."
  };

  function showVersion(version) {
    const current = !unconfirmed && (snapshot.current_version || (!snapshot.restart_required && version));
    $("#update-version").textContent = current ? "v" + current : "";
    $("#update-version").hidden = !current;
  }

  function versionButton(action, version, token) {
    // Старая кнопка не должна подтверждать новую проверку, даже для той же версии.
    const old = $("#update-" + action);
    const button = old.cloneNode(false);
    button.hidden = snapshot.restart_required || !token || !version;
    button.textContent = (action === "install" ? "Установить " : "Вернуть версию ") + (version || "");
    button.onclick = () => {
      if (button.isConnected && !button.hidden) request(action, version, token);
    };
    old.replaceWith(button);
  }

  function render(data) {
    const uncertain = unconfirmed && !data.restart_required;
    unconfirmed = false;
    snapshot = data;
    showVersion();
    const restart = data.restart_required;
    const available = data.available_version ? "Доступна версия " + data.available_version + ". " : "";
    const fallback = restart ? "Перезапустите приложение, чтобы применить изменения."
      : data.rollback_token ? "Доступна резервная копия." : "Для текущей версии нет копии для отката.";
    const note = uncertain ? "Ответ не получен. Сейчас установлена версия " + data.current_version + ". " : "";
    $("#update-message").textContent = note + available + (data.message || fallback);
    $("#update-check").hidden = restart;
    $("#update-status").hidden = restart || !!data.rollback_token;
    $("#update-status").textContent = "Проверить локальную копию";
    versionButton("install", data.available_version, data.install_token);
    versionButton("rollback", data.rollback_version, data.rollback_token);
    if (restart && document.activeElement !== $("#update-message")) {
      toast("Закройте приложение и откройте его снова.");
    }
  }

  async function send(action, body = {}) {
    const data = await postJson("/api/updates/" + action, body);
    if (!data?.current_version && data?.restart_required !== true) throw new Error("Не удалось определить версию приложения.");
    return data;
  }

  async function request(action, version, token) {
    if (busy || snapshot.restart_required || (unconfirmed && action !== "status")) return;
    const control = $("#update-" + action);
    if (state.activeView !== "services" || control.hidden) return;
    const followResult = document.activeElement === control;
    busy = true;
    const message = $("#update-message");
    try {
      const rollback = action === "rollback";
      const modify = action === "install" || rollback;
      let body = {};
      if (modify) {
        if (!token || !version) return;
        const drafts = guardUpdateDrafts();
        const ok = await confirmAction({
          title: (rollback ? "Вернуть версию " : "Установить версию ") + version + "?",
          message: (drafts ? `После перезапуска пропадут несохранённые изменения (${drafts}). Нажмите «Отмена», чтобы вернуться к ним.\n\n` : "") +
            (rollback ? "Файлы приложения будут восстановлены из локальной копии. "
              : "Приложение загрузит файлы из Veldin513/Tiktok-heart на GitHub и сохранит одну копию текущей версии. ") +
            "Профили и настройки сохранятся. После завершения потребуется перезапуск.",
          confirmLabel: drafts ? (rollback ? "Вернуть без сохранения" : "Установить без сохранения")
            : rollback ? "Восстановить" : "Установить",
          danger: rollback || Boolean(drafts)
        });
        if (!ok || state.activeView !== "services" || !control.isConnected || control.hidden) return;
        setUpdateEditingLock(true);
        body = {token};
      }
      $$("#source-updates button").forEach(button => button.disabled = true);
      message.classList.remove("result-warn");
      message.textContent = unconfirmed ? "Проверяем результат…" : progress[action];
      if (followResult) {
        message.focus({preventScroll: true});
        message.scrollIntoView({block: "nearest"});
      }
      let data;
      try {
        data = await send(action, body);
      } catch (error) {
        if (error.restartRequired) {
          render({restart_required: true, message: "Файлы приложения могли измениться. Перезапустите приложение."});
          return;
        }
        if (!modify || (error.status && error.status < 500)) throw error;
        // Потеря ответа не означает отказ. Повторять установку или откат нельзя.
        unconfirmed = true;
        showVersion();
        message.textContent = "Нет ответа. Проверяем установленную версию…";
        data = await send("status");
      }
      render(data);
    } catch (error) {
      // After a failed request neither old confirmation is reliable.
      snapshot = {current_version: snapshot.current_version};
      message.classList.add("result-warn");
      message.textContent = unconfirmed
        ? "Результат не подтверждён. " + (error.status ? error.message : "Проверьте результат после восстановления связи.")
        : error.message || "Не удалось проверить состояние обновления. Повторите проверку.";
      $("#update-check").hidden = unconfirmed;
      if (unconfirmed) $("#update-status").textContent = "Проверить результат";
      $("#update-install").hidden = true;
      $("#update-rollback").hidden = true;
      $("#update-status").hidden = false;
    } finally {
      $$("#source-updates button").forEach(button => button.disabled = false);
      setUpdateEditingLock(Boolean(snapshot.restart_required || unconfirmed),
        snapshot.restart_required ? "restart" : unconfirmed ? "unknown" : undefined);
      busy = false;
      if (state.activeView === "services" && document.activeElement === message) {
        // Keep Enter on a read-only action, even after a lost write response.
        const local = $("#update-status");
        const next = snapshot.restart_required ? message
          : !local.hidden && (unconfirmed || action === "status" || action === "rollback") ? local : $("#update-check");
        next.focus({preventScroll: true});
        $("#source-updates").scrollIntoView({block: "nearest"});
        next.scrollIntoView({block: "nearest"});
      }
    }
  }

  function bind() {
    for (const action of ["check", "status"]) $("#update-" + action).onclick = () => request(action);
  }
  function showRestart() {
    if (busy || snapshot.restart_required) return;
    render({restart_required: true});
    setUpdateEditingLock(true, "restart");
  }

  return {bind, showVersion, showRecovery, showRestart};
})();
