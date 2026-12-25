"use strict";

function browserAuthStatus(browser = {}) {
  if (browser.manual_login_pending) return { label: "Выполняется вход", kind: "critical", details: "Завершите или отмените вход в TikTok." };
  if (browser.session_import_required || browser.session_validation?.valid === false) return { label: "Нужен вход", kind: "critical", details: "Последняя проверка не подтвердила вход; откройте отдельный Chrome в разделе «Браузер»." };
  if (browser.needs_recovery) return { label: "Профиль не читается", kind: "critical", details: "Не удалось прочитать данные входа. Проверьте раздел «Браузер»." };
  if (!browser.default_profile_exists || !browser.cookies_exists) return { label: "Профиль не готов", kind: "warning", details: "Проверьте профиль и перенос входа в разделе «Браузер»." };
  if (browser.session_validation?.valid === true) return { label: "Проверена ранее", kind: "ok", details: `Последняя успешная проверка: ${formatDate(browser.session_validation.checked_at)}. Текущий вход удалённо не проверялся.` };
  return { label: "Вход не проверен", kind: "info", details: "Cookies сохранены; результат проверки входа ещё не записан. Это не означает потерю авторизации." };
}

function renderBrowser(browser, {loading = false, error = false} = {}) {
  const badge = $("#browser-auth-state");
  const note = $("#browser-auth-note");
  const dl = $("#browser-kv");
  const pruneButton = $("#prune-backups-button");
  const selected = $("#bot-profile").value;
  const previous = state.selectedBrowserProfile;
  const next = $("#browser-next");
  state.selectedBrowserProfile = selected && !loading && !error ? browser : null;
  updateBrowserLoginControls();
  // Keep the open details steady on refresh, but never carry over login actions or a different profile.
  if (loading && previous?.profile_key === selected && !previous.manual_login_pending && next.hidden) {
    pruneButton.disabled = true;
    return;
  }
  const size = state.selectedBrowserProfile?.size_bytes;
  $("#browser-profile-size").textContent = Number.isFinite(size) && size > 0 ? formatBytes(size) : "";
  const manualLogin = Boolean(state.selectedBrowserProfile?.manual_login_pending);
  next.hidden = !selected || loading || error || manualLogin || state.loginInProgress ||
    browser.profile_key !== selected || browser.session_import_required || browser.needs_recovery ||
    browser.session_validation?.valid === false || !state.diagnostics?.profile_login_confirmed?.[selected];
  next.dataset.profile = next.hidden ? "" : selected;
  $("#dedicated-login-actions").hidden = !manualLogin;
  $("#dedicated-login-open").textContent = manualLogin ? "Снова открыть TikTok" : "Открыть TikTok";
  dl.replaceChildren();
  if (!selected || loading || error) {
    const hasProfiles = Boolean($("#bot-profile").querySelector("option[value]:not([value=''])"));
    badge.textContent = !selected ? (hasProfiles ? "Профиль не выбран" : "Нет профиля")
      : error ? "Ошибка загрузки" : "Загрузка…";
    badge.className = error && selected ? "badge bad" : "badge info";
    note.textContent = !selected ? (hasProfiles ? "Выберите профиль из списка." : "Создайте профиль, чтобы войти в TikTok.")
      : error ? "Не удалось получить данные профиля. Нажмите «Обновить»." : "";
    $("#browser-storage").replaceChildren();
    const backups = $("#backup-list");
    if (!loading || backups.dataset.profile !== selected) {
      backups.replaceChildren();
      delete backups.dataset.signature;
      updateSelectedBackupButton();
    }
    pruneButton.disabled = true;
    pruneButton.textContent = "Удалить старые копии";
    return;
  }
  const auth = browserAuthStatus(browser);
  const tone = manualLogin ? "info" : ({critical: "bad", warning: "warn"}[auth.kind] || auth.kind);
  badge.className = `badge ${tone}`;
  badge.textContent = auth.kind === "ok" ? "Вход проверен ранее" : auth.label;
  note.textContent = manualLogin && !manualLoginRevision(selected) ? "Обновите данные профиля перед проверкой или отменой входа."
    : manualLogin ? "Войдите в TikTok, закройте отдельное окно Chrome и нажмите «Я вошёл — проверить»."
    : auth.kind === "warning" ? "Выберите способ входа для этого профиля."
    : browser.session_import_required || browser.session_validation?.valid === false
      ? "Последняя проверка не подтвердила вход. Войдите в TikTok ещё раз."
      : auth.details;
  const rows = [
    ["Ключ профиля", browser.profile_key],
    ["Данные профиля", browser.exists ? "есть" : "нет"],
    ["Размер", formatBytes(browser.size_bytes)],
    ["Основной профиль", browser.default_profile_exists ? "готов" : "не найден"],
    ["Настройки браузера", browser.local_state_exists ? "готовы" : "не найдены"],
    ["Браузер отправки", browser.browser_channel === "chrome" ? "Google Chrome (скрыто)" : "Chromium"],
    ["Ручной вход", browser.manual_login_pending ? "Требуется закрыть отдельный Chrome и проверить вход" : "не выполняется"],
    ["Пауза авторизации", browser.auth_backoff_left ? `${Math.ceil(browser.auth_backoff_left / 60)} мин` : "нет"],
    ["Снимки браузера", backupSummary(browser.backup_count, browser.backup_bytes)],
    ["Копии входа", backupSummary(browser.auth_backup_count, browser.auth_backup_bytes)],
    ["Путь к профилю", browser.user_data_dir],
  ];
  for (const [key, value] of rows) {
    const dt = document.createElement("dt");
    const dd = document.createElement("dd");
    dt.textContent = key;
    dd.textContent = text(value);
    dl.append(dt, dd);
  }
  renderBrowserStorage(browser);
  renderBackupList([...(browser.latest_auth_backups || []), ...(browser.latest_backups || [])]);
  pruneButton.disabled = Boolean(state.restoreProfile) || !hasOldBackups(browser);
  pruneButton.textContent = hasOldBackups(browser)
    ? "Удалить старые копии"
    : "Старых копий нет";
}

function hasOldBackups(browser) {
  // Сервер сохраняет последнюю копию каждого вида по отдельности.
  return Number(browser?.backup_count) > 1 || Number(browser?.auth_backup_count) > 1;
}

function renderBrowserStorage(browser) {
  const box = $("#browser-storage");
  const userData = Number(browser.size_bytes || 0);
  const backup = Number(browser.backup_bytes || 0) + Number(browser.auth_backup_bytes || 0);
  box.replaceChildren();
  const total = userData + backup;
  if (!total) return;
  const rows = [
    ["Профиль", userData, "active"],
    ["Резервные копии", backup, "backup"],
  ];
  for (const [label, size, kind] of rows) {
    const row = document.createElement("div");
    row.className = "storage-row";
    const name = document.createElement("div");
    name.textContent = label;
    const track = document.createElement("div");
    track.className = `storage-track ${kind}`;
    const fill = document.createElement("span");
    fill.style.width = `${Math.round(size / total * 100)}%`;
    const value = document.createElement("div");
    value.textContent = size ? formatBytes(size) : "нет";
    track.appendChild(fill);
    row.append(name, track, value);
    box.appendChild(row);
  }
}

function renderBackupList(backups) {
  const box = $("#backup-list");
  const key = $("#bot-profile").value;
  const data = backups.slice(0, 8);
  const signature = JSON.stringify(data.map(({ name, kind, revision, valid, encrypted, has_browser, modified_at, size_bytes, entry_count }) =>
    [name, kind, revision, valid, encrypted, has_browser, modified_at, size_bytes, entry_count]));
  if (box.dataset.profile === key && box.dataset.signature === signature) {
    updateSelectedBackupButton();
    return;
  }
  const selected = box.dataset.profile === key ? selectedBackupItems() : [];
  box.replaceChildren();
  box.dataset.profile = key;
  box.dataset.signature = signature;
  if (!data.length) {
    const empty = document.createElement("div");
    empty.className = "hint";
    empty.textContent = "Резервных копий пока нет";
    box.append(empty);
  }
  for (const backup of data) {
    const item = document.createElement("label");
    item.className = "backup-item";
    item.title = backup.name;
    const checkbox = document.createElement("input");
    checkbox.type = "checkbox";
    checkbox.className = "backup-check";
    checkbox.dataset.backupKind = backup.kind || "";
    checkbox.dataset.backupName = backup.name || "";
    checkbox.dataset.backupValid = backup.valid === false ? "0" : "1";
    checkbox.dataset.dataOnly = String(backup.has_browser === false);
    checkbox.dataset.revision = backup.revision || "";
    checkbox.checked = selected.some(s => s.kind === backup.kind && s.name === backup.name
      && s.revision && s.revision === backup.revision && s.valid === (backup.valid !== false));
    const name = document.createElement("span");
    name.className = "backup-name";
    const auth = backup.kind === "auth";
    const type = !auth ? "Снимок браузера" : backup.has_browser === false ? "Данные без входа" : "Копия входа";
    name.textContent = type + " · " + formatDate(backup.modified_at);
    const meta = document.createElement("span");
    meta.className = "backup-meta";
    const note = backup.valid === false ? "Не прошла проверку"
      : backup.encrypted ? "Зашифрована · проверим при восстановлении"
      : auth ? "Файлов в копии " + Number(backup.entry_count || 0) : "";
    meta.textContent = [formatBytes(backup.size_bytes), note].filter(Boolean).join(" · ");
    const body = document.createElement("span");
    body.append(name, meta);
    item.append(checkbox, body);
    box.appendChild(item);
  }
  updateSelectedBackupButton();
}

function selectedBackupItems() {
  return $$(".backup-check:checked").map((item) => ({
    kind: item.dataset.backupKind || "",
    name: item.dataset.backupName || "",
    revision: item.dataset.revision || undefined,
    dataOnly: item.dataset.dataOnly === "true",
    valid: item.dataset.backupValid !== "0",
  })).filter((item) => item.kind && item.name);
}

function updateSelectedBackupButton() {
  const selected = selectedBackupItems();
  const profile = state.selectedBrowserProfile;
  const counts = [profile?.backup_count, profile?.auth_backup_count];
  const total = counts.every(Number.isInteger) ? counts[0] + counts[1] : null;
  setPlainText("#browser-copy-count", selected.length
    ? "Выбрано " + selected.length + (total ? " из " + total : "")
    : total === null ? "" : total ? "Всего " + total : "Нет копий");
  const busy = Boolean(state.restoreProfile);
  const remove = $("#delete-selected-backups-button");
  const restore = $("#restore-selected-backup-button");
  const single = selected.length === 1 && selected[0].kind === "auth" ? selected[0] : null;
  remove.disabled = busy || !selected.length;
  remove.textContent = "Удалить выбранные" + (selected.length ? " · " + selected.length : "");
  restore.disabled = busy || !single?.valid;
  restore.textContent = busy ? "Восстанавливаем…" : single && !single.valid
    ? "Копия не прошла проверку" : single?.dataOnly ? "Восстановить данные" : "Восстановить вход";
  restore.setAttribute("aria-busy", String(busy));
  for (const input of $$(".backup-check")) input.disabled = busy;
}

function renderSelectors(diag) {
  const chromeSelect = $("#chrome-profile");
  const botSelect = $("#bot-profile");
  const chromeProfiles = (diag.chrome_profiles && diag.chrome_profiles.items) || [];
  const botProfiles = (diag.profiles && diag.profiles.items) || [];
  const oldChrome = chromeSelect.value;
  const oldBot = botSelect.value;

  chromeSelect.innerHTML = chromeProfiles.map((profile) => (
    `<option value="${escapeHtml(profile.id)}">${escapeHtml(profile.label || profile.id)}</option>`
  )).join("") || '<option value="">По умолчанию (Default)</option>';
  botSelect.replaceChildren(...profileOptions(botProfiles));
  if (oldChrome && chromeProfiles.length) chromeSelect.value = oldChrome;
  const activeProfile = (diag.state && diag.state.active_profile) || "";
  const selectedProfile = state.loginProfile || oldBot || (botSelect.dataset.missing ? "" : activeProfile);
  if (selectedProfile && botProfiles.some(p => p.key === selectedProfile)) {
    botSelect.value = selectedProfile;
  } else if (oldBot || state.loginProfile || botSelect.dataset.missing) {
    const option = new Option("Профиль недоступен. Выберите другой", "");
    option.disabled = true;
    botSelect.prepend(option);
    botSelect.value = "";
    botSelect.dataset.missing = "true";
  }
}

function openBrowserProfile(key) {
  if (state.loginInProgress) { toast("Сначала завершите или отмените вход."); return; }
  const select = $("#bot-profile");
  if (!Array.from(select.options).some(option => option.value === key)) {
    toast("Профиль недоступен. Обновите список профилей.");
    return;
  }
  select.value = key;
  activateView("browser");
  loadSelectedBrowserProfile().catch(showError);
}

function manualLoginRevision(key) {
  const browser = state.selectedBrowserProfile;
  if (browser?.profile_key !== key || !browser.manual_login_pending) return "";
  const revision = browser.manual_login_revision;
  return typeof revision === "string" && revision.length === 16 ? revision : "";
}

function updateBrowserLoginControls() {
  const key = $("#bot-profile").value;
  const pending = state.dedicatedLoginPending.get(key);
  $("#browser-next").disabled = state.loginInProgress || Boolean(pending);
  $("#dedicated-login-result").setAttribute("aria-busy", String(Boolean(pending)));
  const busy = !key || state.loginInProgress || Boolean(pending);
  for (const button of $$('[data-login-method], #dedicated-login-open')) button.disabled = busy;
  const canFinish = !busy && Boolean(manualLoginRevision(key));
  $("#dedicated-login-verify").disabled = !canFinish;
  $("#dedicated-login-cancel").disabled = !canFinish;
  if (pending) $("#dedicated-login-result").textContent = pending;
}

let failedBrowserProfile = "";

function retryBrowserProfileOnReturn() {
  if (!failedBrowserProfile) return;
  // Profile shortcuts start their own request immediately after activateView.
  queueMicrotask(() => {
    if (state.activeView === "browser" && failedBrowserProfile && failedBrowserProfile === $("#bot-profile").value) {
      loadSelectedBrowserProfile().catch(showError);
    }
  });
}

async function loadSelectedBrowserProfile(snapshot) {
  const select = $("#bot-profile");
  const key = select.value;
  failedBrowserProfile = "";
  select.title = select.selectedOptions[0]?.text || "";
  const request = ++state.browserRequest;
  if (key) delete select.dataset.missing;
  if (state.browserSelection !== key) {
    state.browserSelection = key;
    $("#session-request").value = "";
    $("#dedicated-login-result").classList.remove("error");
    for (const id of ["auth-backup-result", "session-import-result", "dedicated-login-result"]) {
      setPlainText("#" + id, "");
      delete $("#" + id).dataset.needsRefresh;
    }
    if (!state.loginInProgress) setPlainText("#simple-login-status", key ? "Для QR-кода нужен телефон с TikTok." : "");
    for (const button of $$('#auth-backup-button, #import-button, #compact-browser-button, #session-import-button, #view-browser [data-open-kind="browser_profile"]')) {
      button.disabled = !key;
    }
  }
  if (!key) { renderBrowser({}, {error: true}); return; }
  if (snapshot?.profile_key === key) { renderBrowser(snapshot); return; }
  renderBrowser({}, {loading: true});
  try {
    const browser = await api(`/api/browser-profile?profile_key=${encodeURIComponent(key)}`);
    if (request !== state.browserRequest || key !== select.value) return;
    if (browser?.profile_key !== key) throw new Error("Не удалось проверить выбранный профиль браузера.");
    renderBrowser(browser);
  } catch (error) {
    if (request !== state.browserRequest || key !== select.value) return;
    failedBrowserProfile = key;
    renderBrowser({}, {error: true});
    throw error;
  }
}

async function confirmBrowserAction(options) {
  const key = $("#bot-profile").value;
  if (!key) { toast("Сначала выберите профиль браузера."); return false; }
  if (!await confirmAction(options)) return false;
  if (key === $("#bot-profile").value) return true;
  toast("Профиль изменился. Проверьте выбор и повторите действие.");
  return false;
}

function bindSimpleLogin() {
  let loginId = "";
  try { loginId = sessionStorage.getItem("tiktok-heart-login") || ""; } catch {}
  const remember = (id) => {
    try {
      if (id) sessionStorage.setItem("tiktok-heart-login", id);
      else sessionStorage.removeItem("tiktok-heart-login");
    } catch {}
  };
  let timer = null;
  let currentField = null;
  let revision = null;
  const terminal = new Set(["done", "failed", "cancelled"]);
  const setLoginBusy = (active, key) => {
    const select = $("#bot-profile");
    state.loginInProgress = active;
    $("#view-browser").classList.toggle("login-active", active);
    state.loginProfile = active ? key || state.loginProfile : null;
    select.disabled = active;
    if (state.loginProfile && select.value !== state.loginProfile && select.options.length) {
      select.value = state.loginProfile;
      loadSelectedBrowserProfile().catch(showError);
    }
    updateBrowserLoginControls();
  };
  const show = (result) => {
    if (result.id && result.id !== loginId) return;
    $("#simple-login-status").textContent = result.message;
    const active = !terminal.has(result.stage);
    setLoginBusy(active, result.profile);
    $("#simple-login-actions").hidden = !active;
    $("#simple-login-refresh").hidden = result.stage !== "qr";
    $("#simple-login-request_code").hidden = result.stage !== "code" && result.stage !== "code_request";
    $("#simple-login-check").hidden = result.stage !== "qr" && result.stage !== "waiting";
    $("#simple-login-qr").hidden = !result.has_photo;
    if (result.has_photo && result.revision !== revision) {
      revision = result.revision;
      $("#simple-login-qr").src = `/api/login/photo?id=${encodeURIComponent(loginId)}&v=${revision}`;
    }
    if (!result.has_photo) $("#simple-login-qr").removeAttribute("src");
    $("#simple-login-form").hidden = !result.field;
    if (result.field !== currentField) {
      currentField = result.field;
      const input = $("#simple-login-value");
      input.value = "";
      input.type = result.field === "password" ? "password" : "text";
      input.autocomplete = result.field === "password" ? "new-password" : "off";
      input.inputMode = result.field === "code" ? "numeric" : "text";
      input.maxLength = result.field === "code" ? 10 : 200;
      $("#simple-login-label").textContent = ({ identifier: "Логин или почта", password: "Пароль", code: "Код подтверждения" })[result.field] || "";
      if (result.field) input.focus();
    }
    if (!active) {
      clearTimeout(timer);
      remember("");
      loginId = "";
      if (result.stage === "done") refresh({full: true}).catch(() => {});
    }
  };
  const poll = async () => {
    clearTimeout(timer);
    if (!loginId) return;
    const requestedId = loginId;
    try {
      const result = await api(`/api/login/status?id=${encodeURIComponent(requestedId)}`);
      if (loginId !== requestedId) return;
      show(result);
      if (loginId) timer = setTimeout(poll, 1500);
    } catch (error) {
      if (loginId !== requestedId) return;
      if (!error.message.includes("Вход уже закрыт")) {
        $("#simple-login-status").textContent = "Связь с приложением прервалась. Подождите…";
        $("#simple-login-value").value = "";
        $("#simple-login-form").hidden = true;
        currentField = null;
        timer = setTimeout(poll, 3000);
        return;
      }
      $("#simple-login-status").textContent = error.message;
      $("#simple-login-value").value = "";
      remember("");
      loginId = "";
      setLoginBusy(false);
      $("#simple-login-form").hidden = true;
      $("#simple-login-actions").hidden = true;
      $("#simple-login-qr").hidden = true;
      $("#simple-login-qr").removeAttribute("src");
    }
  };
  $$('[data-login-method]').forEach((button) => button.addEventListener("click", async () => {
    const key = $("#bot-profile").value;
    if (!key || state.loginInProgress || state.dedicatedLoginPending.has(key)) return;
    try {
      setLoginBusy(true, key);
      $("#simple-login-status").textContent = "Открываем вход…";
      const result = await postJson('/api/login/start', {profile: key, method: button.dataset.loginMethod});
      loginId = result.id;
      revision = null;
      remember(loginId);
      show(result);
      if (loginId) timer = setTimeout(poll, 500);
    } catch (error) {
      $("#simple-login-status").textContent = error.message;
      setLoginBusy(false);
    }
  }));
  $("#simple-login-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const input = $("#simple-login-value");
    const value = input.value;
    input.value = "";
    try {
      show(await postJson('/api/login/input', {id: loginId, value}));
    } catch (error) { $("#simple-login-status").textContent = error.message; }
  });
  for (const action of ["check", "refresh", "cancel", "request_code"]) {
    $(`#simple-login-${action}`).addEventListener("click", async () => {
      try {
        $("#simple-login-value").value = "";
        show(await postJson(`/api/login/${action}`, {id: loginId}));
      } catch (error) { $("#simple-login-status").textContent = error.message; }
    });
  }
  setLoginBusy(Boolean(loginId));
  if (loginId) poll();
}

let protectionRequest = 0;
let recoveryRequest = 0;
let protectionKeyId = null;

function clearRecoveryResult() {
  ++recoveryRequest;
  $("#protection-phrase").value = "";
  $("#protection-recovery-path").textContent = "";
  $("#protection-recovery-result").hidden = true;
}

function resetLegacyRecovery() {
  ++protectionRequest;
  protectionKeyId = null;
  clearRecoveryResult();
  $("#protection-restore-form").reset();
  $("#protection-recovery").hidden = true;
  $("#protection-restore-form").hidden = true;
  $("#protection-recovery-warning").hidden = true;
  $("#protection-status").textContent = "";
  $("#legacy-recovery").hidden = true;
}

async function loadLegacyRecovery() {
  if (state.activeView !== "browser") return;
  const request = ++protectionRequest;
  let data;
  try {
    data = await api('/api/protection');
  } catch {
    if (request === protectionRequest) {
      if (!$("#legacy-recovery").hidden) toast("Не удалось проверить доступ к прежним профилям. Нажмите «Обновить».");
      resetLegacyRecovery();
    }
    return;
  }
  if (request !== protectionRequest || state.activeView !== "browser") return;
  if (!data?.enabled || data.automatic) {
    resetLegacyRecovery();
    return;
  }
  const available = Boolean(data.key_available);
  const keyId = available ? data.key_id : null;
  const hadKey = !$("#protection-recovery").hidden;
  if (protectionKeyId !== keyId || hadKey !== available) {
    clearRecoveryResult();
    $("#protection-restore-form").reset();
    $("#protection-recovery-warning").hidden = true;
  }
  protectionKeyId = keyId;
  $("#legacy-recovery").hidden = false;
  $("#protection-recovery").hidden = !available;
  $("#protection-restore-form").hidden = available;
  $("#protection-status").textContent = data.error || (available
    ? "Чтобы перенести прежние профили на другой компьютер, сохраните файл и фразу восстановления."
    : "Выберите файл .heart-recovery и введите фразу, сохранённую в прежней версии.");
}

function bindLegacyRecovery() {
  const showRecovery = async () => {
    const button = $("#protection-recovery");
    if (button.disabled || button.hidden || $("#legacy-recovery").hidden || state.activeView !== "browser") return;
    clearRecoveryResult();
    const request = recoveryRequest;
    button.disabled = true;
    try {
      const data = await postJson('/api/protection/recovery', {});
      if (request !== recoveryRequest || state.activeView !== "browser") return;
      if (data.key_id && data.key_id !== protectionKeyId) {
        throw new Error("Ключ изменился. Обновите данные и создайте файл восстановления заново.");
      }
      $("#protection-recovery-path").textContent = `Файл сохранён: ${data.path}`;
      $("#protection-phrase").value = data.phrase;
      $("#protection-recovery-result").hidden = false;
      $("#protection-recovery-warning").hidden = true;
    } catch (error) {
      if (request !== recoveryRequest || state.activeView !== "browser") return;
      const warning = $("#protection-recovery-warning");
      warning.textContent = "Не удалось получить данные восстановления. " + error.message;
      warning.hidden = false;
      throw error;
    } finally { button.disabled = false; }
  };
  $("#protection-recovery").addEventListener("click", () => showRecovery().catch(showError));
  $("#protection-hide-phrase").addEventListener("click", clearRecoveryResult);
  $("#protection-restore-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    if (state.activeView !== "browser" || $("#legacy-recovery").hidden || event.currentTarget.hidden) return;
    const input = $("#protection-restore-phrase");
    const phrase = input.value;
    input.value = "";
    const button = event.currentTarget.querySelector('button');
    if (button.disabled) return;
    const request = recoveryRequest;
    button.disabled = true;
    try {
      const file = $("#protection-file").files[0];
      if (!file || file.size > 65536) throw new Error('Выберите небольшой файл восстановления .heart-recovery.');
      const packageData = JSON.parse(await file.text());
      if (request !== recoveryRequest || state.activeView !== "browser") return;
      await postJson('/api/protection/restore', {package: packageData, phrase});
      await loadLegacyRecovery();
      await refresh({ full: true });
      toast("Прежний ключ восстановлен.", "ok");
    } catch (error) { showError(error); }
    finally { button.disabled = false; }
  });
}

function bindBrowserActions() {
  bindLegacyRecovery();
  bindSimpleLogin();

  $("#browser-next").addEventListener("click", async event => {
    const key = event.currentTarget.dataset.profile;
    if (!key || key !== $("#bot-profile").value || state.loginInProgress ||
        state.dedicatedLoginPending.has(key) || !state.diagnostics?.profile_login_confirmed?.[key]) return;
    if (await selectMessageScope(key)) activateView("messages");
  });

  $("#bot-profile").addEventListener("change", () => {
    loadSelectedBrowserProfile().catch(showError);
  });
  $("#backup-list").addEventListener("change", (event) => {
    if (event.target.closest(".backup-check")) updateSelectedBackupButton();
  });

  $("#auth-backup-button").addEventListener("click", async ({currentTarget: button}) => {
    const key = $("#bot-profile").value;
    const status = $("#auth-backup-result");
    button.disabled = true;
    try {
      const result = await postJson("/api/auth-backup", { bot_profile_key: key });
      if ($("#bot-profile").value !== key) { toast(`Копия авторизации создана для профиля «${key}».`, "ok"); return; }
      renderMaintenanceResult("Резервная копия авторизации", result);
      if (status) {
        status.textContent = `${result.name || "резервная копия"} · ${formatBytes(result.size_bytes || 0)} · файлов: ${result.included_count || 0}`;
        flashChange(status);
      }
      toast(`Копия авторизации создана · ${formatBytes(result.size_bytes || 0)}`, "ok");
      if (result.path) await openAppPath({path: parentPath(result.path)});
      await loadSelectedBrowserProfile();
    } catch (error) {
      showError(error);
    } finally {
      if ($("#bot-profile").value === key) {
        button.disabled = !key;
        restoreServiceFocus(button, status);
      }
    }
  });

  $("#maintenance-button").addEventListener("click", async ({currentTarget: button}) => {
    const confirmed = await confirmBrowserAction({
      title: "Очистить кэш и старые копии?",
      message: `Профиль «${$("#bot-profile").value}». Будут удалены ненужные временные данные. Последние резервные копии сохранятся.`,
      confirmLabel: "Очистить",
    });
    if (!confirmed) return;
    return runButtonTask(button, async () => {
      const result = await postJson("/api/maintenance", {
        bot_profile_key: $("#bot-profile").value,
      });
      renderMaintenanceResult("Обслуживание", result);
      toast(`Обслуживание завершено · ${formatBytes(result.freed_bytes || 0)}`, "ok");
      await refresh();
    });
  });

  for (const action of ["open", "verify", "cancel"]) {
    const button = $(`#dedicated-login-${action}`);
    button.addEventListener("click", async () => {
      const profileKey = $("#bot-profile").value;
      if (!profileKey || state.loginInProgress || state.dedicatedLoginPending.has(profileKey)) return;
      const fields = {bot_profile_key: profileKey};
      if (action !== "open") {
        fields.revision = manualLoginRevision(profileKey);
        if (!fields.revision) return;
      }
      const status = $("#dedicated-login-result");
      status.classList.remove("error");
      let rejected = false;
      const progress = action === "open"
        ? "Открываем TikTok…"
        : action === "verify" ? "Проверяем вход…" : "Отменяем вход…";
      state.dedicatedLoginPending.set(profileKey, progress);
      updateBrowserLoginControls();
      delete status.dataset.needsRefresh;
      try {
        const {confirmed} = await postSetup(`/api/dedicated-login/${action}`, fields);
        if ($("#bot-profile").value !== profileKey) return;
        const refreshed = await syncSetup();
        if ($("#bot-profile").value !== profileKey) return;
        const verified = refreshed && action === "verify" &&
          state.diagnostics?.profile_login_confirmed?.[profileKey] === true;
        const result = !confirmed && !verified ? "Нет ответа. Проверьте состояние входа перед повтором."
          : action === "open" ? "Окно входа открыто."
          : action === "verify" ? "Вход в TikTok подтверждён." : "Вход отменён.";
        if (!refreshed) {
          ++state.browserRequest;
          renderBrowser({}, {error: true});
          const badge = $("#browser-auth-state");
          badge.textContent = confirmed && action === "verify" ? "Вход подтверждён" : "Нет свежих данных";
          badge.className = confirmed && action === "verify" ? "badge ok" : "badge warn";
          $("#browser-auth-note").textContent = "Обновите данные профиля перед следующим шагом.";
          setupNotice(status, result);
        } else {
          status.textContent = result;
        }
      } catch (error) {
        if ($("#bot-profile").value !== profileKey) return;
        rejected = true;
        status.textContent = error.message;
        state.dedicatedLoginPending.set(profileKey, status.textContent);
        // Попытка могла смениться или завершиться в другом окне.
        await loadSelectedBrowserProfile().catch(showError);
      } finally {
        state.dedicatedLoginPending.delete(profileKey);
        updateBrowserLoginControls();
        if (rejected && $("#bot-profile").value === profileKey && status.textContent) {
          status.classList.add("error");
          if (state.activeView === "browser" && document.activeElement === document.body) {
            const retry = button.disabled ? $("#dedicated-login-open") : button;
            if (button.disabled || !fields.revision || fields.revision === manualLoginRevision(profileKey)) {
              retry.focus({preventScroll: true});
            }
            status.scrollIntoView({block: "nearest"});
          }
        }
      }
    });
  }

  $("#session-import-button").addEventListener("click", async ({currentTarget: button}) => {
    const key = $("#bot-profile").value;
    const input = $("#session-request");
    const status = $("#session-import-result");
    if (!input.value.trim()) {
      status.textContent = "Сначала скопируйте запрос в Chrome по инструкции выше и вставьте его в поле.";
      input.focus();
      return;
    }
    button.disabled = true;
    delete status.dataset.needsRefresh;
    status.textContent = "Проверяем вход в отдельном профиле браузера… Дождитесь результата.";
    try {
      const body = JSON.stringify({ request_text: input.value, bot_profile_key: key });
      input.value = "";
      const result = await api("/api/import-chrome-request", { method: "POST", body });
      if ($("#bot-profile").value !== key) return;
      const outcome = `Вход подтверждён и сохранён в профиле «${result.bot_profile_key}».${result.backup ? " Предыдущая авторизация сохранена в резервной копии." : ""}`;
      status.textContent = outcome;
      if (!await syncSetup() && $("#bot-profile").value === key) setupNotice(status, outcome);
    } catch (error) {
      if ($("#bot-profile").value === key) status.textContent = error.message;
    } finally {
      if ($("#bot-profile").value === key) button.disabled = !key;
    }
  });

  $("#import-button").addEventListener("click", async ({currentTarget: button}) => {
    const confirmed = await confirmBrowserAction({
      title: "Импортировать данные из Chrome?",
      message: "Данные выбранного профиля Chrome будут скопированы в профиль приложения. Текущая авторизация может измениться.",
      confirmLabel: "Импортировать",
      danger: false,
    });
    if (!confirmed) return;
    return runButtonTask(button, async () => {
      const result = await postJson("/api/import-chrome", {
        chrome_profile_id: $("#chrome-profile").value,
        bot_profile_key: $("#bot-profile").value,
        copy_mode: $("#import-mode").value,
      });
      const cookies = result.cookies || {};
      const cookieText = cookies.copied ? ` · записей авторизации: ${cookies.kept}/${cookies.before}` : "";
      const modeText = result.copy_mode === "tiktok_session" ? "авторизация TikTok" : "полный профиль";
      const recoveryText = result.pre_import_auth_backup ? " · создана резервная копия" : "";
      const backoffText = result.auth_backoff_preserved ? " · пауза входа сохранена до подтверждения сессии" : "";
      toast(`Импортирована ${modeText} · ${formatBytes(result.size_bytes)}${cookieText}${recoveryText}${backoffText}`);
      await refresh();
    });
  });

  $("#compact-browser-button").addEventListener("click", async ({currentTarget: button}) => {
    const confirmed = await confirmBrowserAction({
      title: "Очистить кэш профиля?",
      message: "Временные файлы браузера будут удалены. Авторизация и рабочие cookies сохранятся.",
      confirmLabel: "Очистить",
    });
    if (!confirmed) return;
    return runButtonTask(button, async () => {
      const result = await postJson("/api/compact-browser", {
        bot_profile_key: $("#bot-profile").value,
        filter_cookies: true,
      });
      const cookies = (result.cookies || [])[0] || {};
      const cookieText = cookies.copied ? ` · cookies ${cookies.kept}/${cookies.before}` : "";
      toast(`Профиль очищен · освобождено ${formatBytes(result.freed_bytes)}${cookieText}`, "ok");
      await refresh();
    });
  });

  $("#prune-backups-button").addEventListener("click", async () => {
    try {
      if (!hasOldBackups(state.selectedBrowserProfile)) {
        toast("Старых копий нет");
        return;
      }
      const confirmed = await confirmBrowserAction({
        title: "Удалить старые резервные копии?",
        message: `Для профиля ${$("#bot-profile").value} останется последняя копия каждого вида.`,
        confirmLabel: "Удалить",
      });
      if (!confirmed) return;
      const result = await postJson("/api/prune-browser-backups", {
        bot_profile_key: $("#bot-profile").value,
        keep_latest: 1,
      });
      toast(`Старые копии удалены · ${result.removed_count} · освобождено ${formatBytes(result.freed_bytes)}`, "ok");
      await loadSelectedBrowserProfile();
    } catch (error) {
      showError(error);
    }
  });

  $("#restore-selected-backup-button").addEventListener("click", async () => {
    const key = $("#bot-profile").value;
    const items = selectedBackupItems();
    const item = items[0];
    if (state.restoreProfile || items.length !== 1 || item.kind !== "auth" || !item.valid) return;
    if (!await confirmBrowserAction({
      title: item.dataOnly ? "Восстановить данные?" : "Восстановить вход?",
      message: "Профиль «" + key + "». " + (item.dataOnly ? "В копии нет входа в TikTok. " : "") +
        "Сначала создадим копию текущего профиля. История отправок, серии и защита от повторов сохранятся." +
        "\n\nВыбранный файл — " + item.name,
      confirmLabel: "Восстановить",
      danger: false,
    })) return;
    const selected = selectedBackupItems();
    if (selected.length !== 1 || JSON.stringify(selected[0]) !== JSON.stringify(item)) {
      toast("Копия изменилась. Выберите её заново.");
      return;
    }
    state.restoreProfile = key;
    updateSelectedBackupButton();
    $("#prune-backups-button").disabled = true;
    const status = $("#auth-backup-result");
    status.textContent = "Проверяем копию и сохраняем текущие данные…";
    try {
      const result = await postJson("/api/restore-auth-backup", {
        bot_profile_key: key, name: item.name, revision: item.revision, include_global: false,
      });
      const outcome = result.browser_restored === false
        ? "В копии нет файлов браузера. Вход не изменён."
        : "Файлы браузера восстановлены. Проверьте вход в TikTok.";
      if ($("#bot-profile").value === key) {
        for (const checkbox of $$(".backup-check:checked")) checkbox.checked = false;
        status.textContent = outcome + (result.preserved_count ? " Текущие данные сохранены." : "");
        flashChange(status);
      }
      toast("Профиль «" + key + "». " + outcome);
      await loadSelectedBrowserProfile().catch(showError);
      await refresh().catch(showError);
    } catch (error) {
      if ($("#bot-profile").value === key) status.textContent = error.message;
      showError(error);
    } finally {
      state.restoreProfile = "";
      updateSelectedBackupButton();
      $("#prune-backups-button").disabled = !hasOldBackups(state.selectedBrowserProfile || {});
    }
  });

  $("#delete-selected-backups-button").addEventListener("click", async ({currentTarget: button}) => {
    const items = selectedBackupItems();
    if (!items.length) {
      toast("Выберите копию для удаления");
      return;
    }
    const confirmed = await confirmBrowserAction({
      title: "Удалить выбранные резервные копии?",
      message: `Профиль: ${$("#bot-profile").value}. Будет удалено копий: ${items.length}.`,
      confirmLabel: "Удалить",
    });
    if (!confirmed) return;
    button.disabled = true;
    try {
      const result = await postJson("/api/delete-backups", {
        bot_profile_key: $("#bot-profile").value,
        items,
      });
      toast(result.skipped_count ? "Часть копий изменилась или недоступна. Обновите список."
        : "Удалено " + result.removed_count + " · освобождено " + formatBytes(result.freed_bytes));
      await loadSelectedBrowserProfile();
    } catch (error) {
      showError(error);
      updateSelectedBackupButton();
    }
  });
}
