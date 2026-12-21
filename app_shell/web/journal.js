"use strict";

const journal = (() => {
  let subscription = null;
  let page = null;
  let names = new Map();
  let rendered = "";

  function clearIssue() {
    $("#log-live").hidden = true;
  }

  const lastRead = new WeakMap();

  function readSucceeded(snapshot) {
    lastRead.set(snapshot, new Date().toLocaleTimeString("ru-RU"));
    clearIssue();
  }

  function readFailed(error, snapshot) {
    const keep = Boolean(snapshot) && error instanceof ConnectionError;
    const time = lastRead.get(snapshot);
    const indicator = $("#log-live");
    indicator.querySelector("span").textContent = !keep ? "" :
      time ? "Нет связи. Данные на " + time : "Нет связи. Показаны прежние данные.";
    indicator.hidden = false;
    return keep;
  }

  function stopWatch() {
    if (subscription) clearIssue();
    subscription?.abort();
    subscription = null;
  }

  async function watch(request, data) {
    if (!state.autoRefresh || document.hidden) return;
    const controller = new AbortController();
    subscription = controller;
    const params = new URLSearchParams({name: data.name, revision: data.revision});
    if (data.profile_key) params.set("profile_key", data.profile_key);
    const current = () => subscription === controller && request === state.logRequest;
    try {
      while (current()) {
        const started = Date.now();
        const result = await api("/api/log-watch?" + params, {timeoutMs: 40000, signal: controller.signal});
        if (!current() || !result?.supported) break;
        if (result.changed) {
          // Coalesce bursts, including several lines produced by the same step.
          await new Promise(resolve => setTimeout(resolve, 220));
          if (current()) loadLogs();
          return;
        }
        if (Date.now() - started < 1000) break;
      }
    } catch (error) {
      if (!current()) return;
      if (error.status === 401 || error.status === 403) {
        subscription = null;
        eventReadFailed(error);
        return;
      }
      // The next regular UI refresh will try again.
      $("#log-live span").textContent = "Обновление с задержкой";
      $("#log-live").hidden = false;
    }
  }

  function topic(entry) {
    if (["worker_scheduler", "worker_queue"].includes(entry.source)) return "tasks";
    if (["launcher_log", "installation"].includes(entry.source)) return "app";
    return entry.source === "log" ? "runs" : entry.source;
  }

  function describe(entry) {
    const run = entry.run;
    const profile = names.get(entry.profile_key) || entry.profile_key || "";
    const source = run ? (run.check ? "Проверка" : "Запуск") :
      Array.from($("#log-source").options).find(o => o.value === entry.source)?.text || "Приложение";
    const title = run ? activity.runLabel(run) : entry.message;
    const status = run?.outcome.kind || ({error: "bad", success: "ok", warning: "warn"})[entry.kind] || "info";
    const details = run ? [run.reason, ...(run.targets || []).flatMap(t => [t.name, t.label]),
      ...(run.steps || []).map(s => s.label)] : [];
    const search = [profile, source, title, ...details].join(" ").toLowerCase();
    return {entry, profile, source, title, status, search};
  }

  function row({entry, profile, source, title, status}) {
    const run = entry.run;
    const time = entry.at ? new Date(entry.at * 1000).toLocaleTimeString("ru-RU") : "—";
    const meta = [source, profile, entry.count > 1 && "× " + entry.count].filter(Boolean).join(" · ");
    const note = run?.reason && run.reason !== title ? run.reason : "";
    const body = '<time>' + time + '</time><span class="feed-dot result-' + escapeHtml(status) +
      '" aria-hidden="true"></span><span class="feed-text"><small>' + escapeHtml(meta) + '</small>' +
      '<span class="feed-title' + (run || status === "bad" ? ' result-' + escapeHtml(status) : '') + '">' +
      escapeHtml(title) + '</span>' + (note ? '<small>' + escapeHtml(note) + '</small>' : '') + '</span>';
    if (!run) return '<div class="feed-row">' + body + '</div>';
    const id = run.run_id && JSON.stringify([entry.profile_key, run.run_id]);
    return activity.runDetails(run, body, id);
  }

  function render() {
    const filter = $("#feed-filter").value;
    const query = $("#feed-search").value.trim().toLowerCase();
    $("#feed-reset").hidden = !query && !filter && !$("#feed-profile").value;
    if (!page) return;
    const matches = page.items.filter(item => (!filter || (filter === "problem"
      ? ["bad", "warn"].includes(item.status) : topic(item.entry) === filter)) && item.search.includes(query));
    const hints = [page.limited ? "Показаны последние события" : "",
      page.unavailable ? "Не все источники доступны" : "",
      (filter || query) && "Найдено " + matches.length + " из " + page.items.length].filter(Boolean);
    $("#feed-info").textContent = hints.join(" · ");
    const today = activity.dayOf(Date.now() / 1000);
    let previous;
    let html = "";
    for (const item of matches) {
      const at = item.entry.at;
      const day = activity.dayOf(at);
      if (day !== previous) {
        const caption = !day ? "Без даты" : day === today ? "Сегодня" :
          new Date(at * 1000).toLocaleDateString("ru-RU", {day: "numeric", month: "long", year: "numeric"});
        html += '<h3 class="feed-day">' + escapeHtml(caption) + '</h3>';
        previous = day;
      }
      html += row(item);
    }
    if (!html) html = '<p class="hint">' + (page.items.length ? "Совпадений нет." :
      "Пока нет записей. Здесь появятся запуски и действия приложения.") + '</p>';
    if (html === rendered) return;
    const list = $("#feed-list");
    const opened = new Set([...list.querySelectorAll("details[open]")].map(el => el.dataset.run).filter(Boolean));
    const focused = document.activeElement?.closest("#feed-list details")?.dataset.run;
    list.innerHTML = rendered = html;
    for (const record of list.querySelectorAll("details")) {
      if (opened.has(record.dataset.run)) record.open = true;
      if (focused && focused === record.dataset.run) record.querySelector("summary").focus({preventScroll: true});
    }
  }

  function clear() {
    page = null;
    rendered = "";
    $("#feed-list").replaceChildren();
  }

  async function loadFeed(request) {
    const profiles = state.diagnostics?.profiles?.items || [];
    const select = $("#feed-profile");
    // Keep the all-profiles feed global. A scoped feed follows the profile
    // selected on the Runs or Events tab, even for identical run IDs.
    const key = select.value && (state.logProfile || select.value);
    const signature = JSON.stringify(profiles.map(p => [p.key, p.label]));
    if (select.dataset.options !== signature || select.value !== key) {
      names = distinctProfileNames(profiles);
      select.replaceChildren(new Option("Все профили", ""), ...profileOptions(profiles));
      if (key && !names.has(key)) select.add(new Option("Профиль недоступен", key));
      select.value = key;
      select.dataset.options = signature;
      clear();
    }
    if (page?.key !== key) {
      clearIssue();
      clear();
    }
    const info = $("#feed-info");
    if (key && !names.has(key)) {
      info.textContent = "Выберите доступный профиль.";
      return;
    }
    if (!page) info.textContent = "Загружаем события…";
    try {
      const data = await api("/api/journal-feed?" + new URLSearchParams({profile_key: key}));
      if (request !== state.logRequest) return;
      if (key && data.entries.some(entry => entry.profile_key !== key)) throw new Error("Профиль ленты изменился.");
      page = {...data, key, items: data.entries.map(describe)};
      render();
      readSucceeded(page);
    } catch (error) {
      if (request !== state.logRequest || readFailed(error, page)) return;
      clear();
      info.textContent = "Не удалось открыть ленту. " + error.message;
    }
  }

  function bind() {
    $("#journal-retry").onclick = async event => {
      const button = event.currentTarget;
      const focused = document.activeElement === button;
      const tab = $(".activity-tabs [aria-pressed=true]");
      button.disabled = true;
      try { await loadLogs(); }
      finally {
        button.disabled = false;
        // On a fast reply Chromium can still have focus on the hidden button.
        const active = document.activeElement;
        if (focused && (active === document.body || active === button) &&
            state.activeView === "logs" && tab?.getAttribute("aria-pressed") === "true") {
          if ($("#log-live").hidden) tab.focus();
          else button.focus({preventScroll: true});
        }
      }
    };
    $("#tab-feed").onclick = () => { activity.selectTab(false, true); loadLogs(); };
    $("#feed-filter").onchange = render;
    $("#feed-search").oninput = render;
    $("#feed-profile").onchange = event => {
      if (event.target.value) state.logProfile = event.target.value;
      loadLogs();
    };
    $("#feed-reset").onclick = () => {
      for (const selector of ["#feed-profile", "#feed-filter", "#feed-search"]) $(selector).value = "";
      loadLogs();
    };
  }
  return {bind, loadFeed, watch, stopWatch, clearIssue, readSucceeded, readFailed};
})();
