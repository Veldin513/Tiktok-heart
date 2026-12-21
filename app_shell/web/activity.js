"use strict";

const activity = (() => {
  let homeRevision = "";
  let homeRequest = 0;
  let archive = null;
  let rendered = "";
  let runsMode = false;
  let pendingRun = null;

  function formatTime(at, date = true) {
    if (!at) return "Время неизвестно";
    const value = new Date(at * 1000);
    const time = value.toLocaleTimeString("ru-RU", {hour: "2-digit", minute: "2-digit"});
    if (!date) return time;
    const year = value.getFullYear() === new Date().getFullYear() ? undefined : "numeric";
    const day = value.toLocaleDateString("ru-RU", {day: "numeric", month: "short", year});
    return day + " · " + time;
  }

  function runLabel(run) {
    const view = run.outcome;
    if (run.check) return ["failed", "stopped", "unknown", "rejected"].includes(view.code)
      ? view.label : "Проверка без отправки";
    if (view.code === "accepted" && view.confirmed_count > 1) return "TikTok принял все сообщения";
    if (view.code === "skipped") return "Пропущено";
    return view.label;
  }

  function summary(run) {
    const view = run.outcome;
    const count = run.total && !run.check ? view.confirmed_count + " из " + run.total : "";
    return '<time>' + escapeHtml(formatTime(run.at)) + '</time><strong class="result-' + escapeHtml(view.kind) + '">' +
      escapeHtml(runLabel(run)) + '</strong><span class="run-count">' + count + '</span>';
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
    $("#home-earlier").replaceChildren();
    $("#home-earlier").hidden = true;
    $(".home-availability").hidden = true;
    $("#availability-list").replaceChildren();
  }

  function renderRecipients(queue) {
    const items = (queue?.recipients || []).slice();
    $(".home-availability").hidden = !items.length;
    const order = item => item.unconfirmed ? -1 : item.ready ? 0 : item.next_send_at || Infinity;
    items.sort((a, b) => order(a) - order(b));
    $("#availability-open").textContent = items.length > 3 ? "Все (" + items.length + ")" : "Открыть";
    const visible = items.slice(0, 3);
    const next = items.find(item => !item.ready && !item.unconfirmed && item.next_send_at);
    if (next && !visible.includes(next)) visible[2] = next;
    const html = visible.map(item => {
      const label = item.unconfirmed ? "Проверьте чат" : item.ready ? "Без паузы"
        : item.next_send_at ? formatTime(item.next_send_at) : "Нет данных";
      const tone = item.unconfirmed ? "warn" : item.ready ? "ok" : "info";
      return '<div class="availability-row"><span title="' + escapeHtml(item.name) + '">' + escapeHtml(item.name) +
        '</span><strong class="result-' + tone + '">' + label + '</strong></div>';
    }).join("");
    const list = $("#availability-list");
    if (list.innerHTML !== html) list.innerHTML = html;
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
    linkLatest();
    const request = ++homeRequest;
    const box = $("#home-earlier");
    box.hidden = true;
    box.replaceChildren();
    if (!data.history_revision || data.history_revision === "empty") return;
    try {
      const result = await fetchRuns(key);
      if (request !== homeRequest || key !== state.launchProfileKey) return;
      if (current.run_id && result.runs.some(run => run.run_id === current.run_id)) linkLatest(current.run_id);
      const previous = result.runs.filter(run => current.run_id && run.run_id
        ? run.run_id !== current.run_id : !current.completed_at || run.at !== current.completed_at);
      const html = previous.slice(0, 3).map(run => run.run_id
        ? '<button type="button" class="prior-run" data-run="' + escapeHtml(run.run_id) +
          '" title="Открыть подробности в журнале">' + summary(run) + '</button>'
        : '<div class="prior-run">' + summary(run) + '</div>').join("");
      box.innerHTML = html + (result.notice ? '<p class="hint">' + escapeHtml(result.notice) + '</p>' : "");
      box.hidden = !box.childElementCount;
      if (result.notice && !result.runs.length) homeRevision = "";
    } catch {
      if (request !== homeRequest) return;
      homeRevision = "";
      box.textContent = "Не удалось загрузить историю.";
      box.hidden = false;
    }
  }

  function selectTab(runs, feed = false) {
    runsMode = runs;
    journal.stopWatch();
    journal.clearIssue();
    for (const [tab, panel, selected] of [
      ["feed", "journal-feed", feed], ["runs", "run-archive", runs], ["events", "log-events", !runs && !feed]
    ]) {
      $("#" + panel).hidden = !selected;
      $("#tab-" + tab).setAttribute("aria-pressed", String(selected));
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

  function runDetails(run, header = summary(run), id = run.run_id) {
    const reports = run.reports || {};
    const total = (reports.sent_count || 0) + (reports.failed_count || 0);
    const facts = [run.at && formatDate(run.at), run.duration != null && run.duration + " с",
      total && "Отчёты Telegram · " + (reports.sent_count || 0) + " из " + total].filter(Boolean);
    const steps = (run.steps || []).map(step => {
      const time = step.at ? new Date(step.at * 1000).toLocaleTimeString("ru-RU") : "";
      const note = [step.label, step.target, step.interrupted && "этап прерван"].filter(Boolean).join(" · ");
      return '<li><time>' + escapeHtml(time) + '</time><span' + (step.interrupted ? ' class="result-warn"' : '') +
        '>' + escapeHtml(note) + '</span><span>' +
        (step.elapsed_ms == null ? "" : escapeHtml(step.elapsed_ms + " мс")) + '</span></li>';
    });
    return '<details class="run-entry" data-run="' + escapeHtml(id || "") + '"><summary>' +
      header + '</summary><div class="run-body">' +
      '<div class="hint">' + escapeHtml(facts.join(" · ")) + '</div>' +
      (run.reason && !run.targets?.some(target => target.label === run.reason)
        ? '<p>' + escapeHtml(run.reason) + '</p>' : "") +
      (run.targets || []).map(t => '<div class="run-target"><strong>' + escapeHtml(t.name) +
        '</strong><span>' + escapeHtml(t.label) + '</span></div>').join("") +
      (steps.length ? '<ol class="run-steps" aria-label="Этапы запуска">' + steps.join("") + '</ol>' : '') +
      '</div></details>';
  }

  function renderArchive() {
    const filter = $("#runs-filter").value;
    const day = $("#runs-date").value;
    const target = $("#runs-target").value.trim().toLocaleLowerCase();
    $("#runs-reset").hidden = !filter && !day && !target;
    if (!archive) return;
    const runs = archive.runs.filter(run => {
      if (day && dayOf(run.at) !== day) return false;
      if (target && !run.targets?.some(t => t.name.toLocaleLowerCase().includes(target))) return false;
      if (!filter) return true;
      if (filter === "check") return run.check;
      if (filter === "problem") return Boolean(run.outcome.warning) || ["unknown","partial","failed","rejected"].includes(run.outcome.code);
      return !run.check && run.outcome.code === filter;
    });
    const text = ["Запусков: " + runs.length + " из " + archive.runs.length,
      archive.limited && "Показана последняя часть истории", archive.notice].filter(Boolean).join(" · ");
    $("#runs-info").textContent = text;
    const list = $("#run-list");
    const html = runs.map(run => runDetails(run)).join("") || '<p class="hint">' +
      (archive.runs.length ? "Совпадений нет." : "Нет записей о завершённых запусках.") + '</p>';
    if (rendered !== html) {
      const opened = new Set([...list.querySelectorAll("details[open]")].map(el => el.dataset.run).filter(Boolean));
      const focused = document.activeElement?.closest("#run-list details")?.dataset.run;
      list.innerHTML = html;
      rendered = html;
      for (const entry of list.children) {
        if (opened.has(entry.dataset.run)) entry.open = true;
        if (focused && entry.dataset.run === focused) entry.querySelector("summary").focus({preventScroll: true});
      }
    }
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
    const valid = profiles.some(p => p.key === key);
    const signature = JSON.stringify(profiles.map(p => [p.key, p.label]));
    if (select.dataset.options !== signature || !valid) {
      select.replaceChildren(...profileOptions(profiles));
      select.dataset.options = signature;
      if (!valid) {
        const placeholder = new Option("Выберите профиль", "");
        placeholder.disabled = true;
        select.prepend(placeholder);
      }
    }
    select.value = valid ? key : "";
    const info = $("#runs-info");
    const clear = () => {
      archive = null;
      $("#run-list").replaceChildren();
      rendered = "";
    };
    if (!valid || archive?.profile_key !== key) {
      journal.clearIssue();
      clear();
    }
    if (!valid) { info.textContent = "Выберите доступный профиль."; return; }
    if (!archive) info.textContent = "Загружаем историю…";
    try {
      const result = await fetchRuns(key);
      if (request !== state.logRequest || !runsMode) return;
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
      if (request !== state.logRequest || !runsMode || journal.readFailed(error, archive)) return;
      clear();
      info.textContent = "Не удалось открыть историю. " + error.message;
    }
  }

  function bind() {
    function openHistory(id) {
      pendingRun = id ? {key: state.launchProfileKey, id} : null;
      if (state.uiMode === "simple") applyUiMode("advanced");
      activateView("logs", "runs");
    }
    $("#home-all-runs").onclick = () => openHistory();
    $("#home-last-result").onclick = event => openHistory(event.currentTarget.dataset.run);
    $("#home-earlier").onclick = event => {
      const button = event.target.closest("button[data-run]");
      if (button) openHistory(button.dataset.run);
    };
    $("#availability-open").onclick = () => $("#home-targets").click();
    $("#tab-runs").onclick = () => { selectTab(true); loadLogs(); };
    $("#tab-events").onclick = () => { selectTab(false); loadLogs(); };
    $("#runs-profile").onchange = event => {
      pendingRun = null;
      state.logProfile = event.target.value;
      archive = null;
      resetFilters();
      loadLogs();
    };
    for (const id of ["#runs-date", "#runs-filter", "#runs-target"]) $(id).oninput = renderArchive;
    $("#runs-reset").onclick = resetFilters;
  }
  return {bind, runLabel, runDetails, dayOf, clearHome, showHome, loadArchive, selectTab, resetFilters, showingRuns: () => runsMode};
})();
