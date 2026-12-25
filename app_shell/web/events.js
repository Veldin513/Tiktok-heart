"use strict";

let eventPage = null;
let eventSnapshot = null;
let switchedPosition = null;
const rawSources = new Set();

function updateJumpButton() {
  const box = $("#logs");
  const bottom = state.logSource === "worker_stdout";
  const distance = bottom ? box.scrollHeight - box.clientHeight - box.scrollTop : box.scrollTop;
  const jump = $("#log-jump");
  const history = eventScroll.browsing();
  jump.hidden = !eventPage || (!history && distance < 50);
  if (!jump.hidden) jump.textContent = history ? "К последним" : bottom ? "Вниз" : "Наверх";
}

function setRawMode(raw, mirrors = false) {
  const button = $("#log-raw");
  button.setAttribute("aria-pressed", String(raw));
  button.textContent = mirrors && state.logSource === "worker_stdout"
    ? (raw ? "Скрыть копии" : "Показать копии")
    : (raw ? "К таблице" : "Исходный текст");
}

function readingEventHistory() {
  return !$("#log-events").hidden && (eventViewPaused() || eventScroll.browsing());
}

function eventViewPaused() {
  return !$("#log-events").hidden && $("#log-pause").getAttribute("aria-pressed") === "true";
}

function updateEventMode() {
  const button = $("#log-pause");
  const paused = eventViewPaused();
  const older = eventScroll.browsing();
  const mode = $("#event-mode");
  const on = !older && !paused && state.autoRefresh;
  button.disabled = older || !state.autoRefresh;
  button.setAttribute("aria-label", paused ? "Продолжить просмотр" : "Приостановить просмотр");
  button.title = older ? "Вы читаете историю журнала" : !state.autoRefresh ? "Автообновление выключено" :
    paused ? "Показать свежие записи" : "Приостановить просмотр. Запись продолжится";
  button.querySelector("span").textContent = paused ? "Продолжить" : "Пауза";
  mode.dataset.mode = on ? "live" : paused ? "paused" : "manual";
  mode.textContent = older ? "Архив" : !state.autoRefresh ? "Вручную" : paused ? "Просмотр на паузе" :
    state.logSource === "worker_stdout" ? "Новые снизу" : "Новые сверху";
  mode.title = on ? "Автообновление включено" : button.title;
}

function updateEventCount() {
  if (!eventPage) return;
  const {count, total, copies, modified} = eventPage;
  updateJumpButton();
  const grouped = Number($("#logs").dataset.grouped) || 0;
  $("#logs-meta").textContent = [
    "Показано " + (count - grouped) + " из " + total + (eventPage.partial ? " загруженных" : ""),
    grouped && "Повторов свёрнуто " + grouped,
    copies && "Скрыто копий из сводки " + copies,
    modified && total && "Запись в файл " + formatDate(modified),
  ].filter(Boolean).join("  ·  ");
}

function preferredWorkerLog() {
  return readPreference("worker-log") === "worker_stdout" ? "worker_stdout" : "log";
}

function chooseLogSource(name) {
  state.logSource = name;
  if (name === "worker_stdout" || name === "log") savePreference("worker-log", name);
}

function showLogMessage(markup) {
  eventSnapshot = null;
  eventPage = null;
  $("#log-jump").hidden = true;
  $("#event-notice").hidden = true;
  $("#log-raw").hidden = true;
  $("#log-problems").hidden = true;
  $("#log-copy").disabled = true;
  $("#logs").dataset.grouped = "0";
  updateMarkup($("#logs"), markup);
  $("#logs").classList.add("log-empty");
  eventScroll.clear();
  state.currentLogPath = "";
  const technical = state.logSource === "worker_stdout";
  $("#log-events h2").textContent = technical ? "Технические подробности" : "События приложения";
  const alternate = $("#log-alternate");
  alternate.hidden = !technical;
  alternate.dataset.source = "log";
  alternate.textContent = "К сводке";
  alternate.classList.remove("has-error");
  updateLogCounts();
  $("[data-open-current-log]").disabled = true;
  $("#log-folder").disabled = true;
  delete $("#log-folder").dataset.openPath;
}

function updateLogCounts(counts = {}) {
  const errors = counts.errors || 0;
  const warnings = counts.warnings || 0;
  const problems = errors + warnings;
  const button = $("#log-problems");
  const success = $("#log-success");
  const all = $("#log-filter").value === "all";
  counts = {...counts, problems};
  button.hidden = !problems || !all;
  success.hidden = !counts.success || !all;
  if (!success.hidden) {
    success.querySelector("span").textContent = counts.success;
    success.title = "Показать успешные записи среди загруженных";
  }
  const label = "К проверке. Показать ошибки (" + errors + ") и предупреждения (" + warnings + ")";
  if (button.title !== label) {
    button.setAttribute("aria-label", label);
    button.title = label;
    button.replaceChildren("К проверке");
    for (const [kind, value] of [["errors", errors], ["warnings", warnings]]) {
      if (!value) continue;
      const badge = document.createElement("span");
      badge.className = kind;
      badge.textContent = value;
      button.append(badge);
    }
  }
  for (const option of $("#log-filter").options) {
    option.dataset.caption ??= option.text;
    const count = counts[option.value];
    option.text = option.dataset.caption + (Number.isInteger(count) ? ` (${count})` : "");
  }
}

function updateLastLogShortcut(profiles) {
  const active = state.diagnostics?.worker_queue?.current?.profile;
  const key = active || state.diagnostics?.state?.last_run_profile;
  const profile = profiles.find(p => p.key === key);
  const button = $("#log-latest");
  button.hidden = !profile;
  if (!profile) return;
  button.dataset.profile = key;
  button.textContent = (active ? "Идёт запуск" : "Последний запуск") + " · " + distinctProfileNames(profiles).get(key);
  button.title = "Открыть журнал запуска этого профиля без фильтров";
}

function logEmptyState(data, total, copies) {
  if (copies) return journal.emptyState("Все найденные строки уже есть в сводке",
    "Нажмите «" + $("#log-raw").textContent + "», чтобы увидеть их здесь.");
  if (total) return data.older
    ? journal.emptyState("Совпадений нет в загруженных строках", "Загрузите предыдущие записи или сбросьте фильтры.", "search")
    : journal.noMatches();
  if (data.raw_lines?.length && !rawSources.has(data.name)) return journal.emptyState("В таблице пока нет событий", "Откройте исходный текст.");
  if (data.name === "log" && data.process_error_at) return journal.emptyState("Событий отправки пока нет", "Откройте ошибку для подробностей.", "warning");
  if (data.name === "log" && data.alternate === "worker_stdout") return journal.emptyState("Событий отправки пока нет", "Доступны технические подробности запуска.");
  if (data.truncated) return journal.emptyState("Слишком длинная строка пропущена", "Откройте файл журнала, чтобы прочитать её.", "warning");
  const reason = {
    worker_stdout: "Здесь появятся этапы следующего запуска, длительность и ошибки. Для краткого итога выберите «Сводка отправки».",
    log: "Здесь появятся события после запуска выбранного профиля.",
    auth_debug: "Здесь появятся события входа в TikTok для выбранного профиля.",
    worker_scheduler: "Здесь появится результат запуска по расписанию.",
    worker_queue: "Здесь появятся события очереди.",
    launcher_log: "Здесь появятся запуски приложения и результаты команд управления.",
    telegram_log: "Здесь появятся события после запуска бота.",
    app_shell_perf: "Здесь отображаются только медленные запросы.",
    installation: "Здесь появятся записи программы установки.",
  }[data.name];
  return journal.emptyState(data.exists === false ? "Файл журнала ещё не создан" : "В этом журнале пока нет записей", reason);
}

// Search the loaded window locally. Filtering never reads a
// changing file under a paused view, or sends the search term to the server.
function filterEventPage(keepPosition = false) {
  const page = eventSnapshot;
  if ($("#log-events").hidden || state.activeView !== "logs") return;
  const filter = $("#log-filter").value;
  const search = $("#log-search").value.trim().toLowerCase();
  $("#log-reset").hidden = !search && filter === "all";
  if (!page) return;
  switchedPosition = null;
  const technical = page.name === "worker_stdout" && !rawSources.has(page.name);
  if (!technical && !page.raw_lines && !search && filter === "all" && page.counts) return renderLogsPayload(page, keepPosition);
  const raw = page.raw_lines && rawSources.has(page.name);
  const source = raw ? page.raw_lines : (page.lines || []);
  const counts = {all: 0, errors: 0, warnings: 0, important: 0, success: 0};
  const severity = {error: ["errors", "important"], warning: ["warnings", "important"], success: ["success", "important"]};
  const lines = [];
  for (const [index, original] of source.entries()) {
    const row = technical ? workerEvent(original) : original;
    if (search && !row.text.toLowerCase().includes(search)) continue;
    counts.all++;
    const groups = row.filters ?? (Object.hasOwn(severity, row.kind) ? severity[row.kind] : []);
    for (const group of groups) counts[group]++;
    const problem = row.kind === "error" || row.kind === "warning";
    if (filter === "all" || (filter === "problems" ? problem : groups.includes(filter))) {
      lines.push(raw ? {...row, raw_index: index} : row);
    }
  }
  renderLogsPayload({...page, lines, filter, counts, shown: lines.length, total: source.length}, keepPosition);
}

function renderLogsPayload(data, keepPosition) {
  const source = $("#log-source");
  const options = JSON.stringify(data.options || []);
  if (data.options?.length && source.dataset.options !== options) {
    source.dataset.options = options;
    const groups = ["Профиль", "Общие"].map(label => {
      const group = document.createElement("optgroup");
      group.label = label;
      return group;
    });
    for (const item of data.options) {
      const option = new Option(item.label, item.value);
      option.dataset.profile = String(item.profile);
      groups[item.profile ? 0 : 1].append(option);
    }
    source.replaceChildren(...groups.filter(group => group.children.length));
  }
  const technical = data.name === "worker_stdout";
  source.value = data.name;
  $("#log-events h2").textContent = technical ? "Технические подробности" : "События приложения";
  updateLogCounts(data.counts);
  state.currentLogPath = data.path || "";
  $("[data-open-current-log]").disabled = !data.path || !data.exists;
  $("#log-folder").dataset.openPath = state.currentLogPath;
  $("#log-folder").disabled = !data.path;
  if (document.activeElement !== $("#log-lines")) $("#log-lines").value = data.line_limit || 160;
  const lines = data.lines || [];
  const loaded = eventSnapshot.lines || [];
  const mirrors = technical && loaded.some(line => line.mirrored);
  setRawMode(rawSources.has(data.name), mirrors && !data.raw_lines);
  const summary = $("#log-raw").getAttribute("aria-pressed") !== "true" && !$("#log-search").value.trim();
  const visible = summary && data.name === "worker_stdout" ? lines.filter(line => !line.mirrored) : lines;
  const copies = lines.length - visible.length;
  const count = (data.shown ?? lines.length) - copies;
  const total = data.total ?? lines.length;
  $("#log-raw").hidden = !data.raw_lines && (!loaded.length ||
    (technical && !mirrors && !loaded.some(line => line.converted || /\[\w+\]\s+#[\da-f]{8} · /i.test(line.text))));
  $("#logs").classList.toggle("log-empty", !visible.length);
  if (visible.length) {
    $("#logs")._markup = null;
    $("#logs > .journal-empty")?.remove();
    renderLogLines(visible, technical, keepPosition);
  } else {
    updateMarkup($("#logs"), logEmptyState(data, total, copies));
    $("#logs").dataset.grouped = "0";
  }
  $("#log-copy").disabled = !visible.length;
  $("#logs").setAttribute("aria-label", technical ? "Технические строки, новые внизу" : "События, новые вверху");
  eventPage = {count, total, copies, modified: data.modified_at, partial: data.older || eventScroll.browsing()};
  updateEventCount();
  updateEventMode();
  const notice = $("#event-notice");
  notice.textContent = [
    data.process_error_at && "В технических записях есть ошибка.",
    data.pending && "Часть событий ждёт записи. Повтор при следующем событии.",
    data.reset && "Файл изменился. Открыты последние записи.",
    data.truncated && "Строка длиннее 2 МБ пропущена.",
  ].filter(Boolean).join(" ");
  notice.hidden = !notice.textContent;
  const alternate = $("#log-alternate");
  alternate.hidden = !technical && data.alternate !== "worker_stdout";
  alternate.dataset.source = technical ? "log" : "worker_stdout";
  alternate.textContent = technical ? "К сводке"
    : data.process_error_at ? "Посмотреть ошибку" : "Технические подробности";
  alternate.classList.toggle("has-error", Boolean(data.process_error_at));
  eventScroll.sync();
}

function eventReadFailed(error) {
  if (journal.readFailed(error, eventSnapshot)) return;
  $("#logs-meta").textContent = "";
  showLogMessage(journal.emptyState("Не удалось прочитать журнал", error.message, "warning"));
}

async function loadLogs() {
  if (state.activeView !== "logs") return;
  clearTimeout(state.logSearchTimer);
  journal.stopWatch();
  const request = ++state.logRequest;
  if (!$("#journal-feed").hidden) return journal.loadFeed(request);
  if (activity.showingRuns()) return activity.loadArchive(request);
  const profile = $("#log-profile");
  const source = $("#log-source");
  const profiles = state.diagnostics?.profiles?.items || [];
  const key = state.logProfile || state.launchProfileKey;
  updateLastLogShortcut(profiles);
  updateEventMode();
  const filtering = Boolean($("#log-search").value.trim()) || $("#log-filter").value !== "all";
  $("#log-reset").hidden = !filtering;
  source.value = state.logSource;
  const local = source.selectedOptions[0]?.dataset.profile === "true";
  profile.disabled = !local;
  if (local) {
    if (!selectProfile(profile, profiles, key)) {
      state.logQuery = "";
      journal.clearIssue();
      $("#logs-meta").textContent = "";
      showLogMessage(journal.emptyState("Профиль не выбран", "Для просмотра записей выберите доступный профиль."));
      return;
    }
  } else {
    delete profile.dataset.options;
    profile.replaceChildren(new Option("Общий журнал", ""));
  }
  const params = new URLSearchParams({
    name: state.logSource, filter: "all", include_filters: "1", lines: $("#log-lines").value || "160",
  });
  if (local) params.set("profile_key", key);
  const query = params.toString();
  if (query !== state.logQuery) {
    journal.clearIssue();
    $("#logs-meta").textContent = "Читаем журнал…";
    showLogMessage("");
    state.logQuery = query;
  }
  try {
    const data = await api("/api/logs?" + query);
    if (request !== state.logRequest) return;
    if (data.name !== state.logSource || data.filter !== params.get("filter")) {
      throw new Error("Источник или фильтр изменился. Обновите журнал.");
    }
    if (local && data.profile_key !== key) throw new Error("Не удалось подтвердить профиль журнала.");
    eventScroll.begin(query, data);
    eventSnapshot = data;
    filterEventPage();
    journal.readSucceeded(data);
    if (data.revision && !eventViewPaused()) journal.watch(request, data);
  } catch (error) {
    if (request === state.logRequest) eventReadFailed(error);
  }
}

function resetEventFilters() {
  $("#log-search").value = "";
  $("#log-filter").value = "all";
}

function bindEventViewer() {
  $("#logs").addEventListener("log-grouping-change", () => {
    switchedPosition = null;
    eventScroll.sync();
    updateEventCount();
  });
  eventScroll.bind();
  $("#log-pause").onclick = event => {
    const paused = !eventViewPaused();
    event.currentTarget.setAttribute("aria-pressed", String(paused));
    if (paused) {
      journal.stopWatch();
      if (eventPage) ++state.logRequest;
    } else loadLogs().catch(showError);
    updateEventMode();
  };
  $("#log-copy").onclick = async () => {
    const text = [...$("#logs").children].map(el => el.logItem?.text ?? el.innerText).join("\n");
    if (text) await copyWithNotice(text, "Показанные строки скопированы", "Не удалось скопировать. Выделите текст и нажмите Ctrl+C.");
  };
  for (const button of $$("#log-latest, #log-alternate, #log-reset")) {
    button.addEventListener("click", () => {
      if (button.id === "log-latest") {
        state.logProfile = button.dataset.profile;
        state.logSource = preferredWorkerLog();
      } else if (button.id === "log-alternate") {
        // «К сводке» disappears while the selected source is loading.
        if (button.dataset.source === "log" && button.matches(":focus-visible")) $("#log-source").focus();
        chooseLogSource(button.dataset.source);
      }
      resetEventFilters();
      $("#logs").scrollTop = 0;
      if (button.id === "log-reset") $("#log-search").focus({preventScroll: true});
      if (button.id === "log-reset" && eventSnapshot && (eventSnapshot.raw_lines || eventViewPaused() || eventScroll.browsing())) filterEventPage();
      else loadLogs().catch(showError);
    });
  }
  $("#log-source").addEventListener("change", event => {
    chooseLogSource(event.target.value);
    resetEventFilters();
    loadLogs().catch(showError);
  });
  $("#log-profile").addEventListener("change", event => {
    state.logProfile = event.target.value;
    loadLogs().catch(showError);
  });
  $("#log-filter").addEventListener("change", () => filterEventPage());
  for (const filter of ["problems", "success"]) {
    $("#log-" + filter).onclick = () => {
      $("#log-filter").value = filter;
      filterEventPage();
      $("#log-filter").focus({preventScroll: true});
    };
  }
  $("#log-lines").addEventListener("change", event => {
    event.target.value = Math.max(40, Math.min(900, Math.trunc(Number(event.target.value) || 160)));
    loadLogs().catch(showError);
  });
  $("#log-raw").addEventListener("click", event => {
    if (!eventSnapshot) return;
    clearTimeout(state.logSearchTimer);
    const box = $("#logs");
    const top = box.scrollTop;
    const anchor = firstVisibleLogRow(box, box.children);
    const index = anchor?.logItem?.raw_index;
    const y = anchor?.getBoundingClientRect().top;
    const previous = switchedPosition;
    const raw = event.currentTarget.getAttribute("aria-pressed") !== "true";
    if (raw) rawSources.add(state.logSource);
    else rawSources.delete(state.logSource);
    filterEventPage(true);
    // The other view may be empty, or contain extra start records and different row heights.
    if (previous && previous.after === top) {
      box.scrollTop = previous.before;
    } else if (Number.isInteger(index) && top > 0) {
      let closest;
      let distance = Infinity;
      for (const node of box.children) {
        const delta = Math.abs(node.logItem.raw_index - index);
        if (delta < distance) { closest = node; distance = delta; }
        if (!distance) break;
      }
      if (closest) {
        const row = closest.getBoundingClientRect();
        const zoom = box.currentCSSZoom || 1;
        const edge = box.getBoundingClientRect().top + box.clientTop * zoom;
        // A shorter source row could otherwise land entirely above the viewport.
        box.scrollTop += (row.top - (y + row.height <= edge + 1 ? edge : y)) / zoom;
      }
    }
    switchedPosition = {before: top, after: box.scrollTop};
    eventScroll.sync();
    updateJumpButton();
  });
  $("#log-search").addEventListener("input", () => {
    clearTimeout(state.logSearchTimer);
    state.logSearchTimer = setTimeout(filterEventPage, 80);
  });
}
