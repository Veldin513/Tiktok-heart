"use strict";

const {bindAppChecks, refreshAppChecks, renderAppChecks, renderDiagnosticProfiles} = (() => {
  const historyPageSize = 5;
  let checkRequest = 0;
  let historyRequest = 0;
  let reports = [];
  let historyError = "";
  let historyLoading = false;
  let historyLimit = historyPageSize;

  function checkGroup(item) {
    if (item.blocking) return "blocked";
    if (item.status === "unknown") return "unknown";
    if (item.status === "warning" || item.status === "error") return "attention";
    if (item.key === "delivery" && item.outcome) return "attempt";
    return "normal";
  }

  function renderDiagnosticRows(checks, historical) {
    const actions = {browser: "К настройкам входа", profiles: "Открыть профиль", messages: "Настроить текст",
      services: "Открыть управление", logs: "Открыть журнал", overview: "На главную", mode: "Показать режим"};
    const titles = {blocked: "Мешает отправке", unknown: "Не удалось проверить", attention: "Требует внимания",
      attempt: "Последняя попытка", normal: "Состояние компонентов"};
    const rows = Object.entries(titles).map(([group, title]) => {
      const items = checks.filter(item => checkGroup(item) === group);
      if (!items.length) return "";
      const list = items.map(item => {
        const tone = group === "blocked" ? "bad" : group === "unknown" ? "warn" : badgeKind(item.status);
        let action = Object.hasOwn(actions, item.action) ? actions[item.action] : "";
        if (item.key === "runtime") action = "Показать зависимости";
        if (item.key === "telegram") action = "К настройкам Telegram";
        if (item.key === "schedule") action = "К расписанию";
        if (["queue", "controls"].includes(item.key) && item.action === "profiles") action = "К очереди";
        if (["timing", "recipients"].includes(item.key)) action = "К адресатам";
        const canOpen = !historical && action && (group !== "normal" || item.action === "logs");
        const details = [
          item.details,
          item.verified_at && "Проверка входа · " + formatDate(item.verified_at),
          item.attempt_at && "Последняя попытка · " + formatDate(item.attempt_at),
        ].filter(Boolean).join(" ");
        const summary = `<span class="diagnostic-name">${escapeHtml(item.title || "Результат проверки")}</span>
          <span class="diagnostic-state ${tone}">${escapeHtml(item.state || (item.status === "ok" ? "Готово" : "Нужна проверка"))}</span>`;
        const link = canOpen ? `<button class="home-link" data-check-action="${escapeHtml(item.action)}"
          data-check-source="${item.source === "log" ? "log" : "worker_stdout"}">${escapeHtml(action)}</button>` : "";
        if (group === "attempt") {
          const outcomeTone = {accepted: "ok", rejected: "bad", failed: "bad", unknown: "warn", partial: "warn"};
          const color = Object.hasOwn(outcomeTone, item.outcome) ? outcomeTone[item.outcome] : "";
          const when = item.attempt_at ? formatDate(item.attempt_at) : "";
          return `<article class="diagnostic-item diagnostic-attempt" data-check-key="delivery">
            <div><strong class="diagnostic-state ${color}">${escapeHtml(item.state)}</strong>
              <span class="hint">${escapeHtml(when)}</span></div>
            <p class="hint">${escapeHtml(item.details)}</p>
            <p class="hint">${escapeHtml(item.notification)}</p>${link}</article>`;
        }
        const body = `<p class="hint">${escapeHtml(details)}</p>${link}`;
        return group === "normal"
          ? `<details class="diagnostic-item" data-check-key="${escapeHtml(item.key)}"><summary>${summary}</summary>${body}</details>`
          : `<article class="diagnostic-item" data-check-key="${escapeHtml(item.key)}"><div>${summary}</div>${body}</article>`;
      }).join("");
      const count = group === "attempt" ? "" : `<span>${items.length}</span>`;
      return `<section class="panel diagnostic-group" data-check-group="${group}"><h2>${title}${count}</h2>${list}</section>`;
    });
    $("#diagnostic-results").innerHTML = rows.join("") || '<p class="hint">Нет результатов проверки.</p>';
  }

  function renderDiagnosticProfiles(profiles, key) {
    const selector = $("#diagnostic-profile");
    const options = profileOptions(profiles);
    const found = options.some(option => option.value === key);
    if (!found) {
      const missing = new Option(options.length ? "Выберите доступный профиль" : "Нет профилей", "");
      missing.disabled = true;
      options.unshift(missing);
    }
    selector.replaceChildren(...options);
    selector.value = found ? key : "";
  }

  function renderAppChecks(report, historical = false) {
    state.diagnosticReport = report;
    if (!historical) {
      state.diagnosticProfileKey = report.profile_key || null;
      renderDiagnosticProfiles(report.profiles || [], report.profile_key);
    }
    $("#diagnostic-current").hidden = !historical;
    $("#diagnostic-current").textContent = "Вернуться к текущей проверке";
    $(".diagnostic-toolbar").dataset.kind = historical ? "history" : report.status || "info";
    $("#diagnostic-summary").textContent = (historical ? "Сохранённая проверка. " : "") +
      (report.summary || "Краткий результат недоступен");
    $("#diagnostic-meta").textContent = [
      report.profile_label || report.profile_key || "Профиль не выбран",
      report.checked_at && formatDate(report.checked_at),
      Number.isFinite(report.duration_ms) && report.duration_ms + " мс",
      historical ? "Данные на момент проверки" : report.kind === "preview" ? "Предпросмотр без сохранения" : "",
      report.log_saved === false && "Журнал не удалось сохранить. Скопируйте отчёт.",
    ].filter(Boolean).join(" · ");
    const checks = report.checks || [];
    const pause = checks.find(item => item.key === "timing" && item.reason === "cooldown" &&
      item.status === "info" && !item.blocking);
    const timing = $("#diagnostic-timing");
    timing.hidden = !pause;
    const until = pause?.next_send_at ? formatDate(pause.next_send_at) : pause?.next_send_at_text;
    timing.textContent = pause ? "Пауза между отправками" + (until ? " до " + until : "") : "";
    renderDiagnosticRows(checks.filter(item => item !== pause), historical);
    const probe = report.self_test;
    const result = $("#diagnostic-test-result");
    const details = probe?.details && !report.summary?.includes(probe.details) ? probe.details : "";
    result.textContent = probe ? [probe.ok && "Самотест пройден.", details,
      "TikTok и отправка не запускались."].filter(Boolean).join(" ") : "";
    if (probe && !probe.ok) {
      const failures = (probe.checks || []).filter(c => c.essential && (c.blocking || c.status === "unknown"));
      if (failures.length) result.textContent += " " + failures.map(c => c.title + " — " + c.state).join(". ");
    }
    $("#diagnostic-copy").disabled = false;
    renderCheckHistory();
  }

  function setCheckControlsDisabled(disabled) {
    for (const id of ["diagnostic-run", "diagnostic-self-test", "diagnostic-profile"]) {
      $("#" + id).disabled = disabled;
    }
  }

  function refreshAppChecks(contextProfile) {
    if (!state.diagnosticBusy && contextProfile) state.diagnosticProfileKey = contextProfile;
    loadAppChecks().catch(error => toast(error.message));
    loadCheckHistory();
  }

  async function loadAppChecks(mode = "preview") {
    if (state.diagnosticBusy) return;
    const run = mode !== "preview";
    const origin = document.activeElement;
    const startScroll = window.scrollY;
    const followResult = origin.matches("#diagnostic-run, #diagnostic-self-test, #diagnostic-current");
    const summary = $("#diagnostic-summary");
    const request = ++checkRequest;
    const key = state.diagnosticProfileKey || state.launchProfileKey || "";
    state.diagnosticProfileKey = key || null;
    // An archive can be opened before the preview returns and cancels that response.
    // Keep the live selector in sync before displaying the new profile's history.
    if ($("#diagnostic-profile").value !== key) {
      renderDiagnosticProfiles(state.diagnostics?.profiles?.items || [], key);
    }
    if (run) state.diagnosticBusy = true;
    state.diagnosticReport = null;
    historyLimit = historyPageSize;
    $("#diagnostic-current").hidden = true;
    $(".diagnostic-toolbar").dataset.kind = "loading";
    renderCheckHistory();
    $("#diagnostic-results").replaceChildren();
    $("#diagnostic-meta").textContent = "";
    $("#diagnostic-timing").hidden = true;
    $("#diagnostic-timing").textContent = "";
    $("#diagnostic-test-result").textContent = "";
    $("#diagnostic-copy").disabled = true;
    setCheckControlsDisabled(run);
    summary.textContent = mode === "self-test" ? "Выполняется самотест запуска. Подождите…" : "Проверяем приложение…";
    if (followResult) {
      // The initiating button is disabled or hidden while the request runs.
      summary.tabIndex = -1;
      summary.focus({preventScroll: true});
      summary.scrollIntoView({block: "nearest"});
    }
    try {
      const report = run
        ? await postJson(`/api/checks/${mode}`, {profile_key: key}, {timeoutMs: 110000})
        : await api(`/api/checks?profile_key=${encodeURIComponent(key)}`);
      if (request !== checkRequest) return;
      renderAppChecks(report);
      if (run) loadCheckHistory();
    } catch (error) {
      if (request === checkRequest) {
        $(".diagnostic-toolbar").dataset.kind = "warning";
        summary.textContent = `Проверку не удалось завершить: ${error.message}`;
        $("#diagnostic-meta").textContent = run
          ? "Обновите данные перед новой проверкой. Предпросмотр не запускает самотест." : "";
        $("#diagnostic-current").textContent = run ? "Открыть предпросмотр" : "Повторить просмотр";
        $("#diagnostic-current").hidden = false;
      }
    } finally {
      if (run) state.diagnosticBusy = false;
      if (request === checkRequest) {
        setCheckControlsDisabled(false);
        renderCheckHistory();
        const retry = $("#diagnostic-current");
        const reading = document.activeElement === summary;
        const previewFailed = !retry.hidden && document.activeElement === origin && window.scrollY === startScroll &&
          origin.matches('[data-view="diagnostics"], #view-diagnostics');
        if (state.activeView === "diagnostics" && (reading || previewFailed)) {
          if (reading && !retry.hidden) retry.focus({preventScroll: true});
          $(".diagnostic-outcome").scrollIntoView({block: "nearest"});
        }
      }
    }
  }

  async function loadCheckHistory() {
    const request = ++historyRequest;
    historyLoading = true;
    renderCheckHistory();
    try {
      const history = await api('/api/checks/history');
      if (request !== historyRequest) return;
      reports = history;
      historyError = "";
    } catch {
      if (request !== historyRequest) return;
      reports = [];
      historyError = "Не удалось прочитать историю проверок.";
    }
    historyLoading = false;
    renderCheckHistory();
  }

  function comparisonChecks(report) {
    const checks = new Map();
    for (const item of report.checks || []) {
      if (item.key && ["ok", "info", "warning", "error", "unknown"].includes(item.status)) {
        checks.set(item.key, item);
      }
    }
    if (typeof report.self_test?.ok === "boolean") {
      checks.set("self_test", {title: "Самотест запуска", status: report.self_test.ok ? "ok" : "error",
        state: report.self_test.ok ? "Пройден" : "Не пройден"});
    }
    return checks;
  }

  function renderCheckComparison(current, items) {
    const box = $("#diagnostic-comparison");
    box.replaceChildren();
    box.hidden = true;
    if (!current?.profile_key || historyLoading || historyError || !Number.isFinite(current.checked_at)) return;
    const previous = items.map(item => item.report).filter(report =>
      report.profile_key === current.profile_key && (!current.report_id || report.report_id !== current.report_id) &&
      Number.isFinite(report.checked_at) && report.checked_at > 0 && report.checked_at < current.checked_at
    ).sort((a, b) => b.checked_at - a.checked_at)[0];
    box.hidden = false;
    if (!previous) {
      box.textContent = current.kind === "preview" && !items.length
        ? "Нажмите «Проверить приложение», чтобы сохранить результат для сравнения."
        : "Для сравнения нет более ранней проверки этого профиля.";
      return;
    }
    const before = comparisonChecks(previous);
    const after = comparisonChecks(current);
    const issue = check => ["blocked", "attention"].includes(checkGroup(check));
    const status = {ok: "Готово", info: "Сведения", warning: "Замечание", error: "Ошибка", unknown: "Не проверено"};
    const changes = [];
    let compared = 0;
    for (const [key, item] of after) {
      const old = before.get(key);
      if (!old) continue;
      compared++;
      if (old.status === item.status && !!old.blocking === !!item.blocking && old.state === item.state) continue;
      const resolved = issue(old) && !item.blocking && item.status === "ok";
      const label = resolved ? "Устранено" : !issue(old) && issue(item) ? "Обнаружено" : "Изменилось";
      const description = check => {
        if (old.state !== item.state && check.state) return check.state;
        return check.blocking ? "Мешает отправке" : status[check.status];
      };
      const title = item.title || old.title || "Результат проверки";
      const jump = $("#diagnostic-current").hidden && key !== "self_test" && (issue(item) || item.status === "unknown")
        ? `<button class="home-link" data-check-help="${escapeHtml(key)}" aria-label="Что делать · ${escapeHtml(title)}">Что делать</button>` : "";
      changes.push(`<li><strong class="diagnostic-state ${resolved ? "ok" : issue(item) ? "warn" : ""}">${label}</strong>
        <span>${escapeHtml(title)} · ${escapeHtml(description(old))} → ${escapeHtml(description(item))}</span>${jump}</li>`);
    }
    const when = formatDate(previous.checked_at);
    const partial = compared < before.size || compared < after.size;
    if (!changes.length) {
      box.textContent = !compared ? "Нет общих пунктов с проверкой от " + when + "."
        : (partial ? "Общие пункты без изменений с " : "Без изменений с ") + when;
      return;
    }
    box.innerHTML = `<details><summary>Изменения с ${escapeHtml(when)} · ${changes.length}</summary>
      <ul>${changes.join("")}</ul>${partial ? "Сравнены только общие пункты." : ""}</details>`;
  }

  function renderCheckHistory() {
    const key = state.diagnosticProfileKey || state.launchProfileKey;
    const items = reports.map((report, index) => ({report, index})).filter(item => item.report.profile_key === key);
    renderCheckComparison(state.diagnosticReport, items);
    $("#diagnostic-more").hidden = historyLoading || items.length <= historyLimit;
    const retry = $("#diagnostic-retry-history");
    const focusResult = document.activeElement === retry && !historyError;
    retry.hidden = !historyError;
    retry.setAttribute("aria-disabled", String(historyLoading));
    const list = $("#diagnostic-history");
    if (historyLoading) {
      list.textContent = "Загружаем историю…";
      return;
    }
    list.innerHTML = items.slice(0, historyLimit).map(({report, index}) => `
      <button class="history-entry" data-check-history="${index}"
        ${!$("#diagnostic-current").hidden && (report === state.diagnosticReport ||
          (report.report_id && report.report_id === state.diagnosticReport?.report_id)) ? 'aria-current="true"' : ""}
        ${state.diagnosticBusy ? "disabled" : ""}>
        <strong>${report.kind === "self_test" ? "Самотест" : "Проверка"}</strong>
        <span class="hint">${escapeHtml(formatDate(report.checked_at))}</span>
        <span>${escapeHtml(report.summary || "Открыть результат")}</span>
      </button>`).join("") || historyError || "Проверок пока нет.";
    if (focusResult) (list.querySelector("button:enabled") || list).focus({preventScroll: true});
  }

  function bindAppChecks() {
    $("#open-checks").addEventListener("click", () => {
      if (state.diagnosticBusy) { toast("Дождитесь завершения текущей проверки."); return; }
      state.diagnosticProfileKey = state.launchProfileKey;
      activateView("diagnostics");
    });
    $("#diagnostic-profile").addEventListener("change", () => {
      state.diagnosticProfileKey = $("#diagnostic-profile").value;
      loadAppChecks();
    });
    $("#diagnostic-run").addEventListener("click", () => loadAppChecks("run"));
    $("#diagnostic-current").addEventListener("click", () => loadAppChecks());
    $("#diagnostic-comparison").addEventListener("click", event => {
      const help = event.target.closest("[data-check-help]");
      if (!help) return;
      const item = $("#diagnostic-results").querySelector(`[data-check-key="${CSS.escape(help.dataset.checkHelp)}"]`);
      if (!item) return;
      item.tabIndex = -1;
      item.focus({preventScroll: true});
      item.scrollIntoView({block: "center"});
    });
    $("#diagnostic-retry-history").addEventListener("click", () => {
      if (!historyLoading) loadCheckHistory();
    });
    $("#diagnostic-more").addEventListener("click", () => {
      historyLimit += historyPageSize;
      renderCheckHistory();
    });
    $("#diagnostic-self-test").addEventListener("click", () => loadAppChecks("self-test"));
    $("#diagnostic-copy").addEventListener("click", async () => {
      if (!state.diagnosticReport) return;
      try { await navigator.clipboard.writeText(JSON.stringify(state.diagnosticReport, null, 2)); toast("Отчёт скопирован"); }
      catch { toast("Не удалось скопировать отчёт. Результат сохранён в журнале проверок, если запись журнала доступна."); }
    });
    document.addEventListener("click", async event => {
      const history = event.target.closest('[data-check-history]');
      if (history && !state.diagnosticBusy) {
        const report = reports[Number(history.dataset.checkHistory)];
        if (report && report.profile_key === state.diagnosticProfileKey) {
          ++checkRequest;
          renderAppChecks(report, true);
          $(".diagnostic-toolbar").scrollIntoView({block: "nearest"});
        }
        return;
      }
      const button = event.target.closest('[data-check-action]');
      if (!button || !state.diagnosticReport || state.diagnosticBusy) return;
      const view = button.dataset.checkAction;
      const key = state.diagnosticReport.profile_key;
      const check = button.closest("[data-check-key]").dataset.checkKey;
      if (check === "runtime") {
        applyUiMode("advanced");
        $("#diagnostic-dependencies").focus();
        return;
      }
      if (view === "mode") {
        applyUiMode("advanced");
        $("#dry-run-button").focus();
        return;
      }
      if (check === "schedule") {
        $("#home-edit-schedule").click();
        return;
      }
      if (["profiles", "browser", "messages", "logs"].includes(view) && check !== "configuration" &&
          !state.diagnostics?.profiles?.items?.some(p => p.key === key)) {
        toast("Профиль недоступен. Обновите список и повторите проверку.");
        return;
      }
      if (view === "browser") {
        if (state.loginInProgress) { toast("Сначала завершите или отмените вход."); return; }
        $("#bot-profile").value = key;
      }
      if (view === "profiles") {
        state.selectedProfileKey = key;
        if (state.fullDiagnosticsLoaded) renderProfiles(state.diagnostics || {});
      }
      if (view === "messages" && !await selectMessageScope(key)) return;
      if (isAdvancedView(view)) applyUiMode("advanced");
      activateView(view, view === "logs" ? button.dataset.checkSource : null);
      if (check === "telegram") $("#telegram-state").scrollIntoView({block: "center"});
      if (check === "queue" || check === "controls") window.scrollTo(0, 0);
      if (["recipients", "timing"].includes(check) || (check === "delivery" && view === "profiles")) $("#profile-targets").scrollIntoView({block: "nearest"});
      if (view === "browser") loadSelectedBrowserProfile().catch(error => toast(error.message));
    });
  }

  return {bindAppChecks, refreshAppChecks, renderAppChecks, renderDiagnosticProfiles};
})();

// Сводка и подробности диагностики в расширенном режиме.
function renderHealthSignals(items) {
  const box = $("#health-signals");
  box.innerHTML = "";
  const data = items.length ? items : [{
    label: "Состояние",
    state: "Нет данных",
    severity: "info",
    details: "Диагностика ещё не вернула сигналы.",
  }];
  for (const item of data.slice(0, 8)) {
    const card = document.createElement("div");
    card.className = `signal-item ${healthKind(item.severity)}`;
    const top = document.createElement("div");
    top.className = "signal-top";
    const label = document.createElement("div");
    label.className = "signal-label";
    label.textContent = text(item.label);
    const stateLabel = document.createElement("div");
    stateLabel.className = "signal-state";
    stateLabel.textContent = text(item.state);
    const details = document.createElement("div");
    details.className = "signal-details";
    details.textContent = text(item.details);
    top.append(label, stateLabel);
    card.append(top, details);
    box.appendChild(card);
  }
}

function renderRecommendations(health) {
  const box = $("#recommendations");
  box.innerHTML = "";
  const issues = (health.issues || []).filter((item) => item.severity === "critical" || item.severity === "warning");
  const data = (health.recommendations || []).length
    ? health.recommendations
    : issues.map((item) => `${item.title}: ${item.details}`);
  const visible = data.length ? data : ["Обязательных действий сейчас нет."];
  for (const item of visible.slice(0, 8)) {
    const div = document.createElement("div");
    div.className = "list-item";
    div.textContent = item;
    box.appendChild(div);
  }
}

function renderDiagnosticsPanel(diag) {
  const depsBox = $("#dependency-list");
  if (depsBox) {
    const modules = ((diag.dependencies && diag.dependencies.modules) || []).filter(Boolean);
    depsBox.innerHTML = modules.map((item) => `
      <div class="dependency-item">
        <div class="dependency-top">
          <div class="dependency-name">${escapeHtml(item.module)}</div>
          <span class="badge ${item.installed ? "ok" : item.required ? "bad" : "warn"}">${item.installed ? "есть" : "нет"}</span>
        </div>
        <div class="dependency-meta">${escapeHtml(item.hint || "")}</div>
      </div>
    `).join("") || `<div class="list-item">Нет данных по зависимостям</div>`;
  }

  const filesBox = $("#file-list");
  if (filesBox) {
    const files = (diag.file_details || []).filter(Boolean);
    filesBox.innerHTML = files.map((item) => {
      const valid = item.valid !== undefined ? Boolean(item.valid) : Boolean(item.exists);
      return `
        <div class="file-item">
          <div class="file-top">
            <div class="file-name">${escapeHtml(item.file_kind || item.kind || "file")}</div>
            <span class="badge ${valid ? "ok" : "warn"}">${escapeHtml(item.status || (item.exists ? "OK" : "нет"))}</span>
          </div>
          <div class="file-meta">${escapeHtml(item.path || "")}</div>
          <div class="file-meta">${formatBytes(item.size)} · ${formatDate(item.modified_at)} · ${escapeHtml(item.meaning || "")}</div>
          <div class="file-actions">
            <button class="btn secondary mini" data-open-path="${escapeHtml(item.path || "")}">Открыть</button>
            <button class="btn secondary mini" data-open-path="${escapeHtml(item.path || "")}" data-open-parent="1">Папка</button>
            <button class="btn secondary mini" data-copy-path="${escapeHtml(item.path || "")}">Копировать путь</button>
          </div>
        </div>
      `;
    }).join("") || `<div class="list-item">Нет данных по файлам</div>`;
  }

}

function renderRunProgress(run = {}) {
  const runProgress = $("#run-progress");
  if (!runProgress) return;
  const total = Number(run.total_targets || 0);
  const done = Number(run.success_count || 0) + Number(run.skipped_count || 0) + Number(run.failed_count || 0);
  const percent = total > 0 ? Math.max(0, Math.min(100, Math.round((done / total) * 100))) : 0;
  runProgress.innerHTML = `
    <div class="progress-head">
      <span>${escapeHtml(run.outcome?.label || "Ожидание отправки")}</span>
      <span>${percent}%</span>
    </div>
    <div class="progress-track"><span style="width:${percent}%"></span></div>
    <div class="progress-meta">
      <span>Подтверждено: ${Number(run.outcome?.confirmed_count || 0)}</span>
      <span>Пропущено: ${Number(run.skipped_count || 0)}</span>
      <span>Ошибок: ${Number(run.failed_count || 0)}</span>
    </div>
  `;
}

function renderRunHistory(items = []) {
  const runHistory = $("#run-history");
  if (!runHistory) return;
  const historyState = state.diagnostics?.run_history_state || {};
  const recent = Array.isArray(items) ? items.slice(0, 6) : [];
  const warning = historyState.message ? `<p role="status">${escapeHtml(historyState.message)}</p>` : "";
  if (!recent.length) {
    runHistory.innerHTML = warning || '<p class="hint">Нет завершённых запусков.</p>';
    return;
  }
  runHistory.innerHTML = warning + recent.map(item => {
    const kind = item.outcome?.kind || "info";
    const title = item.outcome?.label || "Результат не записан";
    const accepted = Number(item.outcome?.confirmed_count || 0);
    const meta = [
      item.at ? formatDate(item.at) : "",
      accepted && item.total >= accepted ? `TikTok принял ${accepted} из ${item.total}` : "",
      item.reason || "",
      item.duration != null ? `${item.duration} с` : "",
    ].filter(Boolean).join(" · ");
    return `
      <div class="history-item ${kind}">
        <span>${escapeHtml(title)}</span>
        <small>${escapeHtml(meta)}</small>
      </div>
    `;
  }).join("");
}

function elapsedMs(value, fallback = "--") {
  return value === undefined ? fallback : `${Math.round(Number(value || 0))} ms`;
}

function renderWorkerLifecycle(summary = {}) {
  const box = $("#worker-lifecycle");
  if (!box) return;
  const events = Array.isArray(summary.events) ? summary.events.slice(-10).reverse() : [];
  const visible = events.length
    ? events
    : [{ event: "empty", stage: "Истории worker пока нет", time: "--", reason: "Запусти self-test или worker, чтобы увидеть этапы." }];
  box.innerHTML = visible.map((item) => {
    const event = item.event || "event";
    const phase = item.phase || item.stage || event;
    const elapsed = elapsedMs(item.elapsed_ms, "");
    const reason = item.reason || item.status || item.profile_key || "";
    const kind = event === "run_failed" || item.success === false
      ? "bad"
      : Number(item.elapsed_ms || 0) >= 5000
        ? "warn"
        : "ok";
    const meta = [item.time || "--", elapsed, reason].filter(Boolean).join(" · ");
    return `
      <div class="lifecycle-item ${kind}">
        <span>${escapeHtml(phase)}</span>
        <small>${escapeHtml(meta)}</small>
      </div>
    `;
  }).join("");
}

function renderOverviewSummary(diag) {
  const health = diag.health || {};
  const browser = diag.browser_profile || {};
  const schedule = diag.worker_schedule || {};
  const stateData = diag.state || {};
  const messages = diag.message_pool_details || {};
  const worker = diag.worker || {};
  const telegram = diag.telegram_bot || {};
  const app = diag.app || {};
  renderHomeEnvironment(app, diag.dependencies);
  const summary = $("#setup-summary");
  const report = $("#setup-report");
  const timeline = $("#overview-timeline");
  if (!summary || !report) return;
  const scheduleStale = scheduleIsStale(schedule);
  const auth = browserAuthStatus(browser);

  const cards = [
    ["Готовность", Number.isFinite(health.score) ? `${health.score}/100` : "Расчёт", health.status || "info"],
    ["Авторизация", auth.label, auth.kind],
    ["Автозапуск", scheduleStale ? "Проверьте время" : scheduleStatusLabel(schedule), scheduleKind(schedule)],
    ["Профиль", stateData.active_profile || "—", "info"],
  ];
  summary.innerHTML = cards.map(([label, value, kind]) => `
    <div class="summary-card ${badgeKind(kind)}">
      <div class="summary-value">${escapeHtml(value)}</div>
      <div class="summary-label">${escapeHtml(label)}</div>
    </div>
  `).join("");

  if (timeline) {
    const recentSuccess = health.recent_success || "нет свежего успеха";
    const recentError = health.recent_error || "нет свежих ошибок";
    const items = [
      ["Отправка", worker.running ? `запущена · PID ${worker.pid}` : "не выполняется"],
      ["Telegram", telegram.issue?.title || (telegram.running ? "Бот включён" : diag.telegram_ready ? "Бот выключен" : "Не настроен")],
      ["Версия", `${app.name || "TikTok Heart"} ${app.version || "2.0.0"}`],
      ["Последний успех", recentSuccess],
      ["Последняя ошибка", recentError],
      ["Резервные копии профиля", backupSummary(browser.backup_count, browser.backup_bytes)],
    ];
    timeline.innerHTML = items.map(([label, value]) => `
      <div class="timeline-item">
        <div class="timeline-label">${escapeHtml(label)}</div>
        <div class="timeline-value">${escapeHtml(value)}</div>
      </div>
    `).join("");
  }

  const recommendations = (health.recommendations || []).slice(0, 5);
  report.textContent = [
    `Готовность         : ${Number.isFinite(health.score) ? `${health.score}/100` : "расчёт"} · ${health.summary || "—"}`,
    `Активный профиль  : ${stateData.active_profile || "—"}`,
    `Cookies Chromium   : ${browser.cookies_exists ? "есть" : "нет"}`,
    `Размер профиля     : ${formatBytes(browser.size_bytes)}`,
    `Резервные копии    : ${backupSummary(browser.backup_count, browser.backup_bytes)}`,
    `Сообщения          : ${messages.unique_count || messages.count || 0} уникальных`,
    `Автозапуск         : ${scheduleStatusLabel(schedule)} · ${scheduleMetaLabel(schedule)}`,
    `Следующий запуск   : ${scheduleNextLabel(schedule)}`,
    "",
    "Что сделать",
    ...(recommendations.length ? recommendations.map((item) => `- ${item}`) : ["- Критичных действий сейчас нет."]),
  ].join("\n");
}

function renderPerformanceSummary(performance = {}) {
  const box = $("#performance-summary");
  if (!box) return;
  const workerPerf = performance.worker || {};
  const latest = performance.latest || {};
  const worst = performance.worst || {};
  const events = Array.isArray(performance.events) ? performance.events : [];
  const status = performance.status || "ok";
  const statusKind = status === "critical" ? "bad" : status === "warning" ? "warn" : "ok";
  const statusLabel = status === "critical" ? "критично" : status === "warning" ? "есть задержки" : "спокойно";
  const rows = [
    ["Статус", statusLabel, statusKind],
    ["Последний slow", elapsedMs(latest.elapsed_ms), statusKind],
    ["Худший", elapsedMs(worst.elapsed_ms), statusKind],
    ["Событий", String(performance.slow_count || 0), Number(performance.warning_count || 0) ? "warn" : "ok"],
    ["Worker slow", elapsedMs(workerPerf.worst?.elapsed_ms), workerPerf.status === "critical" ? "bad" : Number(workerPerf.warning_count || 0) ? "warn" : "ok"],
  ];
  function eventRow(item, title, emptyLabel) {
    const meta = item.elapsed_ms ? `${elapsedMs(item.elapsed_ms)} · ${item.time || ""}` : emptyLabel;
    return `<div class="performance-event">
      <span>${escapeHtml(title)}</span>
      <small>${escapeHtml(meta)}</small>
    </div>`;
  }
  const visibleEvents = events.length
    ? events
    : [{ method: "", path: "Медленных запросов пока нет", elapsed_ms: 0, time: "" }];
  const workerEvents = Array.isArray(workerPerf.events) && workerPerf.events.length
    ? workerPerf.events
    : [{ phase: "worker phase history empty", elapsed_ms: 0, time: "" }];

  box.innerHTML = `
    <div class="performance-cards">
      ${rows.map(([label, value, kind]) => `
        <div class="performance-card ${badgeKind(kind)}">
          <strong>${escapeHtml(value)}</strong>
          <span>${escapeHtml(label)}</span>
        </div>
      `).join("")}
    </div>
    <div class="performance-events">
      ${visibleEvents.map(item => eventRow(item,
        [item.method, item.path].filter(Boolean).join(" ") || item.path || "--", "лог пуст")).join("")}
    </div>
    <div class="performance-events">
      ${workerEvents.map(item => eventRow(item, item.phase || item.stage || "worker", "worker phase log пуст")).join("")}
    </div>
  `;
}
