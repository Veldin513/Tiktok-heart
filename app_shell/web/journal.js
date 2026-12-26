"use strict";

const journal = (() => {
  let subscription = null;
  let page = null;
  let names = new Map();

  function emptyState(title, detail = "", kind = "empty") {
    const icon = {
      empty: "M3 13l3-9h12l3 9v7H3zM3 13h5l2 3h4l2-3h5",
      search: "M17 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0Zm-2 5 6 6",
      warning: "M12 3 2 20h20ZM12 9v5m0 3h.01",
    }[kind];
    return '<span class="journal-empty" data-kind="' + kind + '" role="status">' +
      '<svg class="section-icon" viewBox="0 0 24 24" aria-hidden="true"><path d="' + icon + '"/></svg>' +
      '<strong>' + escapeHtml(title) + '</strong>' + (detail ? '<span>' + escapeHtml(detail) + '</span>' : "") + '</span>';
  }

  function noMatches() {
    return emptyState("Совпадений нет", "Измените запрос или сбросьте фильтры.", "search");
  }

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
    if (!data.revision || !state.autoRefresh || document.hidden || eventViewPaused()) return;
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
    const status = run ? activity.resultKind(run) : ({error: "bad", success: "ok", warning: "warn"})[entry.kind] || "info";
    const details = run ? [run.reason, ...(run.targets || []).flatMap(t => [t.name, t.label]),
      ...(run.steps || []).map(activity.stepText)] : [];
    const search = [profile, source, title, ...details].join(" ").toLowerCase();
    return {entry, profile, source, title, status, search, details};
  }

  function row({entry, profile, source, title, status, details}, query) {
    const run = entry.run;
    const time = entry.at ? new Date(entry.at * 1000).toLocaleTimeString("ru-RU") : "—";
    const meta = [source, profile, entry.count > 1 && "× " + entry.count].filter(Boolean).join(" · ");
    const match = query && ![meta, title].some(text => text?.toLowerCase().includes(query)) &&
      details.find(text => text?.toLowerCase().includes(query));
    const note = match || (run?.reason !== title && run?.reason);
    const body = '<time>' + time + '</time><span class="feed-icon result-' + escapeHtml(status) +
      '" aria-hidden="true"></span><span class="feed-text"><small>' + escapeHtml(meta) + '</small>' +
      '<span class="feed-title">' +
      escapeHtml(title) + '</span>' + (note ? '<small>' + escapeHtml(note) + '</small>' : '') + '</span>';
    if (!run) return '<div class="feed-row" data-at="' + escapeHtml(entry.at || "") + '">' + body + '</div>';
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
    activity.showStats("#feed-stats", matches, [
      ["Успешные", "ok", item => item.status === "ok"],
      ["Замечания", "warn", item => item.status === "warn"],
      ["Ошибки", "bad", item => item.status === "bad"],
    ]);
    const hints = [page.limited ? "Показаны последние события" : "",
      page.unavailable && page.items.length ? "Не все источники доступны" : "",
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
      html += row(item, query);
    }
    if (!html) html = page.items.length ? noMatches() : page.unavailable
      ? emptyState("Не все источники доступны", "Обновите ленту позже.", "warning")
      : emptyState("Пока нет записей", "Здесь появятся запуски и действия приложения.");
    renderRows($("#feed-list"), html, query);
  }

  function readingRow(list, focused) {
    if (!window.scrollY) return;
    if (focused) {
      const top = focused.getBoundingClientRect().top;
      if (top >= 0 && top < innerHeight) return focused;
    }
    // Wheel scrolling leaves focus elsewhere. Follow the row at the centre, not the first new item.
    const box = list.getBoundingClientRect();
    if (box.top >= 0) return;
    const row = document.elementFromPoint(box.left + box.width / 2, innerHeight / 2)?.closest(".run-entry, .feed-row");
    if (list.contains(row)) return row;
  }

  function renderRows(list, html, query = "") {
    let anchor, top, focus;
    if (list._markup !== html) {
      const opened = new Set([...list.querySelectorAll("details[open]")].map(el => el.dataset.run).filter(Boolean));
      const focused = list.contains(document.activeElement) && document.activeElement.closest("details");
      const reading = html && query === list._query && readingRow(list, focused);
      if (reading) top = reading.getBoundingClientRect().top;
      updateMarkup(list, html);
      for (const record of list.children) {
        if (opened.has(record.dataset.run)) record.open = true;
        if (focused && record.dataset.run && focused.dataset.run === record.dataset.run) focus = record.querySelector("summary");
        if (reading && (record.dataset.run ? record.dataset.run === reading.dataset.run :
          record.dataset.at && record.dataset.at === reading.dataset.at && record.textContent === reading.textContent)) anchor = record;
      }
      list._query = "";
    }
    if (query !== list._query) {
      const fields = list.id === "run-list" ? "summary small, .run-target strong" : ".feed-text > *, .run-body p, .run-target > *";
      highlightMatches(list.querySelectorAll(fields + ", .run-steps li > span:first-of-type"), query);
      list._query = query;
    }
    focus?.focus({preventScroll: true});
    if (anchor) window.scrollBy({top: anchor.getBoundingClientRect().top - top, behavior: "instant"});
  }

  function clear() {
    page = null;
    updateMarkup($("#feed-stats"), "");
    renderRows($("#feed-list"), "");
  }

  async function loadFeed(request) {
    const profiles = state.diagnostics?.profiles?.items || [];
    const select = $("#feed-profile");
    // Keep the all-profiles feed global. A scoped feed follows the profile
    // selected on the Runs or Events tab, even for identical run IDs.
    const key = select.value && (state.logProfile || select.value);
    const signature = profileOptionsSignature(profiles);
    const changed = select.dataset.options !== signature || select.value !== key;
    if (changed) {
      names = distinctProfileNames(profiles);
      select.replaceChildren(new Option("Все профили", ""), ...profileOptions(profiles, names));
      if (key && !names.has(key)) select.add(new Option("Профиль недоступен", key));
      select.value = key;
      select.dataset.options = signature;
    }
    if (changed || page?.key !== key) {
      clearIssue();
      clear();
      render();
    }
    const info = $("#feed-info");
    if (key && !names.has(key)) {
      info.textContent = "";
      renderRows($("#feed-list"), emptyState("Выберите доступный профиль", "Можно также открыть ленту всех профилей."));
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
      info.textContent = "";
      renderRows($("#feed-list"), emptyState("Не удалось открыть ленту", error.message, "warning"));
    }
  }

  function bind() {
    // A changed pinned filter should reveal the count and first match. Background reads leave scrolling alone.
    for (const bar of document.querySelectorAll(".feed-filters, .run-filters")) {
      bar.addEventListener("input", () => {
        const panel = bar.parentElement;
        if (panel.getBoundingClientRect().top < parseFloat(getComputedStyle(bar).top)) {
          panel.scrollIntoView({block: "start", behavior: "instant"});
        }
      });
    }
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
    $("#feed-filter").onchange = render;
    $("#feed-search").oninput = render;
    $("#feed-profile").onchange = event => {
      if (event.target.value) state.logProfile = event.target.value;
      loadLogs();
    };
    $("#feed-reset").onclick = () => {
      for (const selector of ["#feed-profile", "#feed-filter", "#feed-search"]) $(selector).value = "";
      $("#feed-search").focus({preventScroll: true});
      // Текст и тип события фильтруются локально. Только смена профиля требует новой ленты.
      if (page?.key === "") render();
      else loadLogs();
    };
  }
  return {bind, loadFeed, watch, stopWatch, clearIssue, readSucceeded, readFailed, emptyState, noMatches, renderRows};
})();
