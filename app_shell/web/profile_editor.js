"use strict";

const profileEditor = (() => {
  let editing = null;
  let pending = false;
  const archived = key => state.diagnostics?.profiles?.archived?.find(item => item.key === key);

  function render(items) {
    const group = $("#deleted-profiles");
    group.hidden = !items.length;
    if (group.hidden) group.open = false;
    $("#deleted-count").textContent = items.length;
    updateMarkup($("#deleted-list"), items.map(({key, label}) => `
      <div>
        <span>${escapeHtml(label)}${key !== label ? `<small>${escapeHtml(key)}</small>` : ""}</span>
        <button class="btn secondary" data-restore-profile="${escapeHtml(key)}"
          aria-label="Восстановить профиль ${escapeHtml(label)}">Восстановить</button>
      </div>`).join(""));
  }

  function deleteReason({key, active}) {
    if (active || state.diagnostics.profiles.items.length === 1) {
      return "Для удаления сначала назначьте другой профиль по расписанию.";
    }
    if (state.messageScope === key && (state.messageDirty || state.messageUnconfirmed)) {
      return "Перед удалением сохраните изменения в «Сообщениях».";
    }
    const current = $("#add-target-form").dataset.profile === key;
    if (pendingTargetAdds.has(key) || targetDrafts.has(key) || streakEditors.has(key) ||
        (current && ($("#new-target-name").value || $("#new-target-url").value ||
         $$("#targets-list [data-streak-input]").some(streakChanged)))) {
      return "Перед удалением завершите правки адресатов и серий.";
    }
    return "";
  }

  function open(key) {
    const profile = findProfile(key);
    if (!profile || pending || state.updateEditingLocked) return;
    editing = profile;
    const field = $("#profile-edit-name");
    field.value = profile.label;
    field.removeAttribute("aria-invalid");
    $("#profile-edit-key").textContent = key;
    const reason = deleteReason(profile);
    $("#profile-edit-status").textContent = reason;
    $("#profile-edit-status").classList.remove("edit-error");
    $("#profile-delete").disabled = !!reason;
    $("#profile-editor").showModal();
    field.select();
  }

  function reveal(key) {
    const card = $$("#profiles-list .profile-item").find(item => item.dataset.profileKey === key);
    if (!card || state.activeView !== "profiles") return;
    if (card.hidden) {
      $("#profile-search").value = "";
      filterProfileList();
    }
    card.querySelector(".profile-top").focus({preventScroll: true});
    card.scrollIntoView({block: "nearest"});
    flashChange(card);
  }

  async function save(action, profile, button) {
    if (pending || !profile || state.updateEditingLocked) return;
    const {key, edit_revision: revision} = profile;
    const selected = state.selectedProfileKey;
    const dialog = $("#profile-editor");
    const field = $("#profile-edit-name");
    const status = $("#profile-edit-status");
    const data = {action, profile_key: key, revision};
    if (action === "rename") {
      data.name = field.value.trim();
      if (!data.name) {
        status.classList.add("edit-error");
        status.textContent = "Введите имя профиля.";
        field.setAttribute("aria-invalid", "true");
        field.focus();
        status.scrollIntoView({block: "nearest"});
        return;
      }
      if (data.name === profile.label) return dialog.close();
    }
    pending = true;
    try {
      if (action === "archive" && !await confirmAction({
        title: "Удалить профиль?",
        message: `Профиль «${profile.label}» (${key}) исчезнет из списков запуска в приложении и Telegram. Вход в TikTok, адресаты и история сохранятся на компьютере. Вернуть профиль можно в разделе «Удалённые профили».`,
        confirmLabel: "Удалить",
      })) return;
      button.setAttribute("aria-busy", "true");
      button.disabled = true;
      field.readOnly = true;
      $("#profile-edit-save").disabled = $("#profile-delete").disabled = $("#profile-edit-cancel").disabled = true;
      const {confirmed} = await postSetup("/api/profile-action", data);
      const refreshed = await syncSetup();
      const current = findProfile(key);
      const applied = action === "archive" ? archived(key) && !current :
        action === "rename" ? current?.label === data.name : current && !archived(key);
      if (!confirmed && !(refreshed && applied)) {
        throw new Error("Нет подтверждения. Обновите список профилей перед повтором.");
      }
      if (dialog.open) dialog.close();
      if (!refreshed || !applied) {
        toast("Изменения сохранены. Обновите список профилей.", "warn");
        return;
      }
      const selectRestored = action === "restore" && state.activeView === "profiles" &&
        state.selectedProfileKey === selected && (document.activeElement === document.body || document.activeElement === button);
      if (selectRestored) {
        state.selectedProfileKey = key;
        renderProfiles(state.diagnostics);
      }
      if (action === "archive") {
        $("#deleted-profiles summary").focus();
        toast("Профиль перемещён в «Удалённые профили».", "ok");
      } else {
        if (selectRestored || action === "rename") reveal(key);
        toast(action === "restore" ? "Профиль восстановлен." : "Имя профиля сохранено.", "ok");
      }
    } catch (error) {
      if (!dialog.open) return showError(error);
      status.classList.add("edit-error");
      status.textContent = error.message;
      if (document.activeElement === document.body || document.activeElement === dialog) field.focus();
      status.scrollIntoView({block: "nearest"});
    } finally {
      pending = false;
      button.removeAttribute("aria-busy");
      button.disabled = false;
      field.readOnly = false;
      $("#profile-edit-save").disabled = $("#profile-edit-cancel").disabled = false;
      if (dialog.open) $("#profile-delete").disabled = !!deleteReason(profile);
    }
  }

  function bind() {
    const dialog = $("#profile-editor");
    onButtonClick("[data-edit-profile]", button => open(button.dataset.editProfile));
    onButtonClick("[data-restore-profile]", button => save("restore", archived(button.dataset.restoreProfile), button));
    dialog.querySelector("form").onsubmit = event => {
      event.preventDefault();
      save("rename", editing, $("#profile-edit-save"));
    };
    $("#profile-edit-cancel").onclick = () => dialog.close();
    $("#profile-delete").onclick = () => save("archive", editing, $("#profile-delete"));
    $("#profile-edit-name").oninput = ({target}) => {
      if (!target.hasAttribute("aria-invalid") || !target.value.trim()) return;
      target.removeAttribute("aria-invalid");
      $("#profile-edit-status").classList.remove("edit-error");
      $("#profile-edit-status").textContent = deleteReason(editing);
    };
    dialog.onclose = () => {
      // Если за время редактирования карточка сменилась, браузеру некуда вернуть фокус.
      if (dialog.open || state.activeView !== "profiles") return;
      if (document.activeElement !== document.body && !dialog.contains(document.activeElement)) return;
      const button = $$("[data-edit-profile]").find(el => el.dataset.editProfile === editing.key && el.offsetWidth);
      (button || $("#profiles-list .selected:not([hidden]) .profile-top") || $("#profile-search")).focus({preventScroll: true});
    };
    dialog.oncancel = event => { if (pending) event.preventDefault(); };
    dialog.onkeydown = event => {
      event.stopPropagation();
      if (event.key === "F5" || controlKey(event) === "R") event.preventDefault();
    };
  }
  return {bind, render};
})();
