"use strict";

function splitMessageLines(raw) {
  // Match Python splitlines and ignore the optional UTF-8 byte order mark.
  const lines = String(raw || "").replace(/^\uFEFF+/, "").split(/\r\n|[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]/);
  if (lines.at(-1) === "") lines.pop();
  return lines;
}

function parseMessageLines(raw, {keepComments = false} = {}) {
  const lines = splitMessageLines(raw);
  const seen = new Set();
  const values = [];
  let blankLines = 0;
  let commentLines = 0;
  let duplicates = 0;
  for (const rawLine of lines) {
    const line = rawLine.trim();
    if (!line) blankLines++;
    else if (line.startsWith("#")) {
      commentLines++;
      if (keepComments) values.push(line);
    } else if (seen.has(line)) duplicates++;
    else {
      seen.add(line);
      values.push(line);
    }
  }
  return {values, rawLines: lines.length, duplicates, commentLines, blankLines};
}

function messageStatsFromText(raw) {
  // Match profile_settings.message_pool_stats, including Python len and round.
  const {values: unique, rawLines, duplicates, commentLines, blankLines} = parseMessageLines(raw);
  const lengths = unique.map((item) => Array.from(item).length);
  const average = lengths.length ? lengths.reduce((total, item) => total + item, 0) / lengths.length : 0;
  const rounded = Math.round(average);
  return {
    exists: true,
    count: unique.length,
    unique_count: unique.length,
    raw_lines: rawLines,
    usable_count: unique.length + duplicates,
    duplicates,
    duplicate_count: duplicates,
    blank_lines: blankLines,
    comment_lines: commentLines,
    max_length: lengths.reduce((max, value) => Math.max(max, value), 0),
    avg_length: rounded - average === 0.5 && rounded % 2 ? rounded - 1 : rounded,
    sample: unique.slice(0, 8),
  };
}

function renderMessagesStats(stats) {
  const available = Boolean(stats);
  stats ??= {};
  const duplicates = stats.duplicates ?? stats.duplicate_count ?? 0;
  const blank = stats.blank_lines ?? 0;
  const rows = [
    ["Уникальных", stats.unique_count ?? stats.count ?? 0],
    ["Всего строк", stats.raw_lines ?? 0],
    ["Повторы", duplicates, duplicates > 0],
    ["Пустые строки", blank, blank > 0],
    ["Комментарии", stats.comment_lines ?? 0],
    ["Средняя длина", (stats.avg_length ?? 0) + " симв."],
  ];
  const statsBox = $("#message-stats");
  if (statsBox) {
    updateMarkup(statsBox, rows.map(([label, value, removable]) => (
      `<div class="stat-card${removable ? " removable" : ""}"><div class="stat-value">${available ? escapeHtml(value) : "—"}</div><div class="stat-label">${escapeHtml(label)}</div></div>`
    )).join(""));
  }

  const sampleBox = $("#message-sample");
  if (!sampleBox) return;
  const sample = Array.isArray(stats.sample) ? stats.sample : [];
  const total = stats.unique_count ?? stats.count;
  setPlainText("#message-sample-count", sample.length && sample.length < total ? sample.length + " из " + total : "");
  // Keep the existing bubbles in place when only one line changes.
  const rowsToShow = sample.length ? sample : [
    available ? "Здесь появятся первые сообщения из набора." : "Нет данных для предпросмотра.",
  ];
  const rowClass = sample.length ? "list-item" : "hint";
  const bubbles = sampleBox.children;
  if (bubbles[0]?.className !== rowClass) sampleBox.replaceChildren();
  while (bubbles.length > rowsToShow.length) sampleBox.lastElementChild.remove();
  rowsToShow.forEach((value, index) => {
    const bubble = bubbles[index] || sampleBox.appendChild(document.createElement("div"));
    if (bubble.className !== rowClass) bubble.className = rowClass;
    if (bubble.textContent !== value) bubble.textContent = value;
  });
}

function renderMessageProfiles(profiles, names) {
  const messages = $("#message-scope");
  messages.replaceChildren(new Option("Общий набор сообщений", ""),
    ...profileOptions(profiles, names));
  if (state.messageScope && !profiles.some(p => p.key === state.messageScope)) {
    const removed = new Option("Профиль больше недоступен", state.messageScope);
    removed.disabled = true;
    messages.add(removed);
    detachMessageProfile();
  }
  messages.value = state.messageScope;
  messages.title = messages.selectedOptions[0]?.text || "";
}

async function selectMessageScope(scope) {
  const selector = $("#message-scope");
  if (selector.disabled) {
    toast("Дождитесь сохранения текста.");
    return false;
  }
  const available = () => Array.from(selector.options).some(option => option.value === scope && !option.disabled);
  if (!available()) {
    toast("Профиль недоступен. Обновите список профилей.");
    return false;
  }
  if (scope !== state.messageScope) {
    if (state.messageDirty) {
      const accepted = await confirmAction({title: "Текст не сохранён", message: "Перейти к другому профилю и убрать несохранённые изменения?", confirmLabel: "Перейти"});
      if (!accepted || !available()) {
        selector.value = state.messageScope;
        if (accepted) toast("Профиль больше недоступен. Черновик оставлен в редакторе.");
        return false;
      }
    }
    state.messageScope = scope;
    state.messageLoaded = false;
    state.messageDirty = false;
    state.messageRevision = null;
  }
  selector.value = scope;
  selector.title = selector.selectedOptions[0]?.text || "";
  renderMessageNextStep();
  return true;
}

function renderMessageNextStep(busy = $("#message-scope").disabled, diag = state.diagnostics, dryRun = diag?.state?.dry_run) {
  const panel = $("#message-next");
  panel.hidden = !state.messageScope || !state.messageLoaded || state.messageDirty ||
    Boolean(state.messageUnconfirmed) || !$("#message-queue-note").hidden || busy;
  if (panel.hidden) return;
  const profile = diag?.profiles?.items?.find(item => item.key === state.messageScope);
  const reason = !profile ? "Выберите доступный профиль."
    : profile.enabled === false ? "Профиль отключён. Включите его в разделе «Профили и очередь»."
    : profile.duplicate_targets ? "Удалите повторяющихся адресатов в профиле."
    : !(profile.target_count ?? profile.targets?.length) ? "Сначала добавьте адресата на главной."
    : !state.messageHasText ? "Добавьте хотя бы одно сообщение и сохраните изменения."
    : "";
  const offer = !reason && dryRun === false && !state.modeChange && diag?.profile_login_confirmed?.[state.messageScope] &&
    !diag.state?.paused && !diag.state?.stop_requested && !diag.worker_queue?.error;
  $("#message-to-check").hidden = !offer;
  setPlainText("#message-next-hint", reason || (offer
    ? "Проверка без отправки действует для всех профилей. Запуск — отдельно на главной."
    : dryRun ? "Включена проверка без отправки. Запустите её на главной, когда будете готовы."
    : "Перед запуском проверьте режим отправки."));
  setPlainText("#message-to-home", !reason && dryRun ? "К проверке на главной →" : "На главную →");
}

function clearMessageComparison() {
  state.messageUnconfirmed = null;
  state.messageComparison = null;
  setPlainText("#message-editor-label", "Текст сообщений");
  $("#message-comparison").hidden = true;
  $("#message-stored").value = "";
  $("#message-compare").hidden = true;
}

function setMessageControls(busy) {
  renderMessageNextStep(busy);
  $("#message-scope").disabled = busy;
  for (const id of ["editor", "save", "normalize", "backup", "use-shared"]) {
    $("#message-" + id).disabled = busy || !state.messageLoaded;
  }
  // Keep a detached draft selectable for copying, never for saving to a different profile.
  const editor = $("#message-editor");
  const detached = state.messageDirty && !state.messageLoaded;
  setPlainText("#message-stats-title", state.messageDirty && !detached ? "Состав черновика" : "Состав набора");
  $("#message-editor-state").dataset.state = busy ? "busy" : !state.messageLoaded ? "unavailable"
    : state.messageDirty || state.messageUnconfirmed ? "draft" : "ready";
  editor.readOnly = state.updateEditingLocked || detached;
  if (detached && !busy) editor.disabled = false;
  const comparing = Boolean(state.messageComparison || state.messageUnconfirmed);
  $("#message-save").disabled = busy || comparing || !state.messageLoaded || !state.messageDirty;
  $("#message-use-shared").disabled = busy || comparing || !state.messageLoaded;
  for (const id of ["compare", "load-stored", "keep-draft"]) $("#message-" + id).disabled = busy;
}

function detachMessageProfile() {
  $("#message-queue-note").hidden = true;
  clearMessageComparison();
  ++state.messageRequest;
  state.loadingMessageScope = null;
  state.messageLoaded = false;
  state.messageRevision = null;
  state.messageOriginal = "";
  if (!state.messageDirty) $("#message-editor").value = "";
  $("#message-editor-state").textContent = state.messageDirty
    ? "Профиль недоступен. Скопируйте черновик перед выбором другого профиля."
    : "Профиль недоступен. Выберите другой профиль или общий набор.";
  $("#message-source-hint").textContent = "";
  $("#message-source-type").hidden = true;
  $("#message-use-shared").hidden = true;
  renderMessagesStats();
  setMessageControls($("#message-scope").disabled);
}

function fetchMessageSnapshot(scope) {
  return api(scope ? `/api/profile-messages?profile_key=${encodeURIComponent(scope)}` : "/api/message-pool");
}

async function loadMessages({force = false} = {}) {
  const scope = state.messageScope;
  if (state.messageDirty || $("#message-scope").disabled) return;
  if (!force && (state.messageLoaded || state.loadingMessageScope === scope)) return;
  if ($("#message-scope").selectedOptions[0]?.disabled) return;
  state.messageLoaded = false;
  $("#message-queue-note").hidden = true;
  state.loadingMessageScope = scope;
  const request = ++state.messageRequest;
  clearMessageComparison();
  setMessageControls(false);
  $("#message-editor").value = "";
  const status = $("#message-editor-state");
  status.dataset.state = "loading";
  status.textContent = "Загрузка…";
  $("#message-source-hint").textContent = "";
  $("#message-source-type").hidden = true;
  $("#message-use-shared").hidden = true;
  $("#message-backup").hidden = Boolean(scope);
  renderMessagesStats();
  try {
    const data = await fetchMessageSnapshot(scope);
    if (request !== state.messageRequest || scope !== state.messageScope) return;
    displayMessages(data);
    setMessageControls(false);
  } catch (error) {
    if (request !== state.messageRequest || scope !== state.messageScope) return;
    status.dataset.state = "unavailable";
    status.textContent = "Не удалось загрузить текст. Нажмите «Обновить».";
    throw error;
  } finally {
    if (request === state.messageRequest) state.loadingMessageScope = null;
  }
}

function isMessageSnapshot(data, scope) {
  return typeof data?.text === "string" && typeof data.revision === "string" && data.revision.length > 0 &&
    (data.profile_key || "") === scope && (!scope || ["shared", "personal"].includes(data.source));
}

function displayMessages(data, {keepDraft = false} = {}) {
  const scope = state.messageScope;
  if (!isMessageSnapshot(data, scope)) {
    throw new Error("Не удалось подтвердить набор сообщений. Обновите список профилей.");
  }
  clearMessageComparison();
  // Don't replace a retained draft: the textarea owns its selection, scroll and undo stack.
  state.messageOriginal = data.text.replace(/\r\n?/g, "\n");
  if (!keepDraft) $("#message-editor").value = state.messageOriginal;
  const sourceBadge = $("#message-source-type");
  sourceBadge.hidden = !scope;
  sourceBadge.textContent = data.source === "personal" ? "Личный" : "Общий";
  $("#message-use-shared").hidden = !scope || data.source !== "personal";
  state.messageLoaded = true;
  state.messageDirty = false;
  state.messageRevision = data.revision;
  const stats = data.stats?.count != null ? data.stats : messageStatsFromText(data.text);
  state.messageHasText = stats.count > 0;
  if (!keepDraft) {
    // Keep the editor height stable while typing, even when the preview grows.
    $("#message-editor").classList.toggle("short-pool", !scope && (stats.raw_lines ?? stats.count) < 8);
    renderMessagesStats(stats);
  }
  $("#message-source-hint").textContent = scope
    ? (data.source === "personal" ? "Изменения затронут только этот профиль."
       : "При сохранении у профиля появится личный набор.")
    : "Для всех профилей без личного набора.";
  $("#message-editor-state").textContent = "Загружено";
}

function returnFromMessages(key, focusMode) {
  if (!key || key !== state.messageScope || !state.messageLoaded || state.messageDirty ||
      state.activeView !== "messages" || $("#message-next").hidden) return false;
  if (!state.diagnostics?.profiles?.items?.some(item => item.key === key)) {
    toast("Профиль недоступен. Обновите список профилей.");
    return;
  }
  state.launchProfileKey = key;
  clearHomeProfile();
  renderProfileSelectors(state.diagnostics);
  activateView("overview");
  if (focusMode) {
    const mode = $("#home-mode").closest("button");
    mode.focus({preventScroll: true});
    mode.scrollIntoView({block: "nearest"});
  }
  return true;
}

function bindMessageEditor() {
  const editor = $("#message-editor");

  $("#message-to-home").addEventListener("click", () => {
    returnFromMessages(state.messageScope, !state.diagnostics?.state?.dry_run);
  });

  $("#message-scope").addEventListener("change", async () => {
    if (await selectMessageScope($("#message-scope").value)) {
      await loadMessages().catch(showError);
    }
  });
  $("#message-use-shared").addEventListener("click", () => refreshEditor(restoreSharedMessages));

  $("#message-open-queue").addEventListener("click", () => openHomeDestination("queue", state.messageScope));

  function waitingInEditor() {
    // A fast local reply can precede Chromium blurring the disabled control.
    return state.activeView === "messages" &&
      (document.activeElement === document.body || document.activeElement.matches("#view-messages :disabled"));
  }

  function showMessageResult(message, result) {
    const note = $("#message-queue-note");
    note.hidden = !result?.queue_update_failed;
    if (!note.hidden) setPlainText("#message-queue-note span", "Текст сохранён. Не удалось обновить очередь.");
    const status = $("#message-editor-state");
    status.textContent = note.hidden ? profileEditNotice(message, result) : message;
    if (!waitingInEditor()) return;
    if (!note.hidden) note.scrollIntoView({block: "nearest"});
    else if (result?.cancelled_jobs) status.scrollIntoView({block: "nearest"});
  }

  async function postMessageEdit(fields) {
    const scope = state.messageScope;
    const path = scope ? "/api/profile-messages" : "/api/message-pool";
    let data;
    try {
      data = await postJson(path, {profile_key: scope, revision: state.messageRevision, ...fields});
    } catch (error) {
      // Only a readable error response confirms the server rejected the write.
      if (error.status) throw error;
      return null;
    }
    if (!scope) return data?.revision && !data.profile_key ? data : null;
    if (!isMessageSnapshot(data, scope)) return null;
    if (fields.use_shared) return data.source === "shared" ? data : null;
    const expected = parseMessageLines(fields.text).values.join("\n");
    return data.source === "personal" && data.text === expected ? data : null;
  }

  async function restoreSharedMessages() {
    const scope = state.messageScope;
    if (!scope || $("#message-use-shared").disabled) return;
    const request = ++state.messageRequest;
    const current = () => request === state.messageRequest && scope === state.messageScope;
    const status = $("#message-editor-state");
    const previous = status.textContent;
    setMessageControls(true);
    status.textContent = "Проверяем общий набор…";
    try {
      const pool = await api("/api/message-pool");
      if (!current()) return;
      if (!waitingInEditor()) {
        status.textContent = previous;
        return;
      }
      if (!pool.revision || typeof pool.text !== "string") throw new Error("Не удалось проверить общий набор.");
      const count = messageStatsFromText(pool.text).count;
      if (!count) {
        status.textContent = "В общем наборе нет сообщений. Личный текст останется в профиле.";
        if (waitingInEditor()) status.scrollIntoView({block: "nearest"});
        return;
      }
      const warning = state.messageDirty ? "Личный набор и черновик будут удалены." : "Личный набор будет удалён.";
      const message = `Профиль «${scope}». Сообщений в общем наборе: ${count}. ${warning} Если профиль ждёт запуска, его заявка будет отменена.`;
      const accepted = await confirmAction({title: "Вернуть общий набор?", message, confirmLabel: "Вернуть общий набор"});
      if (!current()) return;
      if (!accepted) {
        status.textContent = previous;
        return;
      }
      const data = await postMessageEdit({shared_revision: pool.revision, use_shared: true});
      if (!current()) return;
      if (!data) {
        state.messageUnconfirmed = {shared: true, text: editor.value};
        setMessageControls(false);
        await compareMessageDraft();
        return;
      }
      displayMessages(data);
      showMessageResult("Профиль использует общий набор", data);
      refresh().catch(showError);
    } catch (error) {
      if (current()) {
        status.textContent = error.message;
        if (waitingInEditor()) status.scrollIntoView({block: "nearest"});
      }
    } finally {
      setMessageControls(false);
    }
  }

  function updateMessageDraft() {
    // After a lost reply even an undo to the original text may be a new edit.
    state.messageDirty = Boolean(state.messageComparison || state.messageUnconfirmed) || editor.value !== state.messageOriginal;
    if (!$("#message-queue-note").hidden) {
      setPlainText("#message-queue-note span", state.messageDirty
        ? "При предыдущем сохранении не удалось обновить очередь." : "Текст сохранён. Не удалось обновить очередь.");
    }
    setMessageControls($("#message-scope").disabled);
    if (!state.messageDirty && !state.messageUnconfirmed) $("#message-compare").hidden = true;
    setPlainText("#message-editor-state", state.messageUnconfirmed ? "Сверьте текст перед повторным сохранением."
      : state.messageComparison ? "Сравните два варианта"
      : state.messageDirty ? "Черновик не сохранён" : "Без изменений");
    renderMessagesStats(messageStatsFromText(editor.value));
  }
  editor.addEventListener("input", updateMessageDraft);

  function showMessageCheck(reason) {
    const compare = $("#message-compare");
    $("#message-editor-state").textContent = reason;
    compare.hidden = false;
    if (waitingInEditor()) compare.closest(".editor-heading").scrollIntoView({block: "nearest"});
  }

  async function compareMessageDraft() {
    if (!state.messageLoaded || (!state.messageDirty && !state.messageUnconfirmed) || $("#message-scope").disabled) return;
    const scope = state.messageScope;
    const request = ++state.messageRequest;
    const status = $("#message-editor-state");
    setMessageControls(true);
    status.textContent = "Проверяем сохранённый текст…";
    try {
      const data = await fetchMessageSnapshot(scope);
      if (request !== state.messageRequest || scope !== state.messageScope) return;
      if (!isMessageSnapshot(data, scope)) {
        throw new Error("Не удалось подтвердить набор сообщений. Обновите список профилей.");
      }
      const pending = state.messageUnconfirmed;
      clearMessageComparison();
      const stored = data.text.replace(/\r\n/g, "\n");
      const expected = scope || !editor.value || editor.value.endsWith("\n") ? editor.value : editor.value + "\n";
      const sameDraft = pending && pending.text === editor.value;
      if (sameDraft && pending.shared && scope && data.source === "shared") {
        displayMessages(data);
        status.textContent = "Профиль использует общий набор.";
      } else if (sameDraft && !pending.shared && scope && data.source === "personal"
          && stored === parseMessageLines(editor.value).values.join("\n")) {
        displayMessages(data);
        status.textContent = "Текст уже сохранён";
      } else if (!pending?.shared && (!scope || data.source === "personal") &&
                 (stored === expected || stored === editor.value)) {
        // The previous save may have succeeded even if its response was lost.
        displayMessages({...data, text: editor.value});
        status.textContent = "Текст уже сохранён";
      } else if (data.revision === state.messageRevision) {
        state.messageDirty = editor.value !== state.messageOriginal;
        status.textContent = pending?.shared ? "Переход не подтверждён. Профиль использует личный набор."
          : state.messageDirty ? "Черновик можно сохранить. Других изменений нет." : "Без изменений";
      } else {
        state.messageDirty = true;
        state.messageComparison = data;
        $("#message-stored").value = stored;
        $("#message-editor-label").textContent = "Ваш черновик";
        $("#message-stored-label").textContent = !scope || data.source === "shared"
          ? "Сохранённый общий набор" : "Сохранённый личный набор";
        $("#message-comparison").hidden = false;
        status.textContent = "Сравните два варианта";
      }
    } catch (error) {
      if (request !== state.messageRequest) return;
      showMessageCheck(`Не удалось сверить. Черновик остался в редакторе. ${error.message}`);
    } finally {
      setMessageControls(false);
    }
  }

  $("#message-compare").addEventListener("click", () => refreshEditor(compareMessageDraft));
  $("#message-keep-draft").addEventListener("click", () => {
    const data = state.messageComparison;
    if (!data) return;
    displayMessages(data, {keepDraft: true});
    updateMessageDraft();
    if (state.messageDirty) {
      $("#message-editor-state").textContent = "Черновик оставлен. Нажмите «Сохранить», чтобы заменить текст.";
    }
    editor.focus();
  });
  $("#message-load-stored").addEventListener("click", async () => {
    const data = state.messageComparison;
    if (!data || !await confirmAction({title: "Загрузить сохранённое?",
      message: "Черновик в редакторе будет заменён показанным текстом.", confirmLabel: "Загрузить"})) return;
    if (data !== state.messageComparison) return;
    displayMessages(data);
    setMessageControls(false);
    editor.focus();
  });

  $("#message-save").addEventListener("click", () => refreshEditor(saveMessages));
  async function saveMessages() {
    const request = state.messageRequest;
    setMessageControls(true);
    try {
      const result = await postMessageEdit({text: editor.value, backup: true, normalize: false});
      if (request !== state.messageRequest) return;
      if (!result) {
        state.messageUnconfirmed = {shared: false, text: editor.value};
        throw new Error("Не удалось подтвердить сохранение. Сверьте сообщения.");
      }
      if (state.messageScope) displayMessages(result);
      else {
        state.messageRevision = result.revision;
        state.messageOriginal = editor.value;
        state.messageDirty = false;
        renderMessagesStats(result?.count != null ? result : messageStatsFromText(editor.value));
      }
      clearMessageComparison();
      showMessageResult("Сохранено", result);
      if (!result.queue_update_failed && !result.cancelled_jobs) toast("Сообщения сохранены", "ok");
      refresh().catch(showError);
    } catch (error) {
      if (request !== state.messageRequest) return;
      showMessageCheck(state.messageUnconfirmed
        ? "Сохранение не подтверждено. Сверьте текст перед повтором."
        : `Есть несохранённые изменения. ${error.message}`);
    } finally {
      setMessageControls(false);
    }
  }

  $("#message-normalize").addEventListener("click", () => {
    const {values, duplicates, blankLines} = parseMessageLines(editor.value, {keepComments: true});
    const normalized = values.join("\n");
    if (normalized === editor.value) return toast("Повторов и пустых строк нет.");
    editor.value = normalized;
    updateMessageDraft();
    if (duplicates + blankLines && state.messageDirty && !state.messageComparison && !state.messageUnconfirmed) {
      $("#message-editor-state").textContent = `Убрано ${duplicates + blankLines} стр. · Не сохранено`;
    }
  });

  $("#message-backup").addEventListener("click", () => refreshEditor(backupMessages));
  async function backupMessages() {
    setMessageControls(true);
    try {
      await postJson("/api/message-pool/backup", { text: editor.value });
      toast("Копия списка сообщений создана", "ok");
    } catch (error) {
      showError(error);
    } finally {
      setMessageControls(false);
    }
  }

  return () => refreshEditor(state.messageDirty || state.messageUnconfirmed
    ? compareMessageDraft : () => loadMessages({force: true}));
}
