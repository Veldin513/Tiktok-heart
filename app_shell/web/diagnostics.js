"use strict";

const {bindAppChecks, refreshAppChecks, renderAppChecks, renderDiagnosticProfiles, syncDiagnosticProfiles} = (() => {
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
    const groups = [
      ["blocked", historical ? "Мешало отправке" : "Что исправить", "M3 12a9 9 0 1 0 18 0 9 9 0 0 0-18 0ZM6 6l12 12"],
      ["unknown", "Не удалось проверить", "M3 12a9 9 0 1 0 18 0 9 9 0 0 0-18 0ZM9 9a3 3 0 1 1 5 2l-2 2v1m0 3h.01"],
      ["attention", "Требует внимания", "M12 3 2 20h20ZM12 9v5m0 3h.01"],
      ["attempt", "Последняя попытка", "M21 3 3 10.5l7.5 3L14 21zM10.5 13.5 21 3"],
      ["normal", "Состояние компонентов", "M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z"],
    ];
    let delivery = "";
    const rows = groups.map(([group, title, icon]) => {
      const items = checks.filter(item => checkGroup(item) === group);
      if (!items.length) return "";
      const list = items.map(item => {
        const tone = group === "blocked" ? "bad" : group === "unknown" ? "warn" : badgeKind(item.status);
        let action = Object.hasOwn(actions, item.action) ? actions[item.action] : "";
        if (item.key === "runtime") action = "Показать зависимости";
        if (item.key === "telegram") action = "К настройкам Telegram";
        if (item.key === "schedule") action = "К расписанию";
        const destination = ["queue", "controls"].includes(item.key) ? "queue"
          : ["timing", "recipients", "delivery"].includes(item.key) && item.reason !== "profile_disabled"
            ? "targets" : "profiles";
        if (item.action === "profiles" && destination !== "profiles") {
          action = destination === "queue" ? "К очереди" : "К адресатам";
        }
        const canOpen = !historical && action && (group !== "normal" || item.action === "logs");
        const hint = text => text && text !== item.state ? `<p class="hint">${escapeHtml(text)}</p>` : "";
        const details = [
          item.details,
          item.verified_at && "Проверка входа · " + formatDate(item.verified_at),
          item.attempt_at && "Последняя попытка · " + formatDate(item.attempt_at),
        ].filter(Boolean).join(" ");
        const summary = `<span class="diagnostic-name">${escapeHtml(item.title || "Результат проверки")}</span>
          <span class="diagnostic-state ${tone}">${escapeHtml(item.state || (item.status === "ok" ? "Готово" : "Нужна проверка"))}</span>`;
        const link = canOpen ? `<button class="home-link" data-check-action="${escapeHtml(item.action)}"
          ${item.action === "profiles" ? `data-check-destination="${destination}"` : ""}
          data-check-source="${item.source === "log" ? "log" : "worker_stdout"}">${escapeHtml(action)}</button>` : "";
        if (group === "attempt") {
          const outcomeTone = {accepted: "ok", rejected: "bad", failed: "bad", unknown: "warn", partial: "warn"};
          const color = Object.hasOwn(outcomeTone, item.outcome) ? outcomeTone[item.outcome] : "";
          const when = item.attempt_at ? formatShortTime(item.attempt_at, true) : "";
          return `<article class="diagnostic-item diagnostic-attempt" data-check-key="delivery">
            <strong class="diagnostic-state ${color}">${escapeHtml(item.state)}</strong>
            ${hint(item.details)}${hint(item.notification)}
            <div><span class="hint">${escapeHtml(when)}</span>${link}</div></article>`;
        }
        return group === "normal"
          ? `<details class="diagnostic-item" data-check-key="${escapeHtml(item.key)}"><summary>${summary}</summary><p class="hint">${escapeHtml(details)}</p>${link}</details>`
          : `<article class="diagnostic-item" data-check-key="${escapeHtml(item.key)}"><div>${summary}</div>${hint(details)}${link}</article>`;
      }).join("");
      const count = items.length > 1 && group !== "normal" ? `<span>${items.length}</span>` : "";
      const section = `<section class="panel diagnostic-group" data-check-group="${group}">
        <h2><svg class="section-icon" viewBox="0 0 24 24" aria-hidden="true"><path d="${icon}"/></svg>${title}${count}</h2>${list}</section>`;
      if (group !== "attempt") return section;
      delivery = section;
      return "";
    });
    updateMarkup($("#diagnostic-checks"), checks.length ? rows.join("") : '<p class="hint">Нет результатов проверки.</p>');
    updateMarkup($("#diagnostic-delivery"), delivery);
  }

  function renderDiagnosticProfiles(profiles, key) {
    return selectProfile($("#diagnostic-profile"), profiles, key, profiles.length ? "Выберите доступный профиль" : "Нет профилей");
  }

  function syncDiagnosticProfiles(profiles) {
    const key = state.diagnosticProfileKey;
    if (!key || !profiles || state.activeView !== "diagnostics") return;
    const selected = $("#diagnostic-profile").value === key;
    const available = renderDiagnosticProfiles(profiles, key);
    if (selected && !available) {
      // Поздний ответ проверки уже не должен возвращать удалённый профиль.
      ++checkRequest;
      clearReport();
      $(".diagnostic-toolbar").dataset.kind = "warning";
      $("#diagnostic-summary").textContent = profiles.length
        ? "Профиль недоступен. Выберите другой профиль." : "Профиль недоступен. Создайте профиль в разделе «Профили и очередь».";
      renderCheckHistory();
    } else if (!selected && available && !state.diagnosticReport && $("#diagnostic-current").hidden &&
               $(".diagnostic-toolbar").dataset.kind === "warning") {
      $(".diagnostic-toolbar").dataset.kind = "info";
      $("#diagnostic-summary").textContent = "Профиль снова доступен. Выполните проверку.";
    }
    setCheckControlsDisabled(state.diagnosticBusy);
  }

  function checkRow(key) {
    return $("#diagnostic-results").querySelector(`[data-check-key="${CSS.escape(key)}"]`);
  }

  function reportTitle(report, compact = false) {
    if (report.kind === "preview" && report.blockers > 0) return "Есть препятствия для отправки";
    if (report.summary === "Текущих препятствий в проверенных данных не найдено.") {
      return compact ? "Без замечаний" : "Проверка без замечаний";
    }
    return report.summary;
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
      (reportTitle(report) || "Краткий результат недоступен");
    $("#diagnostic-meta").textContent = [
      report.profile_label || report.profile_key || "Профиль не выбран",
      report.checked_at && formatShortTime(report.checked_at, true),
      Number.isFinite(report.duration_ms) && report.duration_ms + " мс",
      historical ? "Данные на момент проверки" : report.kind === "preview" ? "Предпросмотр без сохранения" : "",
      report.log_saved === false && "Журнал не удалось сохранить. Скопируйте отчёт.",
    ].filter(Boolean).join(" · ");
    const checks = report.checks || [];
    const pause = checks.find(item => item.key === "timing" && item.reason === "cooldown" &&
      item.status === "info" && !item.blocking);
    const timing = $("#diagnostic-timing");
    timing.hidden = !pause;
    const until = pause?.next_send_at ? formatShortTime(pause.next_send_at, true) : pause?.next_send_at_text;
    timing.textContent = pause ? "Пауза между отправками" + (until ? " до " + until : "") : "";
    const totals = {
      passed: checks.filter(item => item.status === "ok" && !item.blocking).length,
      blockers: report.blockers ?? checks.filter(item => item.blocking).length,
      issues: report.warnings ?? checks.filter(item => checkGroup(item) === "attention").length,
      unknown: report.unknown ?? checks.filter(item => item.status === "unknown").length,
    };
    for (const [key, count] of Object.entries(totals)) {
      const field = $("#check-" + key);
      field.textContent = count;
      field.classList.toggle("nonzero", count > 0);
    }
    $("#diagnostic-counts").hidden = !Object.values(totals).some(Boolean);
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
    const selector = $("#diagnostic-profile");
    selector.disabled = disabled;
    $("#diagnostic-run").disabled = $("#diagnostic-self-test").disabled =
      disabled || Boolean(state.diagnosticProfileKey && !selector.value);
  }

  function refreshAppChecks(contextProfile) {
    if (!state.diagnosticBusy && contextProfile) state.diagnosticProfileKey = contextProfile;
    const report = state.diagnosticReport;
    const keep = report?.kind === "preview" && report.profile_key === state.diagnosticProfileKey && $("#diagnostic-current").hidden;
    loadAppChecks("preview", keep).catch(showError);
    loadCheckHistory(keep && !historyError);
  }

  function clearReport(placeholder = "") {
    state.diagnosticReport = null;
    $("#diagnostic-current").hidden = true;
    updateMarkup($("#diagnostic-checks"), placeholder);
    updateMarkup($("#diagnostic-delivery"), "");
    $("#diagnostic-counts").hidden = true;
    $("#diagnostic-meta").textContent = "";
    $("#diagnostic-timing").hidden = true;
    $("#diagnostic-timing").textContent = "";
    $("#diagnostic-test-result").textContent = "";
    $("#diagnostic-copy").disabled = true;
  }

  async function loadAppChecks(mode = "preview", keep = false) {
    if (state.diagnosticBusy) return;
    const run = mode !== "preview";
    const origin = document.activeElement;
    const startScroll = window.scrollY;
    const followResult = origin.matches("#diagnostic-run, #diagnostic-self-test, #diagnostic-current");
    const summary = $("#diagnostic-summary");
    const request = ++checkRequest;
    const key = state.diagnosticProfileKey || state.launchProfileKey || "";
    const details = state.diagnosticReport?.profile_key === key && $("#diagnostic-current").hidden
      ? $$("#diagnostic-checks details") : [];
    state.diagnosticProfileKey = key || null;
    // An archive can be opened before the preview returns and cancels that response.
    // Keep the live selector in sync before displaying the new profile's history.
    if ($("#diagnostic-profile").value !== key) {
      renderDiagnosticProfiles(state.diagnostics?.profiles?.items || [], key);
    }
    if (run) state.diagnosticBusy = true;
    if (!keep) {
      historyLimit = historyPageSize;
      $(".diagnostic-toolbar").dataset.kind = "loading";
      clearReport('<div class="check-placeholder" aria-hidden="true"></div>');
      renderCheckHistory();
      summary.textContent = mode === "self-test" ? "Выполняется самотест запуска. Подождите…" : "Проверяем приложение…";
    }
    setCheckControlsDisabled(run);
    if (!keep && followResult) {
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
      const focused = document.activeElement;
      const row = focused.closest("#diagnostic-results [data-check-key]");
      const bounds = row && focused.getBoundingClientRect();
      renderAppChecks(report);
      if (details.length && !details[0].isConnected && report.profile_key === key) {
        const expanded = new Set(details.filter(item => item.open).map(item => item.dataset.checkKey));
        for (const item of $$("#diagnostic-checks details")) item.open = expanded.has(item.dataset.checkKey);
      }
      if (row && !row.isConnected) {
        const current = report.profile_key === key ? checkRow(row.dataset.checkKey) : null;
        const button = focused.matches("button") && current?.querySelector("button");
        const target = button || current?.querySelector("summary") || current || $("#diagnostic-profile");
        if (target.matches("article")) target.tabIndex = -1;
        target.focus({preventScroll: true});
        if (bounds.top >= 0 && bounds.bottom <= innerHeight) target.scrollIntoView({block: "nearest"});
      }
      if (run) loadCheckHistory();
    } catch (error) {
      if (request === checkRequest) {
        const reading = document.activeElement.closest("#diagnostic-checks, #diagnostic-delivery, #diagnostic-comparison");
        clearReport();
        $(".diagnostic-toolbar").dataset.kind = "warning";
        summary.textContent = `Проверку не удалось завершить: ${error.message}`;
        $("#diagnostic-meta").textContent = run
          ? "Предпросмотр обновит данные без самотеста." : "";
        $("#diagnostic-current").textContent = run ? "Открыть предпросмотр" : "Повторить просмотр";
        $("#diagnostic-current").hidden = false;
        if (reading) $("#diagnostic-current").focus();
      }
    } finally {
      if (run) state.diagnosticBusy = false;
      if (run || request === checkRequest) setCheckControlsDisabled(false);
      if (request === checkRequest) {
        if (run || !state.diagnosticReport) renderCheckHistory();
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

  async function loadCheckHistory(keep = false) {
    const request = ++historyRequest;
    historyLoading = !keep;
    if (!keep) renderCheckHistory();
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
    box.hidden = !current?.profile_key || historyLoading || !!historyError || !Number.isFinite(current.checked_at);
    if (box.hidden) return updateMarkup(box, "");
    const previous = items.map(item => item.report).filter(report =>
      report.profile_key === current.profile_key && (!current.report_id || report.report_id !== current.report_id) &&
      Number.isFinite(report.checked_at) && report.checked_at > 0 && report.checked_at < current.checked_at
    ).sort((a, b) => b.checked_at - a.checked_at)[0];
    if (!previous) {
      updateMarkup(box, current.kind === "preview" && !items.length
        ? "Нажмите «Проверить», чтобы сохранить результат для сравнения."
        : "Для сравнения нет более ранней проверки этого профиля.");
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
    const when = formatShortTime(previous.checked_at, true);
    const partial = compared < before.size || compared < after.size;
    if (!changes.length) {
      updateMarkup(box, !compared ? "Нет общих пунктов с проверкой от " + escapeHtml(when) + "."
        : (partial ? "Общие пункты без изменений с " : "Без изменений с ") + escapeHtml(when));
      return;
    }
    updateMarkup(box, `<details><summary>Изменения с ${escapeHtml(when)} · ${changes.length}</summary>
      <ul>${changes.join("")}</ul>${partial ? "Сравнены только общие пункты." : ""}</details>`);
  }

  function renderCheckHistory(extend = false) {
    const key = state.diagnosticProfileKey || state.launchProfileKey;
    const items = reports.map((report, index) => ({report, index})).filter(item => item.report.profile_key === key);
    if (!extend) renderCheckComparison(state.diagnosticReport, items);
    $("#diagnostic-more").hidden = historyLoading || items.length <= historyLimit;
    const retry = $("#diagnostic-retry-history");
    const focusResult = document.activeElement === retry && !historyError;
    retry.hidden = !historyError;
    retry.setAttribute("aria-disabled", String(historyLoading));
    const list = $("#diagnostic-history");
    if (historyLoading) {
      updateMarkup(list, "Загружаем историю…");
      return;
    }
    const first = extend ? list.childElementCount : 0;
    const html = items.slice(first, historyLimit).map(({report, index}) => `
      <button class="history-entry" data-kind="${escapeHtml(report.status || "info")}" data-check-history="${index}"
        ${!$("#diagnostic-current").hidden && (report === state.diagnosticReport ||
          (report.report_id && report.report_id === state.diagnosticReport?.report_id)) ? 'aria-current="true"' : ""}
        ${state.diagnosticBusy ? "disabled" : ""}>
        <strong>${report.kind === "self_test" ? "Самотест" : "Проверка"}</strong>
        <span class="hint">${escapeHtml(formatShortTime(report.checked_at, true))}</span>
        <span>${escapeHtml(reportTitle(report, true) || "Открыть результат")}</span>
      </button>`).join("");
    if (extend) {
      list._markup = null;
      list.insertAdjacentHTML("beforeend", html);
      list.children[first]?.focus();
    } else updateMarkup(list, html || historyError || '<span class="history-empty">Проверок пока нет.</span>');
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
      const item = checkRow(help.dataset.checkHelp);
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
      renderCheckHistory(true);
    });
    $("#diagnostic-self-test").addEventListener("click", () => loadAppChecks("self-test"));
    $("#diagnostic-copy").addEventListener("click", async () => {
      if (!state.diagnosticReport) return;
      await copyWithNotice(JSON.stringify(state.diagnosticReport, null, 2), "Отчёт скопирован",
        "Не удалось скопировать отчёт. Результат сохранён в журнале проверок, если запись журнала доступна.");
    });
    document.addEventListener("click", async event => {
      const history = event.target.closest('[data-check-history]');
      if (history && !state.diagnosticBusy) {
        const report = reports[Number(history.dataset.checkHistory)];
        if (report && report.profile_key === state.diagnosticProfileKey) {
          ++checkRequest;
          renderAppChecks(report, true);
          $("#diagnostic-current").focus({preventScroll: true});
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
        const deps = $("#diagnostic-dependencies");
        deps.closest("details").open = true;
        deps.focus({preventScroll: true});
        deps.scrollIntoView({block: "center"});
        return;
      }
      if (view === "mode") {
        $("#dry-run-button").focus();
        return;
      }
      if (check === "schedule") {
        $("#home-edit-schedule").click();
        return;
      }
      if (["profiles", "browser", "messages", "logs"].includes(view) && check !== "configuration" && !findProfile(key)) {
        toast("Профиль недоступен. Обновите список и повторите проверку.");
        return;
      }
      if (view === "browser") return openBrowserProfile(key);
      if (view === "messages" && !await selectMessageScope(key)) return;
      if (view === "profiles") return openProfileLists(key, button.dataset.checkDestination);
      activateView(view, view === "logs" ? button.dataset.checkSource : null);
      if (check === "telegram") $("#telegram-state").scrollIntoView({block: "center"});
    });
  }

  return {bindAppChecks, refreshAppChecks, renderAppChecks, renderDiagnosticProfiles, syncDiagnosticProfiles};
})();

// Сводка и подробности диагностики.
function renderHealthSignals(items) {
  const data = items.length ? items : [{
    label: "Состояние",
    state: "Нет данных",
    severity: "info",
    details: "Диагностика ещё не вернула сигналы.",
  }];
  updateMarkup($("#health-signals"), data.slice(0, 8).map(item => `
    <div class="signal-item ${healthKind(item.severity)}">
      <div class="signal-top">
        <div class="signal-label">${escapeHtml(text(item.label))}</div>
        <div class="signal-state">${escapeHtml(text(item.state))}</div>
      </div>
      <div class="signal-details">${escapeHtml(text(item.details))}</div>
    </div>`).join(""));
}

function renderRecommendations(health) {
  const issues = (health.issues || []).filter((item) => item.severity === "critical" || item.severity === "warning");
  const data = (health.recommendations || []).length
    ? health.recommendations
    : issues.map((item) => `${item.title}: ${item.details}`);
  const visible = data.length ? data : ["Обязательных действий сейчас нет."];
  updateMarkup($("#recommendations"), visible.slice(0, 8)
    .map(item => `<div class="list-item">${escapeHtml(item)}</div>`).join(""));
}

function renderDiagnosticsPanel(diag) {
  syncDiagnosticProfiles(diag.profiles?.items);
  const depsBox = $("#dependency-list");
  if (depsBox) {
    const modules = ((diag.dependencies && diag.dependencies.modules) || []).filter(Boolean);
    updateMarkup(depsBox, modules.map((item) => `
      <div class="dependency-item">
        <div class="dependency-top">
          <div class="dependency-name">${escapeHtml(item.module)}</div>
          <span class="badge ${item.installed ? "ok" : item.required ? "bad" : "warn"}">${item.installed ? "есть" : "нет"}</span>
        </div>
        <div class="dependency-meta">${escapeHtml(item.hint || "")}</div>
      </div>
    `).join("") || `<div class="list-item">Нет данных по зависимостям</div>`);
  }

  const filesBox = $("#file-list");
  if (filesBox) {
    const files = (diag.file_details || []).filter(Boolean);
    updateMarkup(filesBox, files.map((item) => {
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
            <button class="btn secondary" data-open-path="${escapeHtml(item.path || "")}">Открыть</button>
            <button class="btn secondary" data-open-path="${escapeHtml(item.path || "")}" data-open-parent="1">Папка</button>
            <button class="btn secondary" data-copy-path="${escapeHtml(item.path || "")}">Копировать путь</button>
          </div>
        </div>
      `;
    }).join("") || `<div class="list-item">Нет данных по файлам</div>`);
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
    <progress class="progress-track" value="${percent}" max="100" aria-label="Ход отправки"></progress>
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

function renderOverviewSummary(diag, schedule) {
  const health = diag.health || {};
  const browser = diag.browser_profile || {};
  const stateData = diag.state || {};
  const messages = diag.message_pool_details || {};
  const worker = diag.worker || {};
  const telegram = diag.telegram_bot || {};
  const app = diag.app || {};
  renderHomeEnvironment(diag.dependencies);
  const summary = $("#setup-summary");
  const report = $("#setup-report");
  const timeline = $("#overview-timeline");
  if (!summary || !report) return;
  const auth = browserAuthStatus(browser);

  const cards = [
    ["Готовность", Number.isFinite(health.score) ? `${health.score}/100` : "Расчёт", health.status || "info"],
    ["Авторизация", auth.label, auth.kind],
    ["Автозапуск", schedule.stale ? "Проверьте время" : schedule.label, schedule.kind],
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
    `Автозапуск         : ${schedule.label} · ${schedule.meta}`,
    `Следующий запуск   : ${schedule.next}`,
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
