"use strict";

const activity = (() => {
  let homeRevision = "";
  let homeRequest = 0;
  let archive = null;
  let pendingRun = null;

  function runLabel(run) {
    const view = run.outcome;
    if (run.check) return ["failed", "stopped", "unknown", "rejected"].includes(view.code)
      ? view.label : "Проверка без отправки";
    if (view.code === "accepted" && view.confirmed_count > 1) return "TikTok принял все сообщения";
    if (view.code === "skipped") return "Пропущено";
    return view.label;
  }

  function resultKind(run) {
    if (run.outcome?.code === "skipped" && !run.check && !run.dry_run && !run.summary?.dry_run) return "skipped";
    return run.outcome?.kind || "info";
  }

  function stepText(step) {
    return [step.label, step.target, step.interrupted && "этап прерван"].filter(Boolean).join(" · ");
  }

  // An interrupted step can identify the chat even when no delivery result was written.
  function recipients(run) {
    return [...new Set([...(run.targets || []).map(t => t.name), ...(run.steps || []).map(s => s.target)].filter(Boolean))];
  }

  function summary(run, archiveRow = false) {
    const view = run.outcome;
    const count = run.total && !run.check && Number.isInteger(view.confirmed_count)
      ? view.confirmed_count + " из " + run.total : "";
    const label = escapeHtml(runLabel(run));
    const names = archiveRow && recipients(run).join(", ");
    return '<time>' + escapeHtml(formatShortTime(run.at)) + '</time><strong class="result-' + escapeHtml(resultKind(run)) + '">' +
      (archiveRow ? label : '<span>' + label + '</span>') + (names ? '<small>' + escapeHtml(names) + '</small>' : '') +
      '</strong><span class="run-count">' + escapeHtml(count) + '</span>';
  }

  function linkLatest(id) {
    const button = $("#home-last-result");
    button.disabled = !id;
    button.dataset.run = id || "";
    button.title = id ? "Открыть подробности в журнале" : "";
  }

  function clearHome() {
    ++homeRequest;
    homeRevision = "";
    linkLatest();
    updateMarkup($("#home-earlier"), "");
    $("#home-earlier").hidden = true;
    $(".home-availability").hidden = true;
    updateMarkup($("#availability-list"), "");
  }

  const streakDays = new Intl.PluralRules("ru");
  function streakLabel(value) {
    if (!Number.isSafeInteger(value) || value < 0) return "—";
    const unit = {one: "день", few: "дня", many: "дней"}[streakDays.select(value)];
    return value + " " + unit;
  }

  function renderRecipients(queue) {
    const items = (queue?.recipients || []).slice();
    $(".home-availability").hidden = !items.length;
    const order = item => item.unconfirmed ? -1 : item.ready ? 0 : item.next_send_at || Infinity;
    items.sort((a, b) => order(a) - order(b));
    setPlainText("#availability-open", items.length > 3 ? "Все (" + items.length + ")" : "Открыть");
    const visible = items.slice(0, 3);
    const next = items.find(item => !item.ready && !item.unconfirmed && item.next_send_at);
    if (next && !visible.includes(next)) visible[2] = next;
    const values = [];
    const html = visible.map(item => {
      const date = item.next_send_at && new Date(item.next_send_at * 1000);
      const until = date && date.toDateString() === new Date().toDateString()
        ? date.toLocaleTimeString("ru-RU", {hour: "2-digit", minute: "2-digit"}) : formatShortTime(item.next_send_at);
      const label = item.unconfirmed ? "Проверьте чат" : item.ready ? "Без паузы"
        : date ? "Пауза до " + until : "Нет данных о паузе";
      const tone = item.unconfirmed ? "badge warn" : item.ready ? "badge ok" : "result-info";
      const name = escapeHtml(item.name);
      const streak = streakLabel(item.streak);
      const progress = item.cooldown_progress_percent;
      const bar = date && !item.unconfirmed && !item.ready && Number.isFinite(progress)
        ? '<progress class="target-cooldown" value="0" max="100" aria-label="Прошедшая часть паузы"></progress>' : "";
      if (bar) values.push(progress);
      return '<div class="availability-row"><div><strong dir="auto" title="' + name + '">' + name + '</strong>' +
        '<span class="' + tone + '">' + label + '</span></div>' +
        '<span class="home-streak' + (item.streak > 0 ? '' : ' inactive') + '" title="' +
        (streak === "—" ? "Длина серии неизвестна" : "Сохранённая серия") + '">' +
        '<svg aria-hidden="true" viewBox="0 0 24 24"><use href="#streak-fire"/></svg>' +
        '<span class="visually-hidden">Серия </span>' + streak + '</span>' + bar + '</div>';
    }).join("");
    const list = $("#availability-list");
    // Сохраняем строки при обновлении только процента прошедшей паузы.
    updateMarkup(list, html);
    list.querySelectorAll("progress").forEach((bar, i) => {
      if (bar.value !== values[i]) bar.value = values[i];
    });
  }

  async function fetchRuns(key) {
    const data = await api("/api/run-activity?profile_key=" + encodeURIComponent(key));
    if (data.profile_key !== key || !Array.isArray(data.runs)) throw new Error("Обновите историю выбранного профиля.");
    return data;
  }

  async function showHome(key, data) {
    renderRecipients(data.queue);
    const current = data.run || {};
    const revision = JSON.stringify([key, data.history_revision, current.run_id, current.completed_at, current.outcome?.code]);
    if (homeRevision === revision) return;
    homeRevision = revision;
    const request = ++homeRequest;
    const box = $("#home-earlier");
    // При повторном чтении того же профиля оставляем историю и фокус на месте.
    const empty = !data.history_revision || data.history_revision === "empty";
    const reset = empty || box.dataset.profile !== key;
    if (reset || $("#home-last-result").dataset.run !== current.run_id) linkLatest();
    if (reset) {
      box.hidden = true;
      updateMarkup(box, "");
      box.dataset.profile = key;
    }
    if (empty) return;
    try {
      const result = await fetchRuns(key);
      if (request !== homeRequest || key !== state.launchProfileKey) return;
      linkLatest(result.runs.some(run => run.run_id === current.run_id) ? current.run_id : null);
      const previous = result.runs.filter(run => current.run_id && run.run_id
        ? run.run_id !== current.run_id : !current.completed_at || run.at !== current.completed_at);
      const html = previous.slice(0, 3).map(run => run.run_id
        ? '<button type="button" class="prior-run" data-run="' + escapeHtml(run.run_id) +
          '" title="Открыть подробности в журнале">' + summary(run) + '</button>'
        : '<div class="prior-run">' + summary(run) + '</div>').join("");
      const focused = box.contains(document.activeElement) && document.activeElement.dataset.run;
      updateMarkup(box, html + (result.notice ? '<p class="hint">' + escapeHtml(result.notice) + '</p>' : ""));
      box.hidden = !box.childElementCount;
      if (focused && document.activeElement === document.body) {
        [...box.children].find(row => row.dataset.run === focused)?.focus({preventScroll: true});
      }
      if (result.notice && !result.runs.length) homeRevision = "";
    } catch {
      if (request !== homeRequest) return;
      homeRevision = "";
      linkLatest();
      updateMarkup(box, "Не удалось загрузить историю.");
      box.hidden = false;
    }
  }

  function selectTab(runs, feed = false) {
    journal.stopWatch();
    journal.clearIssue();
    const active = feed ? "tab-feed" : runs ? "tab-runs" : "tab-events";
    for (const tab of $$(".activity-tabs [aria-controls]")) {
      document.getElementById(tab.getAttribute("aria-controls")).hidden = tab.id !== active;
      tab.setAttribute("aria-pressed", String(tab.id === active));
    }
    if (runs || feed) $("#log-latest").hidden = true;
    if (!runs && !feed && innerHeight < 540) {
      requestAnimationFrame(() => {
        if (state.activeView === "logs" && !$("#log-events").hidden &&
            $("#logs").getBoundingClientRect().top + 72 > innerHeight) {
          $(".journal-bar").scrollIntoView({block: "start", behavior: "instant"});
        }
      });
    }
    if (!runs) {
      archive = null;
      pendingRun = null;
    }
  }

  function dayOf(at) {
    if (!at) return "";
    const date = new Date(at * 1000);
    return [date.getFullYear(), date.getMonth() + 1, date.getDate()].map(n => String(n).padStart(2, "0")).join("-");
  }

  function runDetails(run, header = summary(run, true), id = run.run_id) {
    const reports = run.reports || {};
    const total = (reports.sent_count || 0) + (reports.failed_count || 0);
    const facts = [
      run.at && ["Завершение", formatDate(run.at)],
      run.duration != null && ["Длительность", run.duration + " с"],
      total && ["Отчёты Telegram", (reports.sent_count || 0) + " из " + total],
    ].filter(Boolean).map(([label, value]) => '<span>' + label + ' <b>' + escapeHtml(value) + '</b></span>');
    const steps = (run.steps || []).map(step => {
      const time = step.at ? new Date(step.at * 1000).toLocaleTimeString("ru-RU") : "";
      return '<li' + (step.interrupted ? ' class="result-warn"' : '') +
        '><time>' + escapeHtml(time) + '</time><span>' + escapeHtml(stepText(step)) + '</span><span>' +
        (step.elapsed_ms == null ? "" : escapeHtml(step.elapsed_ms + " мс")) + '</span></li>';
    });
    const targets = (run.targets || []).map(t => '<div class="run-target"><strong>' + escapeHtml(t.name) +
      '</strong><span>' + escapeHtml(t.label) + '</span></div>');
    return '<details class="run-entry" data-run="' + escapeHtml(id || "") + '"><summary>' +
      header + '</summary><div class="run-body">' +
      (facts.length ? '<div class="run-facts">' + facts.join("") + '</div>' : "") +
      (run.reason && !run.targets?.some(target => target.label === run.reason)
        ? '<p>' + escapeHtml(run.reason) + '</p>' : "") +
      (targets.length ? '<section><h4>Адресаты</h4>' + targets.join("") + '</section>' : '') +
      (steps.length ? '<section><h4>Этапы запуска</h4><ol class="run-steps" aria-label="Этапы запуска">' +
        steps.join("") + '</ol></section>' : '') +
      '</div></details>';
  }

  function showStats(selector, rows, groups) {
    const metrics = [["Всего", "info", rows.length], ...groups.map(([name, tone, match]) =>
      [name, tone, rows.filter(match).length])];
    updateMarkup($(selector), rows.length ? metrics.map(([name, tone, value]) =>
      '<span>' + name + ' <b class="result-' + (value ? tone : "skip") + '">' + value + '</b></span>').join("") : "");
  }

  function matchesRun(run, filter) {
    if (filter === "check") return run.check;
    if (filter === "problem") return Boolean(run.outcome.warning) ||
      ["unknown", "partial", "failed", "rejected"].includes(run.outcome.code);
    return !run.check && run.outcome.code === filter;
  }

  function renderArchive() {
    const filter = $("#runs-filter").value;
    const date = $("#runs-date");
    const day = date.value;
    date.classList.toggle("empty", !day && !date.validity.badInput);
    const target = $("#runs-target").value.trim().toLocaleLowerCase();
    $("#runs-reset").hidden = !filter && !day && !target;
    if (!archive) return;
    const runs = archive.runs.filter(run => {
      if (day && dayOf(run.at) !== day) return false;
      if (target && !recipients(run).some(name => name.toLocaleLowerCase().includes(target))) return false;
      return !filter || matchesRun(run, filter);
    });
    showStats("#runs-stats", runs, [
      ["Приняты", "ok", run => matchesRun(run, "accepted")],
      ["Пропущены", "skip", run => matchesRun(run, "skipped")],
      ["К проверке", "warn", run => matchesRun(run, "problem")],
    ]);
    const text = [runs.length !== archive.runs.length && "Найдено " + runs.length + " из " + archive.runs.length,
      archive.limited && "Показана последняя часть истории", archive.runs.length && archive.notice].filter(Boolean).join(" · ");
    $("#runs-info").textContent = text;
    const list = $("#run-list");
    let html = runs.map(run => runDetails(run)).join("");
    if (!html) html = archive.runs.length ? journal.noMatches() : archive.notice
      ? journal.emptyState("История доступна не полностью", archive.notice, "warning")
      : journal.emptyState("Нет записей о завершённых запусках", "Здесь появится результат первого запуска профиля.");
    journal.renderRows(list, html, target);
  }

  function resetFilters() {
    for (const id of ["#runs-date", "#runs-filter", "#runs-target"]) $(id).value = "";
    renderArchive();
  }

  async function loadArchive(request) {
    const key = state.logProfile || state.launchProfileKey;
    const select = $("#runs-profile");
    // A profile selected in another journal tab must not inherit the previous
    // recipient search, just like a change in this tab's selector.
    if (select.value && select.value !== key) {
      archive = null;
      resetFilters();
    }
    const profiles = state.diagnostics?.profiles?.items || [];
    const valid = selectProfile(select, profiles, key);
    const info = $("#runs-info");
    const clear = () => {
      archive = null;
      updateMarkup($("#runs-stats"), "");
      journal.renderRows($("#run-list"), "");
    };
    if (!valid || archive?.profile_key !== key) {
      journal.clearIssue();
      clear();
    }
    if (!valid) {
      info.textContent = "";
      journal.renderRows($("#run-list"), journal.emptyState("Выберите доступный профиль", "История хранится отдельно для каждого профиля."));
      return;
    }
    if (!archive) info.textContent = "Загружаем историю…";
    try {
      const result = await fetchRuns(key);
      if (request !== state.logRequest || $("#run-archive").hidden) return;
      archive = result;
      renderArchive();
      journal.readSucceeded(archive);
      if (pendingRun?.key === key) {
        const row = [...$("#run-list").children].find(el => el.dataset.run === pendingRun.id);
        pendingRun = null;
        if (row) {
          row.open = true;
          row.querySelector("summary").focus({preventScroll: true});
          row.scrollIntoView({block: "nearest"});
        } else toast("Этот запуск уже не входит в доступную историю.");
      }
    } catch (error) {
      if (request !== state.logRequest || $("#run-archive").hidden || journal.readFailed(error, archive)) return;
      clear();
      info.textContent = "";
      journal.renderRows($("#run-list"), journal.emptyState("Не удалось открыть историю", error.message, "warning"));
    }
  }

  function bind() {
    function openHistory(id) {
      pendingRun = id ? {key: state.launchProfileKey, id} : null;
      activateView("logs", "runs");
    }
    $("#home-all-runs").onclick = () => openHistory();
    $("#home-last-result").onclick = event => openHistory(event.currentTarget.dataset.run);
    $("#home-earlier").onclick = event => {
      const button = event.target.closest("button[data-run]");
      if (button) openHistory(button.dataset.run);
    };
    $("#availability-open").onclick = () => $("#home-targets").click();
    for (const tab of $$(".activity-tabs [aria-controls]")) {
      tab.onclick = () => {
        pendingRun = null;
        if (tab.getAttribute("aria-pressed") === "true") return;
        selectTab(tab.id === "tab-runs", tab.id === "tab-feed");
        loadLogs({resumeTab: true});
      };
    }
    $("#runs-profile").onchange = event => {
      pendingRun = null;
      state.logProfile = event.target.value;
      archive = null;
      resetFilters();
      loadLogs();
    };
    // A late response to the home shortcut must not move focus out of a filter.
    for (const type of ["focusin", "input"]) {
      $(".run-filters").addEventListener(type, () => { pendingRun = null; });
    }
    for (const id of ["#runs-date", "#runs-filter", "#runs-target"]) $(id).oninput = renderArchive;
    $("#runs-reset").onclick = () => {
      resetFilters();
      $("#runs-target").focus({preventScroll: true});
    };
  }
  return {bind, runLabel, resultKind, runDetails, stepText, dayOf, showStats, clearHome, showHome, loadArchive, selectTab, resetFilters};
})();
