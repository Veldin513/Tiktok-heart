const state = {
  diagnostics: null,
  autoRefresh: true,
  autoRefreshIntervalMs: 30000,
  lastRefreshAt: 0,
  theme: (() => {
    try {
      return localStorage.getItem("tiktok-heart-theme") || "light";
    } catch {
      return "light";
    }
  })(),
  refreshInFlight: false,
  refreshQueued: false,
  refreshQueuedFull: false,
  refreshQueuedFresh: false,
  workerWatch: null,
  activeView: "overview",
  // У редактора, разового запуска и диагностики свой выбор профиля.
  // Расписание читает active_profile на сервере. Его меняет действие set_active.
  selectedProfileKey: null,
  launchProfileKey: null,
  diagnosticProfileKey: null,
  diagnosticRequest: 0,
  diagnosticBusy: false,
  diagnosticReport: null,
  diagnosticHistory: [],
  diagnosticHistoryRequest: 0,
  diagnosticHistoryError: "",
  diagnosticHistoryLimit: 5,
  homeReadiness: null,
  homeQueue: null,
  homeDeadlineChecked: null,
  pendingProfileActions: new Map(),
  messageScope: "",
  messageRevision: null,
  messageRequest: 0,
  homeRequest: 0,
  messageLoaded: false,
  messageDirty: false,
  messageOriginal: "",
  currentLogPath: "",
  logRequest: 0,
  logProfile: null,
  logSource: "worker_stdout",
  logNewest: false,
  logQuery: "",
  logPages: [],
  logContext: "",
  logOlder: "",
  logSearchTimer: null,
  selectedBrowserProfile: null,
  browserRequest: 0,
  browserSelection: null,
  dedicatedLoginPending: new Map(),
  loginProfile: null,
  loginInProgress: false,
  scheduleSaveInFlight: false,
  scheduleDirty: false,
  fullDiagnosticsLoaded: false,
  telegramLoaded: false,
  telegramBusy: false,
  telegramRevision: null,
  telegramDirty: false,
  uiMode: (() => {
    try {
      return localStorage.getItem("tiktok-heart-ui-mode") || "simple";
    } catch {
      return "simple";
    }
  })(),
};

const $ = (selector) => document.querySelector(selector);
const $$ = (selector) => Array.from(document.querySelectorAll(selector));

function toast(message) {
  const node = $("#toast");
  if ($("#confirm-dialog")?.open) {
    // Под затемнением уведомление может исчезнуть раньше, чем его увидят.
    node._pendingMessage = message;
    return;
  }
  delete node._pendingMessage;
  node.textContent = message;
  node.classList.add("show");
  clearTimeout(node._timer);
  node._timer = setTimeout(() => node.classList.remove("show"), 3200);
}

async function api(path, options = {}) {
  const method = String(options.method || "GET").toUpperCase();
  const timeoutMs = Number(options.timeoutMs || (method === "GET" ? 20000 : 180000));
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), Math.max(1000, timeoutMs));
  const { timeoutMs: _timeoutMs, headers = {}, signal, ...fetchOptions } = options;
  const requestPath = method === "GET"
    ? `${path}${path.includes("?") ? "&" : "?"}_=${Date.now()}`
    : path;
  try {
    const response = await fetch(requestPath, {
      headers: { "Content-Type": "application/json", ...headers },
      cache: "no-store",
      signal: signal || controller.signal,
      ...fetchOptions,
    });
    const payload = await response.json();
    if (!response.ok || payload.ok === false) {
      throw new Error(payload.error || `HTTP ${response.status}`);
    }
    return payload.data;
  } catch (error) {
    if (error && error.name === "AbortError") {
      throw new Error("Запрос превысил лимит ожидания");
    }
    throw error;
  } finally {
    window.clearTimeout(timer);
  }
}

function text(value, fallback = "--") {
  if (value === null || value === undefined || value === "") return fallback;
  return String(value);
}

function setText(selector, value) {
  const node = $(selector);
  if (!node) return;
  const next = String(value);
  if (node.textContent !== next) {
    node.textContent = next;
    flashChange(node);
  }
}

function setPlainText(selector, value) {
  const node = $(selector);
  if (!node) return;
  const next = String(value);
  if (node.textContent !== next) {
    node.textContent = next;
  }
}

function formatBytes(value) {
  let size = Number(value || 0);
  if (!size) return "--";
  for (const unit of ["B", "KB", "MB", "GB"]) {
    if (size < 1024 || unit === "GB") {
      return unit === "B" ? `${Math.round(size)} B` : `${size.toFixed(1)} ${unit}`;
    }
    size /= 1024;
  }
  return `${size.toFixed(1)} GB`;
}

function backupSummary(count, bytes) {
  const total = Number(count || 0);
  return total > 0 ? `${total} · ${formatBytes(bytes)}` : "нет";
}

function formatDuration(seconds) {
  let left = Math.max(0, Math.round(Number(seconds || 0)));
  if (left <= 0) return "сейчас";
  const hours = Math.floor(left / 3600);
  left -= hours * 3600;
  const minutes = Math.floor(left / 60);
  const secs = left - minutes * 60;
  if (hours > 0) return `${hours} ч ${minutes} мин`;
  if (minutes > 0) return `${minutes} мин ${secs.toString().padStart(2, "0")} с`;
  return `${secs} с`;
}

function compactDateTime(value) {
  const raw = String(value || "").trim();
  const match = raw.match(/^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})/);
  if (!match) return raw;
  return `${match[3]}.${match[2]} ${match[4]}:${match[5]}`;
}

function scheduleNextRunTimestamp(schedule = {}) {
  const direct = Number(schedule.next_run_timestamp);
  if (Number.isFinite(direct) && direct > 0) return direct * 1000;
  const raw = String(schedule.next_run_time || "").trim();
  const match = raw.match(/^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})(?::(\d{2}))?/);
  if (!match) return null;
  const value = new Date(
    Number(match[1]),
    Number(match[2]) - 1,
    Number(match[3]),
    Number(match[4]),
    Number(match[5]),
    Number(match[6] || 0),
  ).getTime();
  return Number.isFinite(value) ? value : null;
}

function scheduleState(schedule = {}) {
  if (schedule.error || schedule.available === false || schedule.state === "unknown" || schedule.installed == null) return "unknown";
  return schedule.installed && schedule.enabled !== false ? "enabled" : "disabled";
}

function scheduleStatusLabel(schedule) {
  return {unknown: "Нет данных", enabled: "Включён", disabled: "Выключен"}[scheduleState(schedule)];
}

function scheduleIsStale(schedule = {}) {
  if (scheduleState(schedule) !== "enabled" || !schedule.every_12_hours) return false;
  if (schedule.next_run_stale) return true;
  const nextRun = scheduleNextRunTimestamp(schedule);
  return nextRun !== null && nextRun < Date.now() - 60000;
}

function scheduleKind(schedule = {}) {
  if (scheduleState(schedule) !== "enabled" || scheduleIsStale(schedule)) return "warn";
  return "ok";
}

function scheduleShortLabel(schedule = {}) {
  if (scheduleState(schedule) !== "enabled") return scheduleStatusLabel(schedule);
  if (scheduleIsStale(schedule)) return "Проверьте время";
  return compactDateTime(schedule.next_run_time) || "Включён";
}

function scheduleMetaLabel(schedule = {}) {
  if (schedule.other_installation) return "Расписание настроено для другой папки";
  if (scheduleState(schedule) === "unknown") return "Состояние задач не удалось прочитать";
  if (!schedule.installed) return "ручной режим";
  if (schedule.enabled === false) return "Задачи Windows отключены";
  if (scheduleIsStale(schedule)) return "Дата в прошлом. Сохраните расписание заново.";
  const trigger = schedule.at_logon ? "при входе в Windows" : schedule.at_startup ? "при запуске Windows" : "без запуска при входе";
  const repeat = schedule.every_12_hours ? "повтор 12 ч" : "без повтора";
  return `${trigger} · ${repeat}`;
}

function setPill(id, label, kind) {
  const node = $(id);
  const previousText = node.textContent;
  const previousClass = node.className;
  node.textContent = label;
  node.title = label;
  node.className = `status-pill ${kind || ""}`.trim();
  if (previousText !== label || previousClass !== node.className) {
    flashChange(node);
  }
}

function healthKind(status) {
  if (status === "critical") return "critical";
  if (status === "warning") return "warning";
  if (status === "ok") return "ok";
  return "info";
}

function badgeKind(status) {
  if (status === "critical" || status === "bad" || status === "error") return "bad";
  if (status === "warning" || status === "warn") return "warn";
  if (status === "ok" || status === "ready") return "ok";
  return "";
}

const pendingEffects = new WeakMap();
function flashChange(node) {
  if (!node) return;
  const pending = pendingEffects.get(node);
  if (pending) {
    window.cancelAnimationFrame(pending.frame);
    window.clearTimeout(pending.timer);
  }
  if (node.classList.contains("changed")) {
    node.classList.remove("changed");
    // Let the browser finish the old animation before a fast profile switch.
    getComputedStyle(node).animationName;
  }
  const effect = {};
  pendingEffects.set(node, effect);
  effect.frame = window.requestAnimationFrame(() => {
    node.classList.add("changed");
    effect.timer = window.setTimeout(() => {
      node.classList.remove("changed");
      pendingEffects.delete(node);
    }, 560);
  });
}

function applyTheme(theme) {
  const nextTheme = theme === "dark" ? "dark" : "light";
  state.theme = nextTheme;
  document.documentElement.dataset.theme = nextTheme;
  const button = $("#theme-toggle");
  if (button) {
    const dark = nextTheme === "dark";
    button.classList.toggle("on", dark);
    button.setAttribute("aria-pressed", String(dark));
    button.setAttribute("title", dark ? "Темная тема включена" : "Светлая тема включена");
    button.setAttribute("aria-label", dark ? "Темная тема включена" : "Светлая тема включена");
  }
  try {
    localStorage.setItem("tiktok-heart-theme", nextTheme);
  } catch {
    // Local storage can be unavailable in restricted webview modes.
  }
}

function isAdvancedView(view) {
  return view === "logs";
}

function applyUiMode(mode) {
  const nextMode = mode === "advanced" ? "advanced" : "simple";
  state.uiMode = nextMode;
  document.documentElement.dataset.uiMode = nextMode;
  const button = $("#mode-toggle");
  if (button) {
    const advanced = nextMode === "advanced";
    button.textContent = advanced ? "Простой режим" : "Расширенный режим";
    button.setAttribute("aria-pressed", String(advanced));
    button.setAttribute("title", advanced ? "Скрыть технические разделы" : "Показать технические разделы");
  }
  try {
    localStorage.setItem("tiktok-heart-ui-mode", nextMode);
  } catch {
    // The app remains usable when local storage is unavailable.
  }
  if (nextMode === "simple" && isAdvancedView(state.activeView)) {
    activateView("overview");
  }
}

function browserAuthStatus(browser = {}) {
  if (browser.manual_login_pending) return { label: "Выполняется вход", kind: "critical", details: "Завершите или отмените вход в TikTok." };
  if (browser.session_import_required || browser.session_validation?.valid === false) return { label: "Нужен вход", kind: "critical", details: "Последняя проверка не подтвердила вход; откройте отдельный Chrome в разделе «Браузер»." };
  if (browser.needs_recovery) return { label: "Профиль не читается", kind: "critical", details: "Windows не может расшифровать данные профиля." };
  if (!browser.default_profile_exists || !browser.cookies_exists) return { label: "Профиль не готов", kind: "warning", details: "Проверьте профиль и перенос входа в разделе «Браузер»." };
  if (browser.session_validation?.valid === true) return { label: "Проверена ранее", kind: "ok", details: `Последняя успешная проверка: ${formatDate(browser.session_validation.checked_at)}. Текущий вход удалённо не проверялся.` };
  return { label: "Вход не проверен", kind: "info", details: "Cookies сохранены; результат проверки входа ещё не записан. Это не означает потерю авторизации." };
}

function pendingHealth() {
  return {
    score: null,
    status: "info",
    label: "Расчёт готовности",
    summary: "Ожидание результата локальной диагностики.",
    issues: [],
    recommendations: [],
  };
}

function renderDiagnostics(diag) {
  state.diagnostics = diag;
  state.fullDiagnosticsLoaded = true;
  renderLiveStatus(diag, { full: true });
  renderHealthSignals((diag.health || {}).signals || []);
  renderRecommendations(diag.health || {});
  renderSelectors(diag);
  loadSelectedBrowserProfile(diag.browser_profile).catch((error) => toast(error.message));
  renderProfiles(diag);
  renderDiagnosticsPanel(diag);
  renderOverviewSummary(diag);
}

function watchDisplayedWorker(diag) {
  const worker = diag.worker_queue?.current || diag.worker;
  const stop = $('[data-action="stop_worker"]');
  const running = Boolean(diag.worker_queue?.current || diag.worker?.running);
  if (stop) stop.hidden = !running;
  if (!running || !worker?.pid) {
    state.workerWatch = null;
    return;
  }
  const id = `${worker.pid}:${worker.started_at ?? ""}`;
  if (state.workerWatch?.id === id) return;
  const watch = {id};
  state.workerWatch = watch;
  // Один запрос ждёт выхода процесса в Windows. Быстрый пропуск тоже завершает ожидание.
  const query = new URLSearchParams({pid: worker.pid, started_at: worker.started_at ?? ""});
  api(`/api/worker-exit?${query}`, {timeoutMs: 2 * 60 * 60 * 1000 + 10000})
    .then(result => {
      if (state.workerWatch !== watch || !result?.changed) return;
      return refresh({fresh: true, silent: true});
    })
    .catch(() => {
      // При потере связи следующий обычный запрос заново проверит состояние.
      if (state.workerWatch === watch) state.workerWatch = null;
    });
}

function renderLiveStatus(diag, options = {}) {
  watchDisplayedWorker(diag);
  renderTelegramControls(diag);
  renderWorkerQueue(diag.worker_queue || {}, Boolean(diag.state?.stop_requested));
  renderProfileRunControls(diag);
  renderProfileLoginShortcut(diag);
  const worker = diag.worker || {};
  const telegram = diag.telegram_bot || {};
  const browser = diag.browser_profile || {};
  const schedule = diag.worker_schedule || {};
  const appState = diag.state || {};
  const run = diag.run || {};
  const queue = diag.queue || {};

  if (options.full) {
    renderHomeReadinessLabel();
  }

  const waitingForSchedule = scheduleKind(schedule) === "ok";
  setPill(
    "#worker-pill",
    worker.running ? "Отправка выполняется" : (waitingForSchedule ? "Ожидаем расписание" : "Отправка не запущена"),
    worker.running || waitingForSchedule ? "ok" : "info",
  );
  setPill(
    "#telegram-pill",
    telegram.running ? "Бот включён" : (diag.telegram_ready ? "Бот выключен" : "Telegram не настроен"),
    telegram.running ? "ok" : "info",
  );
  setPill("#browser-pill", browser.default_profile_exists ? "Профиль Chromium готов" : "Профиль Chromium пуст", browser.default_profile_exists ? "ok" : "warn");
  setPill("#schedule-pill", `Автозапуск · ${scheduleShortLabel(schedule)}`, scheduleKind(schedule));

  $("#dry-run-button").textContent = appState.dry_run ? "DRY RUN" : "LIVE";
  $("#dry-run-button").classList.toggle("danger", Boolean(appState.dry_run));

  setText("#schedule-value", scheduleShortLabel(schedule));
  const scheduleValue = $("#schedule-value");
  const scheduleStale = scheduleIsStale(schedule);
  if (scheduleValue) scheduleValue.title = scheduleState(schedule) !== "enabled" ? "" : scheduleStale
    ? `Просрочено: ${schedule.next_run_time || ""}`
    : (schedule.next_run_time || "");
  setText("#schedule-card-meta", scheduleMetaLabel(schedule));

  $("#run-state").textContent = [
    `Статус   : ${text(run.status, "idle")}`,
    `Профиль  : ${text(appState.active_profile)}`,
    `Адресат  : ${text(run.current_target)}`,
    `Всего    : ${text(run.total_targets, 0)}`,
    `Успешно  : ${text(run.success_count, 0)}`,
    `Пропуск  : ${text(run.skipped_count, 0)}`,
    `Ошибок   : ${text(run.failed_count, 0)}`,
    `Очередь   : ${queue.ready_count || 0} готово / ${queue.cooldown_count || 0} ожидают`,
    `Ближайший : ${queue.next_target ? `${queue.next_target} через ${formatDuration(queue.next_send_in_s)}` : "—"}`,
  ].join("\n");

  renderSchedule(schedule);

  renderRunProgress(run);
  if (options.full || Array.isArray(diag.run_history)) {
    renderRunHistory(diag.run_history || []);
  }
  if (options.full || diag.performance) {
    renderPerformanceSummary(diag.performance || {});
  }
  if (options.full || diag.worker_lifecycle) {
    renderWorkerLifecycle(diag.worker_lifecycle || {});
  }
}

function renderHomeReadinessLabel() {
  // The overview describes its selected profile, never a percentage calculated
  // from another profile, optional services or historical log lines.
  const selected = state.homeReadiness;
  const ready = selected && selected.key === state.launchProfileKey;
  const badge = $("#home-readiness");
  badge.className = "visually-hidden";
  badge.textContent = ready ? selected.label : "Проверяем профиль…";
}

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

function messageStatsFromText(raw) {
  // Match ProjectAdapter._message_pool_stats_from_text (Python splitlines, len and round).
  const lines = String(raw || "").split(/\r\n|[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]/);
  if (lines.at(-1) === "") lines.pop();
  const messages = [];
  let blankLines = 0;
  let commentLines = 0;

  for (const line of lines) {
    const trimmed = line.trim();
    if (!trimmed) {
      blankLines += 1;
      continue;
    }
    if (trimmed.startsWith("#")) {
      commentLines += 1;
      continue;
    }
    messages.push(trimmed);
  }

  const unique = Array.from(new Set(messages));
  const lengths = unique.map((item) => Array.from(item).length);
  const average = lengths.length ? lengths.reduce((total, item) => total + item, 0) / lengths.length : 0;
  const rounded = Math.round(average);
  return {
    exists: true,
    count: unique.length,
    unique_count: unique.length,
    raw_lines: lines.length,
    usable_count: messages.length,
    duplicates: messages.length - unique.length,
    duplicate_count: messages.length - unique.length,
    blank_lines: blankLines,
    comment_lines: commentLines,
    max_length: lengths.reduce((max, value) => Math.max(max, value), 0),
    avg_length: rounded - average === 0.5 && rounded % 2 ? rounded - 1 : rounded,
    sample: unique.slice(0, 8),
  };
}

function renderMessagesStats(stats = {}) {
  const rows = [
    ["Уникальных", stats.unique_count ?? stats.count ?? 0],
    ["Строк", stats.raw_lines ?? 0],
    ["Дублей", stats.duplicates ?? stats.duplicate_count ?? 0],
    ["Пустых", stats.blank_lines ?? 0],
    ["Комментариев", stats.comment_lines ?? 0],
    ["Средняя длина", stats.avg_length ?? 0],
  ];
  const statsBox = $("#message-stats");
  if (statsBox) {
    statsBox.innerHTML = rows.map(([label, value]) => (
      `<div class="stat-card"><div class="stat-value">${escapeHtml(value)}</div><div class="stat-label">${escapeHtml(label)}</div></div>`
    )).join("");
  }

  const sampleBox = $("#message-sample");
  if (!sampleBox) return;
  const sample = Array.isArray(stats.sample) ? stats.sample : [];
  const visible = sample.length ? sample : ["В наборе пока нет сообщений"];
  sampleBox.innerHTML = visible.map((item) => `<div class="list-item">${escapeHtml(item)}</div>`).join("");
}

async function selectMessageScope(scope) {
  const selector = $("#message-scope");
  if (selector.disabled) {
    toast("Дождитесь сохранения текста.");
    return false;
  }
  if (!Array.from(selector.options).some(option => option.value === scope)) {
    toast("Профиль недоступен. Обновите список профилей.");
    return false;
  }
  if (scope !== state.messageScope) {
    if (state.messageDirty && !await confirmAction({title: "Текст не сохранён", message: "Перейти к другому профилю и убрать несохранённые изменения?", confirmLabel: "Перейти"})) {
      selector.value = state.messageScope;
      return false;
    }
    state.messageScope = scope;
    state.messageLoaded = false;
    state.messageDirty = false;
    state.messageRevision = null;
  }
  selector.value = scope;
  return true;
}

function setMessageControls(busy) {
  $("#message-scope").disabled = busy;
  for (const id of ["editor", "save", "normalize", "backup", "use-shared"]) {
    $("#message-" + id).disabled = busy || !state.messageLoaded;
  }
  // Saving a profile also replaces its message source and cancels its pending job.
  $("#message-save").disabled = busy || !state.messageLoaded || !state.messageDirty;
}

async function loadMessages({force = false} = {}) {
  if (state.messageDirty || $("#message-scope").disabled || (state.messageLoaded && !force)) return;
  state.messageLoaded = false;
  const scope = state.messageScope;
  const request = ++state.messageRequest;
  setMessageControls(false);
  $("#message-editor").value = "";
  $("#message-editor-state").textContent = "Загрузка…";
  $("#message-source-hint").textContent = "";
  $("#message-source-type").hidden = true;
  $("#message-use-shared").hidden = true;
  $("#message-backup").hidden = Boolean(scope);
  renderMessagesStats();
  try {
    const data = await api(scope ? `/api/profile-messages?profile_key=${encodeURIComponent(scope)}` : "/api/message-pool");
    if (request !== state.messageRequest || scope !== state.messageScope) return;
    displayMessages(data);
    setMessageControls(false);
  } catch (error) {
    if (request !== state.messageRequest || scope !== state.messageScope) return;
    $("#message-editor-state").textContent = "Не удалось загрузить текст. Откройте раздел ещё раз.";
    throw error;
  }
}

function displayMessages(data) {
  const scope = state.messageScope;
  $("#message-editor").value = data.text || "";
  state.messageOriginal = $("#message-editor").value;
  const sourceBadge = $("#message-source-type");
  sourceBadge.hidden = !scope;
  sourceBadge.textContent = data.source === "personal" ? "Личный" : "Общий";
  $("#message-use-shared").hidden = !scope || data.source !== "personal";
  state.messageLoaded = true;
  state.messageDirty = false;
  state.messageRevision = data.revision || null;
  renderMessagesStats(data.stats?.count != null ? data.stats : messageStatsFromText(data.text || ""));
  $("#message-source-hint").textContent = scope
    ? (data.source === "personal" ? "У этого профиля свой текст. Остальные профили не изменятся."
       : "Пока используется общий набор. Сохраните здесь свой текст для этого профиля.")
    : "Этот набор используют все профили без своего текста.";
  $("#message-editor-state").textContent = "Загружено";
}

function setHomeStatus(selector, label, tone = "") {
  setText(selector, label);
  $(selector).closest(".home-system-item").dataset.state = tone;
}

function distinctProfileNames(profiles) {
  const counts = new Map();
  for (const {key, label} of profiles) counts.set(label || key, (counts.get(label || key) || 0) + 1);
  return new Map(profiles.map(({key, label}) => {
    const name = label || key;
    return [key, counts.get(name) > 1 ? key + " · " + name : name];
  }));
}

function profileOptions(profiles) {
  const names = distinctProfileNames(profiles);
  return profiles.map(p => new Option(names.get(p.key), p.key));
}

function renderProfileSelectors(diag) {
  const profiles = diag.profiles?.items;
  if (!Array.isArray(profiles)) return;
  const launch = $("#launch-profile");
  const messages = $("#message-scope");
  const signature = JSON.stringify(profiles.map(p => [p.key, p.label]));
  if (launch.dataset.options !== signature) {
    const labels = profiles.map(p => p.label || p.key);
    const shortNames = labels.map(label => label.replace(/\s*·\s*\d{5,}$/, "") || label);
    const shortCounts = new Map();
    for (const name of shortNames) shortCounts.set(name, (shortCounts.get(name) || 0) + 1);
    const names = distinctProfileNames(profiles);
    launch.replaceChildren(...profiles.map((p, i) =>
      new Option(shortCounts.get(shortNames[i]) > 1 ? names.get(p.key) : shortNames[i], p.key)));
    launch.dataset.options = signature;
    messages.replaceChildren(new Option("Общий набор сообщений", ""),
      ...profiles.map(p => new Option(names.get(p.key), p.key)));
    if (state.messageScope && !profiles.some(p => p.key === state.messageScope)) {
      const removed = new Option("Профиль больше недоступен", state.messageScope);
      removed.disabled = true;
      messages.add(removed);
    }
    messages.value = state.messageScope;
  }
  launch.disabled = !profiles.length;
  if (!profiles.length) launch.title = "";
  $(".home-stop").classList.toggle("has-queue", Boolean(diag.worker_queue?.waiting?.length || diag.worker_queue?.awaiting_login?.length));
  $(".home-picker").hidden = !profiles.length;
  setText("#home-profile-count", `Профилей: ${diag.profiles?.total ?? profiles.length}`);
  if (!profiles.length) {
    ++state.homeRequest;
    state.launchProfileKey = null;
    clearHomeProfile();
    state.homeReadiness = {key: null, kind: "info", label: "Пока нет профилей"};
    showHomeAction("create", "Создать профиль");
    setPlainText("#launch-readiness", "");
    setPlainText("#home-last-result", "Запусков пока нет");
    setHomeStatus("#home-protection", "Нет профиля");
    renderHomeReadinessLabel();
    renderHomeQueue();
    setPlainText("#home-schedule-profile", "Профиль не выбран");
    setPlainText("#home-queue-status", "");
    return;
  }
  if (!profiles.some(p => p.key === state.launchProfileKey)) {
    state.launchProfileKey = profiles.find(p => p.key === diag.state?.active_profile)?.key || profiles[0].key;
    clearHomeProfile();
  }
  launch.value = state.launchProfileKey;
  const scheduled = profiles.find(p => p.key === diag.state?.active_profile) || profiles.find(p => p.active);
  launch.title = launch.selectedOptions[0]?.text || "";
  setText("#home-schedule-profile", scheduled ? "Профиль · " + launch.options[profiles.indexOf(scheduled)].text : "Профиль не выбран");
  const queue = diag.worker_queue || {};
  const held = queue.awaiting_login || [];
  const resumable = held.filter(job => job.can_resume).length;
  const counts = [
    queue.waiting?.length && `Ожидают запуска: ${queue.waiting.length}`,
    held.length > resumable && `Ждут входа: ${held.length - resumable}`,
    resumable && `Можно продолжить: ${resumable}`,
  ].filter(Boolean);
  if (diag.state?.paused || queue.paused) counts.unshift("Очередь на паузе");
  setText("#home-queue-status", diag.state?.stop_requested ? "Остановка ещё не завершена"
    : queue.error ? "Проверьте очередь в диагностике"
    : counts.join(" · ") || "Нет ожидающих запусков");
}

function clearHomeProfile(error = "") {
  activity.clearHome();
  state.homeQueue = null;
  state.homeReadiness = error ? {key: state.launchProfileKey, kind: "warn", label: "Не удалось проверить"} : null;
  setHomeStatus("#home-protection", error ? "Не удалось проверить" : "Проверяем…", error ? "warn" : "");
  setPlainText("#home-last-result", error ? "Нет данных о запуске" : "Загрузка…");
  $("#home-last-result").className = "";
  for (const id of ["home-last-meta", "home-notification", "home-current-state"]) setPlainText("#" + id, "");
  const launch = $("#launch-selected");
  launch.disabled = true;
  launch.removeAttribute("aria-busy");
  $("#home-editors").hidden = true;
  setPlainText("#home-targets-info", "");
  setPlainText("#home-messages-info", "");
  showHomeAction(error ? "retry" : null, "Повторить");
  delete $("#home-current-state").dataset.running;
  launch.textContent = "Запустить";
  delete launch.dataset.launchRevision;
  setPlainText("#launch-readiness", error || "Загрузка…");
  renderHomeQueue();
  renderHomeReadinessLabel();
}

function notificationSummary(report) {
  if (!report) return "";
  if (["disabled", "not_configured"].includes(report.reason)) return "Уведомления Telegram выключены или не настроены";
  let text = report.ok ? "Итог передан в Telegram" : "Итог не дошёл в Telegram. Повторной отправки в TikTok не было.";
  if (report.sent_count && report.failed_count) {
    text = `Итог передан в Telegram частично. Получили отчёт: ${report.sent_count} из ${report.sent_count + report.failed_count}.`;
  }
  const photos = report.photos;
  if (photos?.failed_count) text += photos.sent_count
    ? ` Доставлено фото: ${photos.sent_count} из ${photos.sent_count + photos.failed_count}.` : " Фото не дошло.";
  return text;
}

function showHomeAction(action, caption) {
  const shortcut = $("#home-next-step");
  const replaceLaunch = Boolean(action && caption);
  shortcut.hidden = !replaceLaunch;
  shortcut.dataset.destination = replaceLaunch ? action : "";
  shortcut.textContent = replaceLaunch ? caption : "";
  $("#launch-selected").hidden = replaceLaunch;
}

function renderHomeEditors(data) {
  const queue = data.queue || {};
  const messages = data.message_summary;
  const total = Number(queue.target_count ?? data.targets?.length ?? 0);
  const targets = queue.duplicate_targets ? "Есть повторы" : !total ? "Добавить адресата"
    : state.homeReadiness?.kind === "ok" ? `Готовы · ${queue.ready_count || 0} из ${total}` : `Всего · ${total}`;
  setPlainText("#home-targets-info", targets);
  setPlainText("#home-messages-info", !messages ? "Открыть редактор" : messages.error ? "Проверить набор"
    : `${messages.source === "personal" ? "Личный набор" : "Общий набор"} · ${messages.count}`);
  $("#home-editors").hidden = false;
}

function renderHomeReadiness(data, { queue, paused, stopping, dryRun, waiting, held }) {
  const key = state.launchProfileKey;
  let { label, kind, action } = data.readiness;
  let hint = dryRun ? "Без отправки сообщений" : data.scheduled ? "Профиль расписания" : "Не меняет расписание";
  if (queue.error || stopping) {
    label = queue.error ? "Ошибка очереди" : "Остановка";
    kind = "warn";
    action = stopping ? null : "diagnostics";
    hint = stopping ? "Дождитесь завершения остановки" : "";
  } else if (paused) {
    label = "Общая пауза";
    kind = "warn";
    action = "queue";
    hint = "";
  } else if (data.worker_running || waiting) {
    label = data.worker_running ? (dryRun ? "Идёт проверка" : "Идёт отправка") : "В очереди";
    kind = "info";
    action = null;
  } else if (held && !held.can_resume) {
    label = "Нужен вход в TikTok";
    kind = "warn";
    action = "browser";
    hint = "Заявка сохранена";
  } else if (kind === "ok" && dryRun) {
    label = "Режим проверки";
    kind = "info";
    hint = "Сообщения не отправляются";
  } else if (kind === "ok" && held) {
    label = "Можно продолжить";
    hint = "Вход подтверждён";
  } else if (kind === "ok" && !data.queue?.ready_count && data.queue?.cooldown_count) {
    label = "Пауза между отправками";
  }
  const enqueue = Boolean(queue.current || queue.waiting?.length || state.diagnostics?.worker?.running);
  const addTarget = data.enabled !== false && data.queue?.target_count === 0;
  state.homeReadiness = { key, kind, label, action, dryRun, enqueue, addTarget, waiting: Boolean(waiting),
    position: waiting?.position, running: data.worker_running };
  renderHomeReadinessLabel();
  setPlainText("#launch-readiness", hint);
  const caption = { browser: "Войти в TikTok", profiles: addTarget ? "Добавить адресата" : "Открыть профиль",
    messages: "К сообщениям", queue: "К очереди", diagnostics: "Диагностика" }[action];
  showHomeAction(action, caption);
  renderHomeEditors(data);
}

async function openHomeDestination(destination) {
  const key = state.launchProfileKey;
  if (destination === "create") {
    activateView("profiles");
    $("#new-profile-key").focus();
    return;
  }
  if (destination === "retry") {
    await refresh({full: true, fresh: true});
    return;
  }
  if (destination === "diagnostics") {
    $("#open-checks").click();
    return;
  }
  if (destination === "messages") {
    if (key && await selectMessageScope(key)) activateView("messages");
    return;
  }
  if (destination === "browser") {
    if (state.loginInProgress) { toast("Сначала завершите или отмените вход."); return; }
    const select = $("#bot-profile");
    if (!Array.from(select.options).some(option => option.value === key)) {
      toast("Профиль недоступен. Обновите список профилей.");
      return;
    }
    select.value = key;
    activateView("browser");
    loadSelectedBrowserProfile().catch(error => toast(error.message));
    return;
  }
  state.selectedProfileKey = key;
  activateView("profiles");
  renderProfiles(state.diagnostics || {});
  if (destination === "targets" || (destination === "profiles" && state.homeQueue?.target_count === 0)) {
    $("#profile-targets").scrollIntoView({block: "nearest"});
    if (state.homeQueue?.target_count === 0) $("#new-target-name").focus();
  } else if (destination === "profiles") {
    $("#profiles-list .selected")?.scrollIntoView({ block: "nearest" });
  } else {
    $(".profile-queue-panel").scrollIntoView({ block: "nearest" });
  }
}

function markPendingLaunch(button) {
  button.disabled = true;
  button.setAttribute("aria-busy", "true");
  button.textContent = button.dataset.dryRun === "true" ? "Запускаем проверку…" : "Запускаем…";
}

function profileActionPending(action, key) {
  return state.pendingProfileActions.has(action + ":" + key);
}

// Cards are rebuilt when another profile is selected. Keep the pending state
// on the operation, not on the original (possibly detached) DOM node.
function syncProfileActions() {
  for (const button of $$("[data-profile-action]")) {
    const pending = profileActionPending(button.dataset.profileAction, button.dataset.profileKey);
    if (pending && !button.disabled) {
      button.disabled = true;
      button.setAttribute("aria-busy", "true");
    } else if (!pending && button.hasAttribute("aria-busy")) {
      button.disabled = false;
      button.removeAttribute("aria-busy");
    }
  }
}

async function postProfileAction(payload) {
  const id = payload.action + ":" + payload.profile_key;
  state.pendingProfileActions.set(id, "sending");
  syncProfileActions();
  try {
    const result = await api("/api/profile-action", {method: "POST", body: JSON.stringify(payload)});
    state.pendingProfileActions.set(id, "updating");
    return result;
  } catch (error) {
    state.pendingProfileActions.delete(id);
    syncProfileActions();
    throw error;
  }
}

async function loadHomeProfile() {
  const key = state.launchProfileKey;
  if (!key) return;
  // При быстром переключении профилей старый ответ может прийти последним.
  // Номер запроса нужен и при возврате к тому же профилю.
  const request = ++state.homeRequest;
  try {
    const data = await api(`/api/profile-overview?profile_key=${encodeURIComponent(key)}&compact=1`);
    if (request !== state.homeRequest || key !== state.launchProfileKey) return;
    if ((data.profile_key && data.profile_key !== key) || (data.queue?.profile_key && data.queue.profile_key !== key)) {
      throw new Error("Профиль изменился. Обновите данные.");
    }
    const previous = state.homeReadiness;
    const previousResult = $("#home-last-result").textContent;
    const previousQueue = state.homeQueue;
    const queue = state.diagnostics?.worker_queue || {};
    const stopping = Boolean(state.diagnostics?.state?.stop_requested);
    const paused = Boolean(state.diagnostics?.state?.paused || queue.paused);
    const dryRun = Boolean(data.dry_run ?? state.diagnostics?.state?.dry_run);
    $("#launch-selected").dataset.launchRevision = data.launch_revision || "";
    $("#launch-selected").dataset.dryRun = String(dryRun);
    const waiting = (queue.waiting || []).find(p => p.profile === key);
    const held = (queue.awaiting_login || []).find(p => p.profile === key);
    const running = Boolean(data.worker_running || queue.current?.profile === key);
    const workerActive = Boolean(running || queue.current || state.diagnostics?.worker?.running);
    const needsLogin = held && !held.can_resume;
    renderHomeReadiness({ ...data, worker_running: running }, { queue, paused, stopping, dryRun, waiting, held });
    $("#launch-selected").removeAttribute("aria-busy");
    $("#launch-selected").disabled = data.readiness.kind !== "ok" || stopping || paused || Boolean(queue.error || waiting || running || needsLogin);
    $("#launch-selected").textContent = stopping ? "Остановка…" : running ? (dryRun ? "Проверка…" : "Отправляется…")
      : waiting ? `В очереди · №${waiting.position}` : needsLogin ? "Нужен вход" : held ? "Продолжить" : workerActive || queue.waiting?.length ? "В очередь"
      : dryRun ? "Запустить проверку" : "Запустить";
    if (profileActionPending("start", key) && !stopping) markPendingLaunch($("#launch-selected"));
    state.homeQueue = {...data.queue, receivedAt: Date.now()};
    if (data.browser?.protection_error) setHomeStatus("#home-protection", "Нужна проверка", "warn");
    else if (!data.browser) setHomeStatus("#home-protection", "Нет данных");
    else if (data.browser.protected) setHomeStatus("#home-protection", "Включена", "ok");
    else setHomeStatus("#home-protection", "Выключена");
    renderHomeQueue();
    const result = data.run?.outcome;
    const run = data.run || {};
    const at = Number(run.completed_at || run.updated_at || 0);
    const results = run.summary?.results || [];
    const reason = run.reason || results.find(item => ["delivery_unconfirmed", "send_failed"].includes(item?.reason))?.reason
      || results.find(item => item?.success === false && !item.skipped)?.reason
      || results.find(item => item?.success === false)?.reason || "";
    const reasons = {
      cooldown: "Ещё не прошла пауза до следующей отправки.",
      chat_not_ready: "Чат TikTok не открылся. Отправка не начиналась.",
      chat_blocked: "Чат не удалось открыть. Отправка не начиналась.",
      chat_not_confirmed: "Не удалось проверить адресата. Отправка не начиналась.",
      auth_failed: "Не удалось проверить вход в TikTok.",
      session_import_required: "Нужно снова войти в TikTok.",
      auth_check_inconclusive: "Страница TikTok не загрузилась для проверки.",
      delivery_unconfirmed: "Перед повтором проверьте чат TikTok.",
      send_failed: "Перед повтором проверьте чат TikTok.",
      recent_guard: "Сообщение недавно отправлено. Повтор пропущен.",
      send_rejected: "TikTok отклонил сообщение.",
      offline: "Не было соединения с TikTok.",
      no_targets: "В профиле нет адресата.",
      stop_requested: "Остановлено пользователем.",
      paused: "Была включена пауза.",
      dry_run: "Проверка без отправки.",
    };
    const cooldownSkip = reason === "cooldown" && result?.code === "skipped" && !run.dry_run && !run.summary?.dry_run;
    $("#home-last-result").textContent = cooldownSkip ? "Пропущено: ещё не прошла пауза"
      : result?.label || "Запусков пока нет";
    const total = Number(run.total_targets || run.summary?.total_targets || 0);
    const accepted = Number(result?.confirmed_count || 0);
    const count = total > 1 && accepted > 0 && accepted <= total ? `TikTok принял: ${accepted} из ${total}` : "";
    let detail = cooldownSkip || reason === "dry_run" ? "" : reasons[reason] || "";
    if (result?.code === "unknown") detail = reason === "offline"
      ? reasons.offline + " " + reasons.delivery_unconfirmed : reasons.delivery_unconfirmed;
    else if (accepted > 0) detail = detail.replace(" Отправка не начиналась.", "");
    $("#home-last-meta").textContent = [count, at ? `Когда: ${formatDate(at)}` : "", detail].filter(Boolean).join(" · ");
    // The global stop control applies to the actual worker, even when viewing another profile.
    const activeName = running ? $("#launch-profile").title || data.label || key : queue.current?.label || queue.current?.profile;
    const suffix = activeName ? ` · ${activeName}` : "";
    $("#home-current-state").dataset.running = String(workerActive);
    $("#home-current-state").textContent = stopping ? `Останавливаем работу${suffix}`
      : workerActive ? (dryRun ? "Идёт проверка" : "Идёт отправка") + suffix
      : queue.error ? "Состояние очереди неизвестно"
      : paused ? "Новые запуски на паузе"
      : "Сейчас отправка не выполняется.";
    $("#home-last-result").className = `result-${result?.kind || "info"}`;
    $("#home-notification").textContent = notificationSummary(data.run?.notification);
    activity.showHome(key, data);
    // Подсвечиваем только новые данные. Отсчёт секунд и обычное обновление остаются неподвижными.
    if (state.activeView === "overview" && !document.hidden) {
      if (previous?.label !== state.homeReadiness.label || previous?.kind !== state.homeReadiness.kind) {
        flashChange($("#home-readiness"));
      }
      if (!previous || previousResult !== $("#home-last-result").textContent) flashChange($("#home-last-result"));
      if (!previousQueue || ["ready_count", "unconfirmed_count", "duplicate_targets"].some(
        field => previousQueue[field] !== state.homeQueue[field]
      )) flashChange($("#queue-value"));
    }
  } catch (error) {
    if (request !== state.homeRequest || key !== state.launchProfileKey) return;
    clearHomeProfile(error.message);
  }
}

function renderProfileLoginShortcut(diag) {
  const button = $("#profile-import-shortcut");
  if (!button) return;
  const profileKey = state.selectedProfileKey || diag.state?.active_profile;
  button.hidden = !profileKey || diag.profile_login_confirmed?.[profileKey] === true;
}

// Keep unsent names and links in this window only, scoped to their original profile.
const targetDrafts = new Map();
function showTargetDraft(key, profiles) {
  const form = $("#add-target-form");
  const previous = form.dataset.profile;
  const name = $("#new-target-name");
  const url = $("#new-target-url");
  if (previous !== key && previous && (name.value || url.value)) {
    targetDrafts.set(previous, {name: name.value, url: url.value});
  }
  for (const id of targetDrafts.keys()) {
    if (!profiles.some(profile => profile.key === id)) targetDrafts.delete(id);
  }
  if (previous === key) return;
  form.dataset.profile = key;
  const draft = targetDrafts.get(key);
  targetDrafts.delete(key);
  name.value = draft?.name || "";
  url.value = draft?.url || "";
  $("#target-create-status").textContent = "";
}

function filterProfileList() {
  const search = $("#profile-search");
  const items = $$("#profiles-list .profile-item");
  const selected = items.find(item => item.classList.contains("selected"));
  let filter = search.value.trim().toLowerCase();
  const matches = item => [item.dataset.profileKey, item.querySelector(".profile-name").textContent]
    .some(value => value.toLowerCase().includes(filter));
  const key = selected?.dataset.profileKey || "";
  // После перехода из другого раздела или создания профиля оставляем его видимым.
  if (items.length < 2 || (selected && key !== search.dataset.selected && !matches(selected))) {
    search.value = "";
    filter = "";
  }
  search.dataset.selected = key;
  search.closest(".profile-search").hidden = items.length < 2;
  let count = 0;
  for (const item of items) {
    item.hidden = Boolean(filter && !matches(item));
    if (!item.hidden) count++;
  }
  $("#profile-search-clear").hidden = !search.value;
  const summary = count ? `Найдено: ${count} из ${items.length}` : "Профили не найдены";
  $("#profile-search-summary").textContent = filter ? summary : "";
}

function renderProfiles(diag) {
  const profiles = ((diag.profiles && diag.profiles.items) || []).filter(Boolean);
  const profilesBox = $("#profiles-list");
  const targetsBox = $("#targets-list");
  if (!profilesBox || !targetsBox) return;
  $("#target-profile-caption").classList.add("profile-item-caption");

  if (!profiles.length) {
    state.selectedProfileKey = null;
    showTargetDraft("", profiles);
    $("#target-profile-caption").textContent = "Профиль не выбран";
    $("#add-target-details").hidden = true;
    $("#profile-import-shortcut").hidden = true;
    profilesBox.innerHTML = `<div class="list-item">Профили не найдены</div>`;
    filterProfileList();
    targetsBox.innerHTML = `<div class="list-item">Нет адресатов</div>`;
    return;
  }

  const activeProfile = profiles.find((profile) => profile.active) || profiles[0];
  if (!state.selectedProfileKey || !profiles.some((profile) => profile.key === state.selectedProfileKey)) {
    state.selectedProfileKey = activeProfile.key;
  }
  const selectedProfile = profiles.find((profile) => profile.key === state.selectedProfileKey) || activeProfile;
  showTargetDraft(selectedProfile.key, profiles);
  renderProfileLoginShortcut(diag);
  const names = distinctProfileNames(profiles);
  $("#target-profile-caption").textContent = names.get(selectedProfile.key);

  const cards = profiles.map((profile) => {
    const selected = profile.key === selectedProfile.key;
    const targetCount = Number(profile.target_count || (profile.targets || []).length || 0);
    const activateControl = profile.active || !profile.enabled
      ? ""
      : `<button class="btn ghost" data-profile-action="set_active" data-profile-key="${escapeHtml(profile.key)}">Назначить по расписанию</button>`;
    const toggleControl = (!profile.active || !profile.enabled) && profile.supports_enabled
      ? `<button class="btn ghost" data-profile-action="${profile.enabled ? "disable" : "enable"}" data-profile-key="${escapeHtml(profile.key)}">${profile.enabled ? "Выключить" : "Включить"}</button>`
      : "";
    return `
      <div class="profile-item ${selected ? "selected" : ""}" data-profile-key="${escapeHtml(profile.key)}">
        <button class="profile-top" data-profile-select="${escapeHtml(profile.key)}" aria-pressed="${selected}" aria-controls="profile-targets">
          <span class="profile-initial" aria-hidden="true">${escapeHtml(Array.from(profile.label || profile.key)[0])}</span>
          <span class="profile-id">
            <span class="profile-name">${escapeHtml(names.get(profile.key))}</span>
            <span class="profile-meta">Адресатов: ${targetCount}${profile.active ? " · По расписанию" : ""}</span>
            <span class="profile-login"></span>
          </span>
          <span class="badge profile-run-status"></span>
        </button>
        <div class="profile-actions">
          <div class="profile-run-actions"></div>
          ${activateControl}${toggleControl}
        </div>
      </div>
    `;
  }).join("");
  if (profilesBox.dataset.cards !== cards || !profilesBox.querySelector(".profile-item")) {
    profilesBox.innerHTML = cards;
    profilesBox.dataset.cards = cards;
  }
  filterProfileList();
  renderProfileRunControls(diag);

  const targets = Array.isArray(selectedProfile.targets) ? selectedProfile.targets : [];
  $("#add-target-details").hidden = false;
  if (!targets.length) {
    targetsBox.innerHTML = `<div class="list-item">В профиле нет адресатов</div>`;
    return;
  }

  const targetCards = targets.map((target, index) => {
    const targetState = target.state || {};
    const unconfirmed = Boolean(targetState.delivery_unconfirmed);
    const ready = Boolean(targetState.ready);
    const cooldown = Number(targetState.cooldown_left_h || 0);
    const cooldownLeft = targetState.cooldown_left_text || `${cooldown.toFixed(1)} ч`;
    const nextSend = targetState.next_send_at_text || "";
    const cooldownText = unconfirmed ? "Результат неизвестен. Перед новой попыткой проверьте чат." : `Отправка через ${cooldownLeft}${nextSend ? " · " + nextSend : ""}`;
    const badge = unconfirmed ? `<span class="badge warn">не подтверждено</span>` : (ready ? `<span class="badge ok">готов</span>` : `<span class="badge warn">пауза</span>`);
    const streak = Number(targetState.streak_count || 0);
    const cooldownProgress = Math.max(0, Math.min(100, Number(targetState.cooldown_progress_percent || 0)));
    return `
      <div class="target-item" data-profile-key="${escapeHtml(selectedProfile.key)}" data-profile-url="${escapeHtml(target.url || "")}">
        <div class="target-top">
          <div>
            <div class="target-name">${escapeHtml(target.name || target.url || "target")}</div>
            <div class="target-meta">${escapeHtml(target.url || "")}</div>
          </div>
          <div>${badge}</div>
        </div>
        ${ready && !unconfirmed ? "" : `<div class="target-meta">${escapeHtml(cooldownText)}</div>`}
        ${ready || unconfirmed ? "" : `<div class="target-cooldown"><span style="width:${cooldownProgress}%"></span></div>`}
        <div class="target-actions">
          <label>Серия <input class="mini-input" type="number" min="0" step="1" value="${streak}" data-streak-input required /></label>
          <small class="streak-draft" role="status" hidden>Не сохранено</small>
          <button class="btn secondary" data-target-action="set_streak" data-profile-key="${escapeHtml(selectedProfile.key)}" data-target-name="${escapeHtml(target.name || target.url || "")}">Сохранить серию</button>
          <button class="btn secondary" data-target-action="reset_cooldown" data-unconfirmed="${unconfirmed}" data-guard-revision="${escapeHtml(targetState.guard_revision || "")}" data-profile-key="${escapeHtml(selectedProfile.key)}" data-target-name="${escapeHtml(target.name || target.url || "")}" ${ready && !unconfirmed ? 'hidden' : ''}>${unconfirmed ? "Разрешить новую попытку" : "Сброс паузы"}</button>
        </div>
        <div class="target-links">
          <button class="btn ghost" data-copy-text="${escapeHtml(target.url || target.name || "")}" data-copy-label="Ссылка на адресата">Скопировать ссылку</button>
          <button class="btn ghost" data-remove-target="${index}" data-profile-key="${escapeHtml(selectedProfile.key)}">Удалить адресата</button>
        </div>
      </div>
    `;
  });
  // The countdown may change while a streak is being typed. Update the status
  // and reset action in place, keeping the editor only for the same recipient.
  targetCards.forEach((card, index) => {
    const old = targetsBox.children[index];
    const template = document.createElement("template");
    template.innerHTML = card.trim();
    const item = template.content.firstElementChild;
    const target = targets[index];
    item.dataset.recipient = JSON.stringify([selectedProfile.key, target.name, target.url]);
    if (old?.isEqualNode(item)) return;
    if (old?.dataset.recipient === item.dataset.recipient) {
      const actions = old.querySelector(".target-actions");
      const field = actions.querySelector("[data-streak-input]");
      const saved = item.querySelector("[data-streak-input]").defaultValue;
      if (field.defaultValue !== saved) {
        const draft = field.valueAsNumber !== Number(field.defaultValue) ||
          actions.querySelector('[data-target-action="set_streak"]').disabled;
        field.defaultValue = saved;
        if (!draft) field.value = saved;
        actions.querySelector(".streak-draft").hidden = field.valueAsNumber === Number(saved);
      }
      while (actions.previousElementSibling) actions.previousElementSibling.remove();
      const nextActions = item.querySelector(".target-actions");
      while (item.firstElementChild !== nextActions) actions.before(item.firstElementChild);
      const reset = actions.querySelector('[data-target-action="reset_cooldown"]');
      const nextReset = nextActions.querySelector('[data-target-action="reset_cooldown"]');
      if (!reset.isEqualNode(nextReset)) reset.replaceWith(nextReset);
      return;
    }
    if (old) old.replaceWith(item);
    else targetsBox.append(item);
  });
  while (targetsBox.children.length > targetCards.length) targetsBox.lastElementChild.remove();
}

function renderProfileRunControls(diag) {
  const queue = diag.worker_queue || {};
  const stopping = Boolean(diag.state?.stop_requested);
  const paused = Boolean(diag.state?.paused || queue.paused);
  const dryRun = Boolean(diag.state?.dry_run);
  const profiles = diag.profiles?.items || [];
  for (const item of $$("#profiles-list .profile-item")) {
    const key = item.dataset.profileKey;
    const profile = profiles.find((p) => p.key === key);
    if (!profile) continue;
    const waiting = (queue.waiting || []).find((p) => p.profile === key);
    const held = (queue.awaiting_login || []).find((p) => p.profile === key);
    const login = item.querySelector(".profile-login");
    const confirmed = diag.profile_login_confirmed?.[key];
    login.textContent = confirmed === true ? "Вход подтверждён"
      : confirmed === false ? "Вход не подтверждён" : "Нет данных о входе";
    login.classList.toggle("confirmed", confirmed === true);
    login.title = "По последней локальной проверке. Текущее состояние входа можно проверить в разделе «Браузер».";
    const running = queue.current?.profile === key;
    const empty = !Number(profile.target_count || profile.targets?.length || 0);
    let label = "Не запущен";
    if (queue.error) label = "Нет данных";
    else if (running) label = stopping ? "Остановка…" : dryRun ? "Проверка" : "Выполняется";
    else if (waiting) label = `В очереди · №${waiting.position}`;
    else if (!profile.enabled) label = "Отключён";
    else if (profile.duplicate_targets) label = "Адресаты повторяются";
    else if (empty) label = "Нет адресата";
    else if (stopping) label = "Остановка…";
    else if (held && !held.can_resume) label = "Нужен вход";
    else if (paused) label = "На паузе";
    else if (held) label = "Можно продолжить";
    const badge = item.querySelector(".profile-run-status");
    badge.textContent = label;
    const tone = queue.error ? "bad" : stopping ? "warn" : running ? "ok" : waiting ? "info"
      : profile.duplicate_targets || (held && !held.can_resume) ? "warn" : "";
    badge.className = `badge profile-run-status ${tone}`;
    const action = running ? "stop" : waiting || held && !held.can_resume ? "cancel_queue" : "start";
    const buttonText = running ? "Остановить" : action === "cancel_queue" ? "Отменить ожидание" : held ? "Продолжить"
      : queue.current || queue.waiting?.length ? "В очередь" : dryRun ? "Запустить проверку" : "Запустить";
    const reason = queue.error || (stopping ? "Дождитесь окончания остановки"
      : profile.duplicate_targets ? "Уберите повтор адресата" : empty ? "Добавьте адресата"
      : paused ? "Снимите общую паузу" : !profile.enabled ? "Включите профиль в его настройках" : "");
    const disabled = action === "start" && Boolean(reason);
    const process = running ? `data-pid="${escapeHtml(queue.current.pid)}" data-started-at="${escapeHtml(queue.current.started_at ?? "")}"` : "";
    const html = `<button class="btn ${action === "start" ? "primary" : "secondary"}" data-profile-action="${action}" data-profile-key="${escapeHtml(key)}" ${process} data-launch-revision="${escapeHtml(profile.launch_revision || "")}" data-cancel-token="${escapeHtml((waiting || held)?.cancel_token || "")}" title="${escapeHtml(disabled ? reason : buttonText)}" ${disabled ? "disabled" : ""}>${buttonText}</button>`;
    const actions = item.querySelector(".profile-run-actions");
    if (actions.dataset.content !== html) { actions.innerHTML = html; actions.dataset.content = html; }
  }
  syncProfileActions();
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

  const raw = $("#raw-diagnostics");
  if (raw) {
    raw.textContent = JSON.stringify(diag, null, 2);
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
  const recent = Array.isArray(items) ? items.filter(item => !['lifecycle', 'phase_timing', 'notification_result'].includes(item.event)).slice(-6).reverse() : [];
  const visible = recent.length ? recent : [{ event: "empty", time: "--", reason: "Истории прогонов пока нет" }];
  const warning = historyState.message ? `<p role="status">${escapeHtml(historyState.message)}</p>` : "";
  runHistory.innerHTML = warning + visible.map((item) => {
    const kind = item.outcome?.kind || "info";
    const title = item.event === "empty"
      ? (historyState.status === "unavailable" ? "История недоступна" : historyState.status === "partial" ? "История неполна" : "Отправок пока нет")
      : [item.target, item.outcome?.label || "Запись истории"].filter(Boolean).join(" · ");
    const meta = [
      item.time || "--",
      item.reason === 'chat_not_ready' ? 'Чат не открылся' : item.reason || "",
      item.duration_seconds ? `${item.duration_seconds}s` : "",
    ].filter(Boolean).join(" · ");
    return `
      <div class="history-item ${kind}">
        <span>${escapeHtml(title)}</span>
        <small>${escapeHtml(meta)}</small>
      </div>
    `;
  }).join("");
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
    const elapsed = item.elapsed_ms !== undefined ? `${Math.round(Number(item.elapsed_ms || 0))} ms` : "";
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
  const run = diag.run || {};
  const app = diag.app || {};
  setText("#home-version", app.version ? `v${app.version}` : "");
  setHomeStatus("#home-mode", stateData.dry_run ? "Проверка без отправки" : "Отправка сообщений", stateData.dry_run ? "warn" : "");
  const required = (diag.dependencies?.modules || []).filter(item => item.required);
  if (!required.length) setHomeStatus("#home-environment", "Проверить приложение");
  else if (required.every(item => item.installed)) setHomeStatus("#home-environment", "Компоненты найдены", "ok");
  else setHomeStatus("#home-environment", "Не хватает компонентов", "warn");
  const summary = $("#setup-summary");
  const report = $("#setup-report");
  const timeline = $("#overview-timeline");
  if (!summary || !report) return;
  const scheduleStale = scheduleIsStale(schedule);

  const cards = [
    ["Готовность", Number.isFinite(health.score) ? `${health.score}/100` : "Расчёт", health.status || "info"],
    ["Авторизация", browserAuthStatus(browser).label, browserAuthStatus(browser).kind],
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
      ["Telegram", telegram.running ? `запущен · PID ${telegram.pid}` : (diag.telegram_ready ? "готов, не запущен" : "не настроен")],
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

  renderRunProgress(run);
  renderRunHistory(diag.run_history || []);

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
  const latestMs = latest.elapsed_ms !== undefined ? `${Math.round(Number(latest.elapsed_ms || 0))} ms` : "--";
  const worstMs = worst.elapsed_ms !== undefined ? `${Math.round(Number(worst.elapsed_ms || 0))} ms` : "--";
  const workerWorst = workerPerf.worst || {};
  const workerWorstMs = workerWorst.elapsed_ms !== undefined ? `${Math.round(Number(workerWorst.elapsed_ms || 0))} ms` : "--";
  const rows = [
    ["Статус", statusLabel, statusKind],
    ["Последний slow", latestMs, statusKind],
    ["Худший", worstMs, statusKind],
    ["Событий", String(performance.slow_count || 0), Number(performance.warning_count || 0) ? "warn" : "ok"],
    ["Worker slow", workerWorstMs, workerPerf.status === "critical" ? "bad" : Number(workerPerf.warning_count || 0) ? "warn" : "ok"],
  ];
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
      ${visibleEvents.map((item) => {
        const title = [item.method, item.path].filter(Boolean).join(" ") || item.path || "--";
        const meta = item.elapsed_ms
          ? `${Math.round(Number(item.elapsed_ms))} ms · ${item.time || ""}`
          : "лог пуст";
        return `
          <div class="performance-event">
            <span>${escapeHtml(title)}</span>
            <small>${escapeHtml(meta)}</small>
          </div>
        `;
      }).join("")}
    </div>
    <div class="performance-events">
      ${workerEvents.map((item) => {
        const title = item.phase || item.stage || "worker";
        const meta = item.elapsed_ms
          ? `${Math.round(Number(item.elapsed_ms))} ms · ${item.time || ""}`
          : "worker phase log пуст";
        return `
          <div class="performance-event">
            <span>${escapeHtml(title)}</span>
            <small>${escapeHtml(meta)}</small>
          </div>
        `;
      }).join("")}
    </div>
  `;
}

function renderBrowser(browser, {loading = false, error = false} = {}) {
  const badge = $("#browser-auth-state");
  const note = $("#browser-auth-note");
  const dl = $("#browser-kv");
  const pruneButton = $("#prune-backups-button");
  const selected = $("#bot-profile").value;
  const manualLogin = Boolean(selected && !loading && !error && browser.manual_login_pending);
  $("#dedicated-login-actions").hidden = !manualLogin;
  $("#dedicated-login-open").textContent = manualLogin ? "Снова открыть TikTok" : "Открыть TikTok";
  dl.replaceChildren();
  if (!selected || loading || error) {
    state.selectedBrowserProfile = null;
    const hasProfiles = Boolean($("#bot-profile").querySelector("option[value]:not([value=''])"));
    badge.textContent = !selected ? (hasProfiles ? "Профиль не выбран" : "Нет профиля")
      : error ? "Ошибка загрузки" : "Загрузка…";
    badge.className = error && selected ? "badge bad" : "badge info";
    note.textContent = !selected ? (hasProfiles ? "Выберите профиль из списка." : "Создайте профиль, чтобы войти в TikTok.")
      : error ? "Не удалось получить данные профиля. Нажмите «Обновить»." : "";
    $("#browser-storage").replaceChildren();
    renderBackupList([]);
    $("#backup-list").replaceChildren();
    pruneButton.disabled = true;
    pruneButton.textContent = "Удалить старые копии";
    return;
  }
  state.selectedBrowserProfile = browser;
  const auth = browserAuthStatus(browser);
  const tone = manualLogin ? "info" : ({critical: "bad", warning: "warn"}[auth.kind] || auth.kind);
  badge.className = `badge ${tone}`;
  badge.textContent = auth.kind === "ok" ? "Вход проверен ранее" : auth.label;
  note.textContent = manualLogin ? "Закройте отдельное окно Chrome, затем проверьте или отмените вход."
    : auth.kind === "warning" ? "Выберите способ входа для этого профиля."
    : browser.session_import_required || browser.session_validation?.valid === false
      ? "Последняя проверка не подтвердила вход. Войдите в TikTok ещё раз."
      : auth.details;
  const rows = [
    ["Профиль", browser.profile_key],
    ["Данные профиля", browser.exists ? "есть" : "нет"],
    ["Размер", formatBytes(browser.size_bytes)],
    ["Основной профиль", browser.default_profile_exists ? "готов" : "не найден"],
    ["Настройки браузера", browser.local_state_exists ? "готовы" : "не найдены"],
    ["Браузер отправки", browser.browser_channel === "chrome" ? "Google Chrome (скрыто)" : "Chromium"],
    ["Ручной вход", browser.manual_login_pending ? "Требуется закрыть отдельный Chrome и проверить вход" : "не выполняется"],
    ["Пауза авторизации", browser.auth_backoff_left ? `${Math.ceil(browser.auth_backoff_left / 60)} мин` : "нет"],
    ["Резервные копии", backupSummary(browser.backup_count, browser.backup_bytes)],
    ["Копии авторизации", backupSummary(browser.auth_backup_count, browser.auth_backup_bytes)],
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
  pruneButton.disabled = !hasOldBackups(browser);
  pruneButton.textContent = !pruneButton.disabled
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
  const total = Math.max(1, userData + backup);
  const rows = [
    ["Активный", userData, "active"],
    ["Резервные копии", backup, "backup"],
  ];
  box.innerHTML = "";
  for (const [label, size, kind] of rows) {
    const row = document.createElement("div");
    row.className = "storage-row";
    const name = document.createElement("div");
    name.textContent = label;
    const track = document.createElement("div");
    track.className = `storage-track ${kind}`;
    const fill = document.createElement("span");
    fill.style.width = `${Math.round((Number(size || 0) / total) * 100)}%`;
    const value = document.createElement("div");
    value.textContent = size ? formatBytes(size) : "нет";
    track.appendChild(fill);
    row.append(name, track, value);
    box.appendChild(row);
  }
}

function renderBackupList(backups) {
  const box = $("#backup-list");
  box.innerHTML = "";
  const deleteButton = $("#delete-selected-backups-button");
  const restoreButton = $("#restore-selected-backup-button");
  if (deleteButton) deleteButton.disabled = true;
  if (restoreButton) restoreButton.disabled = true;
  const data = backups.length ? backups : [{ name: "Резервных копий нет", size_bytes: 0, modified_at: null, disabled: true }];
  for (const backup of data.slice(0, 8)) {
    const item = document.createElement("div");
    item.className = `backup-item${backup.disabled ? " disabled" : ""}`;
    const checkbox = document.createElement("input");
    checkbox.type = "checkbox";
    checkbox.className = "backup-check";
    checkbox.disabled = Boolean(backup.disabled);
    checkbox.dataset.backupKind = backup.kind || "";
    checkbox.dataset.backupName = backup.name || "";
    checkbox.dataset.backupValid = backup.valid === false ? "0" : "1";
    const name = document.createElement("div");
    name.className = "backup-name";
    name.textContent = backup.kind === "auth" ? `Авторизация · ${backup.name}` : backup.name;
    const meta = document.createElement("div");
    meta.className = "backup-meta";
    const status = backup.kind === "auth"
      ? (backup.valid === false ? "не прошла проверку" : `файлов: ${Number(backup.entry_count || 0)}`)
      : "снимок профиля";
    meta.textContent = `${formatBytes(backup.size_bytes)} · ${formatDate(backup.modified_at)} · ${status}`;
    const body = document.createElement("div");
    body.append(name, meta);
    item.append(checkbox, body);
    box.appendChild(item);
  }
}

function selectedBackupItems() {
  return $$(".backup-check:checked").map((item) => ({
    kind: item.dataset.backupKind || "",
    name: item.dataset.backupName || "",
    valid: item.dataset.backupValid !== "0",
  })).filter((item) => item.kind && item.name);
}

function updateSelectedBackupButton() {
  const button = $("#delete-selected-backups-button");
  const restoreButton = $("#restore-selected-backup-button");
  const selected = selectedBackupItems();
  if (button) {
    button.disabled = selected.length === 0;
    button.textContent = selected.length ? `Удалить выбранные копии · ${selected.length}` : "Удалить выбранные копии";
  }
  if (restoreButton) {
    const authSelected = selected.filter((item) => item.kind === "auth");
    const canRestore = authSelected.length === 1 && authSelected[0].valid !== false;
    restoreButton.disabled = !canRestore;
    restoreButton.textContent = authSelected.length === 1 && authSelected[0].valid === false
      ? "Копия не прошла проверку"
      : authSelected.length === 1
        ? "Восстановить выбранную копию"
        : "Выберите одну копию авторизации";
  }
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
  )).join("");
  botSelect.replaceChildren(...profileOptions(botProfiles));
  if (oldChrome) chromeSelect.value = oldChrome;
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

function updateBrowserLoginControls() {
  const key = $("#bot-profile").value;
  const pending = state.dedicatedLoginPending.get(key);
  $("#dedicated-login-result").setAttribute("aria-busy", String(Boolean(pending)));
  for (const button of $$('[data-login-method], #dedicated-login-open, #dedicated-login-verify, #dedicated-login-cancel')) {
    button.disabled = !key || state.loginInProgress || Boolean(pending);
  }
  if (pending) $("#dedicated-login-result").textContent = pending;
}

async function loadSelectedBrowserProfile(snapshot) {
  const select = $("#bot-profile");
  const key = select.value;
  const request = ++state.browserRequest;
  if (key) delete select.dataset.missing;
  if (state.browserSelection !== key) {
    state.browserSelection = key;
    $("#session-request").value = "";
    for (const id of ["auth-backup-result", "session-import-result", "dedicated-login-result"]) setPlainText("#" + id, "");
    if (!state.loginInProgress) setPlainText("#simple-login-status", key ? "Для входа по QR-коду понадобится телефон с TikTok." : "");
    for (const button of $$('#auth-backup-button, #import-button, #compact-browser-button, #session-import-button, #view-browser [data-open-kind="browser_profile"]')) {
      button.disabled = !key;
    }
    updateBrowserLoginControls();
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

function scheduleNextLabel(schedule) {
  if (scheduleState(schedule) !== "enabled") return "—";
  return scheduleIsStale(schedule) ? "просрочен" : (schedule.next_run_time || "—");
}

function renderSchedule(schedule) {
  const unknown = scheduleState(schedule) === "unknown";
  const enabled = $("#schedule-enabled");
  const repeat = $("#schedule-12h");
  if (!state.scheduleDirty && !unknown) {
    enabled.checked = scheduleState(schedule) === "enabled";
    repeat.checked = enabled.checked && Boolean(schedule.every_12_hours);
  }
  const locked = unknown || schedule.other_installation || state.scheduleSaveInFlight;
  enabled.disabled = locked;
  repeat.disabled = locked || !enabled.checked;
  $("#schedule-save").disabled = locked;
  const draft = state.scheduleDirty && !unknown && !schedule.other_installation;
  const mode = draft ? (enabled.checked ? "Есть несохранённые изменения" : "После сохранения автозапуск отключится")
    : scheduleMetaLabel(schedule);
  const modeNode = $("#schedule-mode");
  if (modeNode) {
    modeNode.textContent = mode;
    modeNode.className = `badge ${draft ? "warn" : scheduleKind(schedule)}`;
  }
  if (draft) {
    $("#schedule-meta").textContent = enabled.checked
      ? "После сохранения запуск при входе в Windows" + (repeat.checked ? " и каждые 12 часов." : " без повтора.")
      : "Оба запуска будут отключены. Разовая отправка останется доступна.";
    return;
  }
  const next = scheduleNextLabel(schedule);
  $("#schedule-meta").textContent = [
    schedule.other_installation && "Для переноса отключите автозапуск в прежней папке, затем обновите этот экран.",
    next !== "—" && `Следующий запуск: ${next}`,
    schedule.last_task_result != null && schedule.last_task_result !== "" && `Результат: ${schedule.last_task_result}`,
  ].filter(Boolean).join(" · ");
}

function showLogMessage(message) {
  $("#logs").textContent = message;
  $("#logs").classList.add("log-empty");
  $(".log-pages").hidden = true;
  state.logOlder = "";
  state.currentLogPath = "";
  $("#log-alternate").hidden = true;
  updateLogCounts();
  $("[data-open-current-log]").disabled = true;
  $("#log-folder").disabled = true;
  delete $("#log-folder").dataset.openPath;
}

function updateLogCounts(counts = {}) {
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

function logEmptyText(data, total) {
  if (total) return "Совпадений нет на этой странице. " + (data.older
    ? "Проверьте более старые записи или сбросьте фильтры." : "Измените фильтр или поиск.");
  if (data.truncated) return "Строка длиннее доступного фрагмента. Перейдите к более старым записям.";
  const reason = {
    worker_stdout: "Здесь появится вывод после запуска отправки или проверки этого профиля.",
    log: "Здесь появятся события после запуска выбранного профиля.",
    auth_debug: "Здесь появятся события входа в TikTok для выбранного профиля.",
    worker_scheduler: "Здесь появится результат запуска по расписанию.",
    worker_queue: "Здесь появятся события очереди.",
    launcher_log: "Здесь появятся запуски приложения и результаты команд управления.",
    telegram_log: "Здесь появятся события после запуска бота.",
    app_shell_perf: "Здесь отображаются только медленные запросы.",
    installation: "Здесь появятся записи программы установки.",
  }[data.name];
  return [data.exists === false ? "Файл журнала ещё не создан." : "В этом журнале пока нет записей.", reason]
    .filter(Boolean).join(" ");
}

function renderLogLines(lines) {
  const output = $("#logs");
  const rows = [...lines].reverse();
  const search = $("#log-search").value.trim().toLowerCase();
  const old = [...output.children];
  const same = (node, item) => node && node.textContent === item.text && node.dataset.kind === (item.kind || "");
  if (old.length === rows.length && rows.every((item, i) => same(old[i], item))) return;
  const topEdge = output.getBoundingClientRect().top + 1;
  const anchor = output.scrollTop && old.find(node => node.getBoundingClientRect().bottom > topEdge);
  const shift = anchor ? anchor.getBoundingClientRect().top : 0;
  let index = -1;
  if (anchor) {
    const previous = old.indexOf(anchor);
    // Keep repeated identical events near their previous position.
    for (let i = 0; i < rows.length; i++) {
      if (same(anchor, rows[i]) && (index < 0 || Math.abs(i - previous) < Math.abs(index - previous))) index = i;
    }
  }
  const nodes = rows.map(item => {
    const node = document.createElement("span");
    node.className = "log-line " + (item.kind || "");
    node.dataset.kind = item.kind || "";
    const line = item.text || "";
    const at = search ? line.toLowerCase().indexOf(search) : -1;
    if (at < 0) node.textContent = line;
    else {
      const mark = document.createElement("mark");
      mark.textContent = line.slice(at, at + search.length);
      node.append(line.slice(0, at), mark, line.slice(at + search.length));
    }
    return node;
  });
  output.replaceChildren(...nodes);
  if (index >= 0) output.scrollTop += nodes[index].getBoundingClientRect().top - shift;
}

function renderLogsPayload(data) {
  const source = $("#log-source");
  const options = JSON.stringify(data.options || []);
  if (data.options?.length && source.dataset.options !== options) {
    source.dataset.options = options;
    source.replaceChildren(...data.options.map(item => {
      const option = new Option(item.label, item.value);
      option.dataset.profile = String(item.profile);
      return option;
    }));
  }
  source.value = data.name;
  updateLogCounts(data.counts);
  state.currentLogPath = data.path || "";
  $("[data-open-current-log]").disabled = !data.path || !data.exists;
  $("#log-folder").dataset.openPath = state.currentLogPath;
  $("#log-folder").disabled = !data.path;
  if (document.activeElement !== $("#log-lines")) $("#log-lines").value = data.line_limit || 160;
  const lines = data.lines || [];
  const count = data.shown ?? lines.length;
  const total = data.total ?? count;
  if (data.reset) {
    state.logPages = [];
    $("#logs").scrollTop = 0;
  }
  state.logOlder = data.older || "";
  const page = state.logPages.length + 1;
  $(".log-pages").hidden = !state.logOlder && page === 1;
  $("#log-page").textContent = "Страница " + page;
  $("#log-newer").disabled = page === 1;
  $("#log-newest").hidden = page === 1;
  $("#log-older").disabled = !state.logOlder;
  $("#logs-meta").textContent = [
    data.reset && "Файл изменился. Открыты последние записи",
    "Показано " + count + " из " + total,
    data.modified_at && total && "Запись в файл " + formatDate(data.modified_at),
    total && "Новые записи сверху",
    data.truncated && "Часть строки за пределами 2 МБ пропущена",
  ].filter(Boolean).join(" · ");
  const other = data.options?.find(item => item.value === data.alternate);
  const alternate = $("#log-alternate");
  alternate.hidden = !other;
  if (other) {
    alternate.dataset.source = other.value;
    alternate.textContent = "Есть записи в «" + other.label + "»";
  }
  $("#logs").classList.toggle("log-empty", !lines.length);
  if (lines.length) renderLogLines(lines);
  else $("#logs").textContent = logEmptyText(data, total);
}

async function loadLogs() {
  if (state.activeView !== "logs") return;
  clearTimeout(state.logSearchTimer);
  const request = ++state.logRequest;
  if (activity.showingRuns()) return activity.loadArchive(request);
  const profile = $("#log-profile");
  const source = $("#log-source");
  const profiles = state.diagnostics?.profiles?.items || [];
  const key = state.logProfile || state.launchProfileKey;
  updateLastLogShortcut(profiles);
  const filtering = Boolean($("#log-search").value.trim()) || $("#log-filter").value !== "all";
  $("#log-reset").hidden = !filtering;
  source.value = state.logSource;
  const local = source.selectedOptions[0]?.dataset.profile === "true";
  profile.disabled = !local;
  if (local) {
    const choices = JSON.stringify(profiles.map(p => [p.key, p.label]));
    if (profile.dataset.options !== choices || profile.lastElementChild?.disabled) {
      profile.replaceChildren(...profileOptions(profiles));
      profile.dataset.options = choices;
    }
    if (!profiles.some(p => p.key === key)) {
      profile.add(new Option("Выберите профиль", "", false, true));
      profile.lastElementChild.disabled = true;
      state.logQuery = "";
      $("#logs-meta").textContent = "Профиль не выбран";
      showLogMessage("Для просмотра записей выберите доступный профиль.");
      return;
    }
    profile.value = key;
  } else {
    delete profile.dataset.options;
    profile.replaceChildren(new Option("Общий журнал", ""));
  }
  const params = new URLSearchParams({
    name: state.logSource, filter: $("#log-filter").value || "all",
    search: $("#log-search").value, lines: $("#log-lines").value || "160",
  });
  if (local) params.set("profile_key", key);
  const context = () => JSON.stringify([state.logSource, local ? key : null, params.get("lines")]);
  if (state.logContext !== context()) {
    state.logPages = [];
    state.logContext = context();
  }
  const before = state.logPages.at(-1);
  if (before) params.set("before", before);
  // Keep the file being searched even if another log is written in the meantime.
  const newest = local && !before && !filtering && state.logNewest && ["worker_stdout", "log"].includes(state.logSource);
  if (newest) params.set("newest", "1");
  const query = params.toString();
  if (query !== state.logQuery) {
    $("#logs-meta").textContent = "Читаем журнал…";
    showLogMessage("");
    state.logQuery = query;
  }
  try {
    const data = await api("/api/logs?" + query);
    if (request !== state.logRequest) return;
    const automatic = newest && ["worker_stdout", "log"].includes(data.name);
    if ((!automatic && data.name !== state.logSource) || data.filter !== params.get("filter")) {
      throw new Error("Источник или фильтр изменился. Обновите журнал.");
    }
    if (local && data.profile_key !== key) throw new Error("Не удалось подтвердить профиль журнала.");
    if (automatic && state.logSource !== data.name) {
      state.logSource = data.name;
      state.logContext = context();
      params.set("name", data.name);
      state.logQuery = params.toString();
      $("#logs").scrollTop = 0;
    }
    renderLogsPayload(data);
  } catch (error) {
    if (request !== state.logRequest) return;
    $("#logs-meta").textContent = "Не удалось прочитать журнал";
    showLogMessage(error.message);
  }
}

function formatDate(timestamp) {
  if (!timestamp) return "--";
  try {
    return new Date(Number(timestamp) * 1000).toLocaleString();
  } catch {
    return "--";
  }
}

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

async function refresh(options = {}) {
  // Пока идёт запрос, пропускаем фоновые обновления. Запрос пользователя выполним следом.
  if (state.refreshInFlight) {
    if (!options.silent || options.full || options.fresh) {
      state.refreshQueued = true;
      state.refreshQueuedFull = state.refreshQueuedFull || Boolean(options.full);
      state.refreshQueuedFresh = state.refreshQueuedFresh || Boolean(options.fresh);
    }
    return;
  }
  state.refreshInFlight = true;
  // Only a request started after the action was accepted can confirm its state.
  const accepted = Array.from(state.pendingProfileActions)
    .filter(([, phase]) => phase === "updating").map(([id]) => id);
  const status = $("#refresh-state");
  let useLive = !options.full;
  if (status && !options.silent) {
    status.textContent = "обновление";
    status.classList.add("active");
  }
  try {
    const livePath = options.fresh || accepted.length ? "/api/live?fresh=1" : "/api/live";
    let diag = await api(useLive ? livePath : "/api/diagnostics?fresh=1");
    if (useLive && state.fullDiagnosticsLoaded && diag.profiles?.revision &&
        diag.profiles.revision !== state.diagnostics?.profiles?.revision) {
      // Профили могли изменить в Telegram, даже если их количество осталось прежним.
      diag = await api("/api/diagnostics?fresh=1");
      useLive = false;
    }
    for (const id of accepted) state.pendingProfileActions.delete(id);
    state.lastRefreshAt = Date.now();
    document.documentElement.dataset.connection = "online";
    status?.classList.remove("error");
    if (useLive) {
      const authKeys = ["profile_key", "exists", "local_state_exists", "preferences_exists", "cookies_exists", "needs_recovery", "session_import_required", "session_validation"];
      const oldBrowser = state.diagnostics?.browser_profile || {};
      const newBrowser = diag.browser_profile || {};
      if (state.fullDiagnosticsLoaded && authKeys.some((key) => JSON.stringify(oldBrowser[key]) !== JSON.stringify(newBrowser[key]))) {
        state.refreshQueued = true;
        state.refreshQueuedFull = true;
      }
      const merged = {
        ...(state.diagnostics || {}),
        ...diag,
        profiles: { ...(state.diagnostics?.profiles || {}), ...(diag.profiles || {}) },
        browser_profile: { ...(state.diagnostics?.browser_profile || {}), ...(diag.browser_profile || {}) },
      };
      if (!state.fullDiagnosticsLoaded) {
        merged.health = pendingHealth();
        state.refreshQueued = true;
        state.refreshQueuedFull = true;
      }
      state.diagnostics = merged;
      renderLiveStatus(merged, { full: true });
      renderOverviewSummary(merged);
    } else {
      renderDiagnostics(diag);
    }
    renderProfileSelectors(state.diagnostics || diag);
    if (state.activeView === "overview") await loadHomeProfile();
    if (state.activeView === "logs") {
      await loadLogs();
    }
    if (status) {
      status.textContent = `${useLive ? "актуально" : "обновлено"} ${new Date().toLocaleTimeString()}`;
      status.classList.remove("active");
      if (!useLive) flashChange(status);
    }
  } catch (error) {
    document.documentElement.dataset.connection = "offline";
    if (!options.silent) toast(error.message);
    if (status) {
      const ageSeconds = state.lastRefreshAt ? Math.max(0, Math.round((Date.now() - state.lastRefreshAt) / 1000)) : 0;
      status.textContent = ageSeconds ? `нет связи · данные ${formatDuration(ageSeconds)} назад` : "нет связи с backend";
      status.classList.remove("active");
      status.classList.add("error");
    }
    throw error;
  } finally {
    state.refreshInFlight = false;
    if (state.refreshQueued) {
      state.refreshQueued = false;
      const full = state.refreshQueuedFull;
      const fresh = state.refreshQueuedFresh;
      state.refreshQueuedFresh = false;
      state.refreshQueuedFull = false;
      refresh({ full, fresh, silent: !full }).catch((error) => toast(error.message));
    }
  }
}

async function loadFullDiagnostics(options = {}) {
  if (state.fullDiagnosticsLoaded && !options.force) return;
  await refresh({ full: true, silent: Boolean(options.silent) });
}

function confirmAction({ title, message, confirmLabel = "Продолжить", danger = true }) {
  const dialog = $("#confirm-dialog");
  if (!dialog || typeof dialog.showModal !== "function") {
    return Promise.resolve(window.confirm(`${title}\n\n${message}`));
  }
  // close приходит после снятия open. До этого момента ответ всё ещё
  // относится к первому действию, даже если окно уже скрылось.
  if (dialog.open || dialog.dataset.confirming) return Promise.resolve(false);
  $("#confirm-title").textContent = title;
  $("#confirm-message").textContent = message;
  const accept = $("#confirm-accept");
  accept.textContent = confirmLabel;
  accept.className = `btn ${danger ? "danger" : "primary"}`;
  return new Promise((resolve) => {
    dialog.returnValue = "";
    dialog.showModal();
    dialog.dataset.confirming = "true";
    dialog.onkeydown = (event) => {
      // Горячие клавиши основной страницы не должны менять контекст подтверждения.
      event.stopPropagation();
      if (event.key === "F5" || (event.ctrlKey && (/^[1-8lr]$/i.test(event.key) || ["KeyR", "KeyL"].includes(event.code)))) event.preventDefault();
    };
    dialog.addEventListener("close", () => {
      delete dialog.dataset.confirming;
      dialog.onkeydown = null;
      const notice = $("#toast");
      if (notice?._pendingMessage != null) toast(notice._pendingMessage);
      resolve(dialog.returnValue === "confirm");
    }, { once: true });
  });
}

const ACTION_CONFIRMATIONS = {
  stop_all: {
    title: "Остановить всё?",
    message: "Текущая отправка остановится, ожидающие заявки отменятся, бот Telegram выключится. Расписание сохранится.",
    confirmLabel: "Остановить",
  },
  restart_all: {
    title: "Перезапустить всё?",
    message: "Текущий запуск будет прерван, после чего сервисы запустятся заново.",
    confirmLabel: "Перезапустить",
    danger: false,
  },
  stop_worker: {
    title: "Остановить текущую отправку?",
    message: "Остальные профили останутся в очереди. Следующий сможет запуститься автоматически.",
    confirmLabel: "Остановить",
  },
  stop_telegram: {
    title: "Выключить управление из Telegram?",
    message: "Кнопки бота перестанут отвечать до включения. Итоги отправки продолжат приходить автоматически.",
    confirmLabel: "Выключить управление",
  },
  reset_runtime_flags: {
    title: "Сбросить служебные флаги?",
    message: "Будут сняты запросы на паузу и остановку. Настройки и данные профилей не изменятся.",
    confirmLabel: "Сбросить",
  },
};

async function runAction(action) {
  const confirmation = ACTION_CONFIRMATIONS[action];
  if (confirmation && !(await confirmAction(confirmation))) return false;
  const stopping = action === "stop_all" || action === "restart_all";
  const warning = $("#home-stop-error");
  if (stopping) warning.hidden = true;
  let result;
  try {
    result = await api("/api/action", {
      method: "POST",
      body: JSON.stringify({ action }),
    });
  } catch (error) {
    if (stopping) {
      warning.textContent = error.message;
      warning.hidden = false;
      await refresh({ full: true, silent: true }).catch(() => {});
    }
    throw error;
  }
  const worker = result?.worker || result;
  if (action === "stop_all") toast("Работа остановлена. Расписание сохранено.");
  else toast(worker?.queued ? `Добавлено в очередь. Место: ${worker.queue_position}. Запуск начнётся автоматически.` : "Действие выполнено");
  await refresh();
  return true;
}

function renderMaintenanceResult(title, result = {}) {
  const box = $("#maintenance-result");
  if (!box) return;
  const actions = Array.isArray(result.actions) ? result.actions : [];
  const lines = [
    title,
    `Статус: ${result.ok === false ? "требует внимания" : "готово"}`,
    `Профиль: ${result.profile_key || "--"}`,
    `Освобождено: ${formatBytes(result.freed_bytes || 0)}`,
    "",
    ...actions.map((item) => {
      const suffix = item.ok === false ? `ошибка: ${item.error || "неизвестно"}` : `освобождено: ${formatBytes(item.freed_bytes || 0)}`;
      return `${item.name || "действие"}: ${item.ok === false ? "пропущено" : "готово"} · ${suffix}`;
    }),
  ];
  if (!actions.length && result.validation) {
    lines.push(`Главный скрипт: ${result.main_script_exists ? "найден" : "не найден"}`);
    lines.push(`Предварительная проверка: ${result.preflight && result.preflight.ok ? "пройдена" : "нужна проверка"}`);
    lines.push(`Worker: ${result.worker_running ? `запущен, PID ${result.worker_pid}` : "остановлен"}`);
    lines.push(`Код завершения: ${result.exit_code ?? "--"}`);
  }
  if (result.name) lines.push(`Файл: ${result.name}`);
  if (result.profile_key) lines.push(`Профиль: ${result.profile_key}`);
  if (result.restored_count !== undefined) lines.push(`Восстановлено: ${result.restored_count}`);
  if (result.skipped_count !== undefined) lines.push(`Пропущено: ${result.skipped_count}`);
  if (result.size_bytes !== undefined) lines.push(`Размер: ${formatBytes(result.size_bytes)}`);
  if (result.included_count !== undefined) lines.push(`Файлов: ${result.included_count}`);
  if (result.pre_restore_backup && result.pre_restore_backup.name) lines.push(`Копия до восстановления: ${result.pre_restore_backup.name}`);
  if (result.error_count) lines.push(`Предупреждений: ${result.error_count}`);
  if (result.path) lines.push(`Путь: ${result.path}`);
  if (result.error) lines.push(`Ошибка: ${result.error}`);
  if (Array.isArray(result.lines) && result.lines.length) {
    lines.push("", ...result.lines.slice(0, 10));
  }
  if (Array.isArray(result.error_lines) && result.error_lines.length) {
    lines.push("", ...result.error_lines.slice(0, 10));
  }
  if (result.exit_code !== undefined) lines.push(`Код завершения: ${result.exit_code ?? "--"}`);
  if (result.duration_ms !== undefined) lines.push(`Длительность: ${result.duration_ms} мс`);
  if (result.browser_probe) lines.push(`Проверка браузера: ${result.browser_probe.enabled ? "включена" : "выключена"}`);
  box.textContent = lines.join("\n").trim();
  flashChange(box.closest(".panel") || box);
}

function parentPath(path) {
  const normalized = String(path || "").replaceAll("\\", "/");
  const index = normalized.lastIndexOf("/");
  return index > 0 ? normalized.slice(0, index) : normalized;
}

async function runWorkerSelfTestFromButton(button) {
  if (!button) return;
  button.disabled = true;
  try {
    const result = await api("/api/worker-self-test", {
      method: "POST",
      body: JSON.stringify({ no_browser: true }),
    });
    renderMaintenanceResult("Проверка worker", result);
    toast(result.ok ? "Self-test пройден" : "Self-test требует внимания");
    await refresh();
  } catch (error) {
    toast(error.message);
  } finally {
    button.disabled = false;
  }
}

function renderTelegramControls(diag = state.diagnostics || {}) {
  const running = Boolean(diag.telegram_bot?.running);
  const configured = running || Boolean(diag.telegram_ready);
  const home = $('#home-telegram');
  const toggle = $('#telegram-toggle');
  const form = $('#telegram-settings-form');
  const action = running ? 'stop_telegram' : 'start_telegram';
  if (configured) {
    delete home.dataset.goView;
    home.dataset.action = action;
  } else {
    delete home.dataset.action;
    home.dataset.goView = 'services';
  }
  home.textContent = running ? 'Выключить' : configured ? 'Включить' : 'Настроить';
  home.setAttribute('aria-label', home.textContent + ' Telegram');
  $('#home-bot-status').textContent = running ? 'Бот включён' : configured ? 'Бот выключен' : 'Не подключён';
  toggle.hidden = !configured;
  toggle.dataset.action = action;
  toggle.textContent = running ? 'Выключить бота' : 'Включить бота';
  toggle.className = running ? 'btn secondary' : 'btn primary';
  $('#telegram-state').textContent = running ? 'Бот включён' : configured ? 'Бот выключен' : 'Не подключён';
  $('#telegram-state').className = running ? 'badge ok' : 'badge info';
  $('#telegram-guide').textContent = running
    ? 'Кнопки в чате работают. Для изменения настроек выключите бота.'
    : configured ? 'Включите бота для управления из чата. Отчёты приходят и без него.'
    : 'Бот работает, пока компьютер включён. Для настройки нужны токен и ваш Telegram ID.';
  form.querySelector('fieldset').disabled = running || state.telegramBusy || !state.telegramLoaded;
  const save = form.querySelector('[type=submit]');
  save.hidden = running;
  save.disabled = running || state.telegramBusy || !state.telegramLoaded;
  $('#telegram-send-test').hidden = !configured;
  $('#telegram-send-test').disabled = state.telegramBusy || state.telegramDirty || !state.telegramLoaded;
  $('#telegram-reload').disabled = state.telegramBusy;
}

function applyTelegramSettings(data) {
  $('#telegram-admin').value = data.admin_name;
  $('#telegram-admin-ids').value = data.admin_chat_ids.join(', ');
  $('#telegram-ids').value = data.allowed_chat_ids.filter((id) => !data.admin_chat_ids.includes(id)).join(', ');
  $('#telegram-token').value = '';
  $('#telegram-token').placeholder = data.token_configured ? 'Сохранён · оставьте пустым, чтобы не менять' : 'Вставьте токен';
  $('#telegram-token').required = !data.token_configured;
  $('#telegram-setup-help').textContent = data.token_configured
    ? 'Токен сохранён. Чтобы сменить бота, вставьте новый токен.'
    : 'В BotFather отправьте /newbot. Скопируйте полученный токен сюда.';
  $('#telegram-chat-choices').replaceChildren();
  $('#telegram-reload').hidden = true;
  state.telegramRevision = data.revision;
  state.telegramLoaded = true;
  state.telegramDirty = false;
}

async function telegramTask(action) {
  if (state.telegramBusy) return;
  const status = $('#telegram-settings-status');
  state.telegramBusy = true;
  renderTelegramControls();
  status.dataset.error = 'false';
  status.textContent = 'Подождите…';
  try {
    status.textContent = await action();
  } catch (error) {
    status.dataset.error = 'true';
    status.textContent = error.message;
    $('#telegram-reload').hidden = false;
  } finally {
    state.telegramBusy = false;
    renderTelegramControls();
  }
}

function loadTelegramSettings() {
  return telegramTask(async () => {
    applyTelegramSettings(await api('/api/telegram/settings'));
    return '';
  });
}

function bindTelegramSettings() {
  const form = $('#telegram-settings-form');
  const choices = $('#telegram-chat-choices');
  const status = $('#telegram-settings-status');
  const token = $('#telegram-token');
  const post = (action, data = {}) => api('/api/telegram/' + action, {
    method: 'POST', body: JSON.stringify(data), timeoutMs: 20000,
  });
  const changed = () => {
    state.telegramDirty = true;
    status.dataset.error = 'false';
    status.textContent = 'Сохраните изменения, чтобы применить их.';
    renderTelegramControls();
  };
  form.addEventListener('input', changed);
  token.addEventListener('input', () => choices.replaceChildren());
  $('#telegram-reload').addEventListener('click', async () => {
    if (!state.telegramDirty || await confirmAction({title: 'Загрузить сохранённые настройки?',
        message: 'Изменения в этой форме будут потеряны.', confirmLabel: 'Загрузить'})) {
      loadTelegramSettings();
    }
  });
  $('#telegram-botfather').addEventListener('click', () => telegramTask(async () => {
    await post('botfather');
    return 'В BotFather отправьте /newbot для создания или /mybots для редактирования.';
  }));
  $('#telegram-check').addEventListener('click', () => telegramTask(async () => {
    const data = await post('check', {token: token.value.trim()});
    return 'Токен принят: ' + data.name + ' (@' + data.username + ').';
  }));
  $('#telegram-send-test').addEventListener('click', async () => {
    const confirmed = await confirmAction({title: 'Отправить проверку всем?',
      message: 'Все сохранённые получатели получат тестовое сообщение в Telegram. TikTok не запустится.',
      confirmLabel: 'Отправить тест', danger: false});
    if (confirmed) telegramTask(async () => {
      const result = await post('test');
      return 'Тест доставлен в чаты Telegram: ' + result.delivered_count + '.';
    });
  });
  $('#telegram-discover').addEventListener('click', () => telegramTask(async () => {
    choices.replaceChildren();
    const chats = await post('chats', {token: token.value.trim()});
    chats.forEach((chat) => {
      const row = document.createElement('div');
      row.className = 'telegram-choice';
      const name = document.createElement('span');
      name.textContent = [chat.name, chat.username && '@' + chat.username, chat.id].filter(Boolean).join(' · ');
      row.append(name);
      const roles = [['#telegram-admin-ids', 'Администратор'], ['#telegram-ids', 'Пользователь']];
      roles.forEach(([field, role]) => {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'btn secondary';
        button.textContent = role;
        button.addEventListener('click', () => {
          for (const [selector] of roles) {
            const ids = $(selector).value.split(/[,;\s]+/).filter(id => id && id !== String(chat.id));
            if (selector === field) ids.push(String(chat.id));
            $(selector).value = ids.join(', ');
          }
          row.remove();
          changed();
        });
        row.append(button);
      });
      choices.append(row);
    });
    return chats.length ? 'Выберите роль и сохраните настройки.' : 'Нажмите «Начать» в своём боте и повторите поиск.';
  }));
  form.addEventListener('submit', (event) => {
    event.preventDefault();
    if (form.querySelector('fieldset').disabled) return;
    telegramTask(async () => {
      const saved = await post('settings', {token: token.value.trim(), revision: state.telegramRevision,
        admin_name: $('#telegram-admin').value.trim(), admin_chat_ids: $('#telegram-admin-ids').value,
        allowed_chat_ids: $('#telegram-ids').value});
      applyTelegramSettings(saved);
      await refresh({ full: true });
      return 'Сохранено. Нажмите «Включить бота», затем «Начать» в чате.';
    });
  });
}

function activateView(view, logSource = null) {
  const previous = state.activeView;
  if (view !== "logs") {
    ++state.logRequest;
    clearTimeout(state.logSearchTimer);
  }
  if (view !== "protection") {
    clearRecoveryResult();
    $("#protection-restore-phrase").value = "";
    $("#protection-file").value = "";
  }
  if (state.uiMode === "simple" && isAdvancedView(view)) {
    view = "overview";
  }
  state.activeView = view;
  document.documentElement.dataset.currentView = view;
  const navButton = $(`.nav-item[data-view="${view}"]`);
  $$(".nav-item").forEach((item) => {
    item.classList.toggle("active", item === navButton);
    if (item === navButton) item.setAttribute("aria-current", "page");
    else item.removeAttribute("aria-current");
  });
  if (navButton && navButton.parentElement.scrollHeight > navButton.parentElement.clientHeight) {
    navButton.scrollIntoView({block: "nearest", inline: "nearest"});
  }
  $$(".view").forEach((node) => node.classList.toggle("active", node.id === `view-${view}`));
  if (view !== previous) window.scrollTo({top: 0, behavior: "instant"});
  $("#page-title").textContent = navButton ? navButton.textContent.trim() : "TikTok Heart";
  if (["browser", "profiles", "services"].includes(view)) {
    loadFullDiagnostics().catch((error) => toast(error.message));
  }
  const contextProfile = previous === "profiles" ? state.selectedProfileKey
    : previous === "browser" ? $("#bot-profile").value
    : previous === "messages" ? state.messageScope
    : previous === "overview" ? state.launchProfileKey : null;
  if (view === "diagnostics") {
    if (!state.diagnosticBusy && contextProfile) state.diagnosticProfileKey = contextProfile;
    loadAppChecks().catch(error => toast(error.message));
    loadCheckHistory();
  }
  if (view === "messages") {
    loadMessages().catch((error) => toast(error.message));
  }
  if (view === "overview") loadHomeProfile().catch(error => toast(error.message));
  if (view === "protection") loadProtection().catch((error) => toast(error.message));
  if (view === "services" && !state.telegramDirty) {
    loadTelegramSettings();
  }
  if (view === "services") updates.showVersion(state.diagnostics?.app?.version);
  if (view === "logs") {
    if (previous !== "logs") {
      state.logProfile = previous === "diagnostics" ? state.diagnosticProfileKey : contextProfile || state.launchProfileKey;
      activity.selectTab(logSource === "runs");
      activity.resetFilters();
      state.logSource = logSource === "runs" ? "worker_stdout" :
        logSource || (state.logProfile || state.launchProfileKey ? "worker_stdout" : "launcher_log");
      state.logNewest = state.logSource === "worker_stdout";
      $("#log-search").value = "";
      $("#log-filter").value = "all";
      state.logQuery = "";
      state.logPages = [];
    }
    loadLogs().catch(error => toast(error.message));
  }
}

function checkGroup(item) {
  if (item.blocking) return "blocked";
  if (item.status === "unknown") return "unknown";
  if (item.status === "warning" || item.status === "error") return "attention";
  if (item.key === "delivery" && item.outcome) return "attempt";
  return "normal";
}

function renderDiagnosticRows(checks, historical) {
  const actions = {browser: "К настройкам входа", profiles: "Открыть профиль", messages: "Настроить текст",
    services: "Открыть управление", logs: "Открыть журнал", protection: "Открыть защиту", overview: "На главную", mode: "Показать режим"};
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

async function loadAppChecks(mode = "preview") {
  if (state.diagnosticBusy) return;
  const run = mode !== "preview";
  const request = ++state.diagnosticRequest;
  const key = state.diagnosticProfileKey || state.launchProfileKey || "";
  state.diagnosticProfileKey = key || null;
  // An archive can be opened before the preview returns and cancels that response.
  // Keep the live selector in sync before displaying the new profile's history.
  if ($("#diagnostic-profile").value !== key) {
    renderDiagnosticProfiles(state.diagnostics?.profiles?.items || [], key);
  }
  if (run) state.diagnosticBusy = true;
  state.diagnosticReport = null;
  state.diagnosticHistoryLimit = 5;
  $("#diagnostic-current").hidden = true;
  $(".diagnostic-toolbar").dataset.kind = "loading";
  renderCheckHistory();
  $("#diagnostic-results").replaceChildren();
  $("#diagnostic-meta").textContent = "";
  $("#diagnostic-timing").hidden = true;
  $("#diagnostic-timing").textContent = "";
  $("#diagnostic-test-result").textContent = "";
  $("#diagnostic-copy").disabled = true;
  for (const id of ["diagnostic-run", "diagnostic-self-test", "diagnostic-profile"]) $("#" + id).disabled = run;
  $("#diagnostic-summary").textContent = mode === "self-test" ? "Выполняется самотест запуска. Подождите…" : "Проверяем приложение…";
  try {
    const report = await api(run ? `/api/checks/${mode}` : `/api/checks?profile_key=${encodeURIComponent(key)}`,
      run ? {method: "POST", body: JSON.stringify({profile_key: key}), timeoutMs: 110000} : {});
    if (request !== state.diagnosticRequest) return;
    renderAppChecks(report);
    if (run) loadCheckHistory();
  } catch (error) {
    if (request === state.diagnosticRequest) {
      $(".diagnostic-toolbar").dataset.kind = "warning";
      $("#diagnostic-summary").textContent = `Проверку не удалось завершить: ${error.message}`;
      $("#diagnostic-meta").textContent = "Предыдущие результаты доступны в журнале проверок.";
    }
  } finally {
    if (run) state.diagnosticBusy = false;
    if (request === state.diagnosticRequest) {
      for (const id of ["diagnostic-run", "diagnostic-self-test", "diagnostic-profile"]) $("#" + id).disabled = false;
      renderCheckHistory();
    }
  }
}

async function loadCheckHistory() {
  const request = ++state.diagnosticHistoryRequest;
  try {
    const history = await api('/api/checks/history');
    if (request !== state.diagnosticHistoryRequest) return;
    state.diagnosticHistory = history;
    state.diagnosticHistoryError = "";
  } catch {
    if (request !== state.diagnosticHistoryRequest) return;
    state.diagnosticHistory = [];
    state.diagnosticHistoryError = "Не удалось прочитать историю. Текущий результат можно скопировать отдельно.";
  }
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
  if (!current?.profile_key || state.diagnosticHistoryError || !Number.isFinite(current.checked_at)) return;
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
  const items = state.diagnosticHistory.map((report, index) => ({report, index})).filter(item => item.report.profile_key === key);
  renderCheckComparison(state.diagnosticReport, items);
  $("#diagnostic-more").hidden = items.length <= state.diagnosticHistoryLimit;
  $("#diagnostic-history").innerHTML = items.slice(0, state.diagnosticHistoryLimit).map(({report, index}) => `
    <button class="history-entry" data-check-history="${index}"
      ${!$("#diagnostic-current").hidden && (report === state.diagnosticReport ||
        (report.report_id && report.report_id === state.diagnosticReport?.report_id)) ? 'aria-current="true"' : ""}
      ${state.diagnosticBusy ? "disabled" : ""}>
      <strong>${report.kind === "self_test" ? "Самотест" : "Проверка"}</strong>
      <span class="hint">${escapeHtml(formatDate(report.checked_at))}</span>
      <span>${escapeHtml(report.summary || "Открыть результат")}</span>
    </button>`).join("") || state.diagnosticHistoryError || "Проверок пока нет.";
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
  $("#diagnostic-more").addEventListener("click", () => {
    state.diagnosticHistoryLimit += 5;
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
      const report = state.diagnosticHistory[Number(history.dataset.checkHistory)];
      if (report && report.profile_key === state.diagnosticProfileKey) {
        ++state.diagnosticRequest;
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

function renderWorkerQueue(queue, stopping = false) {
  const box = $("#worker-queue-list");
  if (!box) return;
  box.classList.add("worker-queue-list");
  const current = queue.current;
  const entries = queue.waiting || [];
  const held = queue.awaiting_login || [];
  const profileItems = state.diagnostics?.profiles?.items;
  const profiles = new Map((profileItems || []).filter(Boolean).map(profile => [profile.key, profile]));
  const names = distinctProfileNames([...profiles.values()]);
  const queueName = item => {
    const name = names.get(item.profile);
    return name && name !== (profiles.get(item.profile)?.label || item.profile) ? name : item.label || item.profile;
  };
  const heldReason = (item) => {
    if (!profileItems) return "Загрузка профилей…";
    const profile = profiles.get(item.profile);
    if (!profile) return "Профиль недоступен";
    if (!item.can_resume) return "";
    if (!profile.enabled) return "Профиль отключён";
    if (profile.duplicate_targets) return "Адресаты повторяются";
    return stopping ? "Остановка…" : queue.paused ? "На паузе" : "";
  };
  const dryRun = Boolean(state.diagnostics?.state?.dry_run);
  $(".queue-help").hidden = Boolean(current || entries.length || held.length || stopping || queue.error || queue.paused);
  const summary = [];
  if (queue.error) summary.push(queue.error);
  else if (stopping) summary.push("Остановка ещё не завершена.");
  else {
    if (queue.paused) summary.push("Отправка на паузе. Ожидающие профили сохранены.");
    else if (current) summary.push(`Сейчас: ${queueName(current)}.`);
    if (entries.length) summary.push(`Ожидают запуска: ${entries.length}.`);
    const loginCount = held.filter(item => !item.can_resume && profiles.has(item.profile)).length;
    const readyCount = held.filter(item => item.can_resume && !heldReason(item)).length;
    const blockedCount = held.length - loginCount - readyCount;
    if (!profileItems && held.length) summary.push("Загрузка профилей…");
    if (loginCount) summary.push(`Ждут входа: ${loginCount}.`);
    if (readyCount) summary.push(`Можно продолжить: ${readyCount}.`);
    if (profileItems && blockedCount) summary.push(`Приостановлено: ${blockedCount}.`);
    if (!summary.length) summary.push("Нет ожидающих запусков");
  }
  const statusLine = $("#worker-queue-status");
  statusLine.classList.add("worker-queue-summary");
  statusLine.classList.toggle("error", Boolean(queue.error));
  setPlainText("#worker-queue-status", summary.join(" "));
  $("#worker-queue-clear").dataset.cancelToken = queue.cancel_token || "";
  $("#worker-queue-clear").hidden = Boolean(queue.error) || (!entries.length && !held.length);
  $("#worker-queue-pause").hidden = stopping || Boolean(queue.error) || (!entries.length && !held.length && !current && !queue.paused);
  $("#worker-queue-pause").textContent = queue.paused ? "Продолжить отправку" : "Пауза отправки";
  const resume = $("#worker-queue-resume");
  resume.hidden = !entries.length || Boolean(current || queue.paused || stopping || queue.error || !queue.resume_token);
  resume.dataset.resumeToken = queue.resume_token || "";
  // Сохраняем фокус на неизменившихся кнопках и не повторяем эффект при автообновлении.
  const previous = new Map(Array.from(box.children, row => [row.dataset.job, row]));
  const rows = [];
  const profileLink = (item, text) => {
    const link = document.createElement("button");
    link.type = "button";
    link.className = "queue-profile-link";
    link.textContent = text;
    link.disabled = !profiles.has(item.profile);
    link.dataset.queueProfile = item.profile;
    link.title = !profileItems ? "Загрузка профилей…" : link.disabled ? "Профиль недоступен" : "Показать адресатов";
    return link;
  };
  const put = (row, key) => {
    row.dataset.job = key;
    const old = previous.get(key);
    if (old?.isEqualNode(row)) {
      rows.push(old);
      previous.delete(key);
    } else rows.push(row);
  };
  if (current) {
    const row = document.createElement("div");
    row.className = "worker-queue-row current";
    const name = document.createElement("strong");
    name.append(profileLink(current, queueName(current)));
    const status = document.createElement("span");
    status.className = stopping || queue.paused ? "badge warn" : "badge ok";
    status.textContent = stopping ? "Остановка…" : queue.paused ? "На паузе" : dryRun ? "Проверка" : "Выполняется";
    row.append(name, status);
    put(row, "current:" + current.profile);
  }
  for (const item of [...entries, ...held]) {
    const needsLogin = held.includes(item);
    const row = document.createElement("div");
    row.className = "worker-queue-row";
    const title = document.createElement("span");
    const label = queueName(item);
    const actions = document.createElement("div");
    actions.className = "worker-queue-actions";
    const reason = needsLogin ? heldReason(item) : "";
    const status = reason || (item.can_resume ? "Можно продолжить" : "Нужен вход");
    title.append(profileLink(item, needsLogin ? `${label} · ${status}` : `${item.position}. ${label}`));
    const created = new Date(Number(item.created_at) * 1000);
    if (created.getTime() > 0) {
      const time = document.createElement("time");
      time.dateTime = created.toISOString();
      time.textContent = "В очереди с " + created.toLocaleString("ru-RU", {
        day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit"
      });
      title.append(time);
    }
    if (needsLogin) {
      const action = document.createElement("button");
      action.className = "btn secondary mini";
      action.textContent = item.can_resume ? "Продолжить" : "Войти в TikTok";
      action.disabled = Boolean(queue.error || reason);
      if (item.can_resume) {
        action.dataset.profileAction = "start";
        action.dataset.profileKey = item.profile;
        action.dataset.launchRevision = profiles.get(item.profile)?.launch_revision || "";
      } else {
        action.addEventListener("click", () => {
          if (state.loginInProgress) { toast("Сначала завершите или отмените вход."); return; }
          $("#bot-profile").value = item.profile;
          activateView("browser");
          loadSelectedBrowserProfile().catch(error => toast(error.message));
        });
      }
      actions.append(action);
    }
    const cancel = document.createElement("button");
    cancel.className = "btn secondary mini";
    cancel.textContent = "Отменить";
    cancel.title = `Отменить ожидание для профиля ${label}`;
    cancel.addEventListener("click", async () => {
      try {
        await api('/api/worker-queue/cancel', { method: 'POST', body: JSON.stringify({ profile: item.profile, cancel_token: item.cancel_token }) });
        await refresh();
      } catch (error) { toast(error.message); }
    });
    actions.append(cancel);
    row.append(title, actions);
    put(row, "pending:" + item.profile + ":" + item.cancel_token);
  }
  for (const old of previous.values()) old.remove();
  const animate = box.offsetWidth && !document.hidden && !matchMedia("(prefers-reduced-motion: reduce)").matches;
  for (const [index, row] of rows.entries()) {
    if (box.children[index] === row) continue;
    const changed = !row.isConnected;
    box.insertBefore(row, box.children[index] || null);
    if (animate && changed) {
      row.animate([{backgroundColor: "var(--blue-soft)"}, {backgroundColor: "transparent"}], {duration: 300, easing: "ease-out"});
    }
  }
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
    state.loginProfile = active ? key || state.loginProfile : null;
    select.disabled = active;
    if (state.loginProfile && select.value !== state.loginProfile && select.options.length) {
      select.value = state.loginProfile;
      loadSelectedBrowserProfile().catch(error => toast(error.message));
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
      const result = await api('/api/login/start', { method: 'POST', body: JSON.stringify({
        profile: key, method: button.dataset.loginMethod,
      }) });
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
      show(await api('/api/login/input', { method: 'POST', body: JSON.stringify({ id: loginId, value }) }));
    } catch (error) { $("#simple-login-status").textContent = error.message; }
  });
  for (const action of ["check", "refresh", "cancel", "request_code"]) {
    $(`#simple-login-${action}`).addEventListener("click", async () => {
      try {
        $("#simple-login-value").value = "";
        show(await api(`/api/login/${action}`, { method: 'POST', body: JSON.stringify({ id: loginId }) }));
      } catch (error) { $("#simple-login-status").textContent = error.message; }
    });
  }
  setLoginBusy(Boolean(loginId));
  if (loginId) poll();
}

function bindNavigation() {
  $$(".nav-item").forEach((button) => {
    button.addEventListener("click", () => activateView(button.dataset.view));
  });
}

function bindActions() {
  $("#targets-list").addEventListener("input", event => {
    const field = event.target.closest("[data-streak-input]");
    if (!field) return;
    field.closest(".target-actions").querySelector(".streak-draft").hidden =
      field.valueAsNumber === Number(field.defaultValue);
  });
  for (const [id, destination] of [["home-next-step", null], ["home-open-queue", "queue"],
    ["home-messages", "messages"], ["home-targets", "targets"]]) {
    $("#" + id).addEventListener("click", event => {
      openHomeDestination(destination || event.currentTarget.dataset.destination).catch(error => toast(error.message));
    });
  }
  $("#home-edit-schedule").addEventListener("click", () => {
    activateView("services");
    $("#schedule-enabled").focus({preventScroll: true});
    $(".schedule-panel").scrollIntoView({block: "center"});
  });
  $("#launch-profile").addEventListener("change", () => {
    state.launchProfileKey = $("#launch-profile").value;
    clearHomeProfile();
    renderProfileSelectors(state.diagnostics || {});
    loadHomeProfile().catch(error => toast(error.message));
  });
  $("#launch-selected").addEventListener("click", async () => {
    const button = $("#launch-selected");
    const key = state.launchProfileKey;
    if (!key || profileActionPending("start", key)) return;
    const dryRun = button.dataset.dryRun === "true";
    markPendingLaunch(button);
    let result;
    try {
      const request = postProfileAction({action: "start", profile_key: key, launch_revision: button.dataset.launchRevision});
      renderHomeQueue();
      result = await request || {};
    } catch (error) {
      toast(error.message);
    }
    if (result) {
      const notice = result.queued ? `${dryRun ? "Проверка в очереди" : "В очереди"}: место ${result.queue_position}`
        : dryRun ? "Проверка запущена. Сообщения не отправляются." : "Отправка запущена";
      toast(key === state.launchProfileKey ? notice : `${key} · ${notice}`);
      try { await refresh(); }
      catch { if (key === state.launchProfileKey) clearHomeProfile("Не удалось обновить состояние. Проверьте запуск."); }
    } else if (key === state.launchProfileKey) {
      await loadHomeProfile();
    }
  });
  $("#message-scope").addEventListener("change", async () => {
    if (await selectMessageScope($("#message-scope").value)) {
      await loadMessages().catch(error => toast(error.message));
    }
  });
  $("#message-use-shared").addEventListener("click", async () => {
    if (!state.messageScope) return;
    if (!await confirmAction({title: "Вернуть общий набор?", message: "Свой текст этого профиля будет заменён общим набором.", confirmLabel: "Вернуть общий набор"})) return;
    setMessageControls(true);
    try {
      const result = await api('/api/profile-messages', {method:'POST', body:JSON.stringify({profile_key:state.messageScope, revision:state.messageRevision, use_shared:true})});
      displayMessages(result);
      toast("Профиль использует общий набор");
    } catch (error) { toast(error.message); }
    finally { setMessageControls(false); }
  });
  document.addEventListener("click", async event => {
    const button = event.target.closest('[data-remove-target]');
    if (!button) return;
    const profile = state.diagnostics?.profiles?.items?.find(p => p.key === button.dataset.profileKey);
    const index = Number(button.dataset.removeTarget);
    const target = profile?.targets?.[index];
    if (!target) return;
    const profileName = distinctProfileNames(state.diagnostics.profiles.items).get(profile.key);
    if (!await confirmAction({title: "Удалить адресата?", message: `Убрать ${target.name} из профиля ${profileName}? История сохранится.`, confirmLabel: "Удалить", danger:true})) return;
    try {
      await api('/api/target-action', {method:'POST', body:JSON.stringify({action:'remove', profile_key:profile.key, index, target_name:target.name, profile_url:target.url || null})});
      await refresh({full:true}); toast("Адресат удалён");
    } catch(error) { toast(error.message); }
  });
  bindProtection();
  $("#worker-queue-clear").addEventListener("click", async () => {
    try {
      await api('/api/worker-queue/cancel', { method: 'POST', body: JSON.stringify({cancel_token: $("#worker-queue-clear").dataset.cancelToken}) });
      toast("Ожидающие запуски отменены. Текущая отправка продолжается.");
      await refresh();
    } catch (error) { toast(error.message); }
  });
  $("#worker-queue-resume").addEventListener("click", async (event) => {
    const button = event.currentTarget;
    button.disabled = true;
    try {
      await api('/api/worker-queue/resume', { method: 'POST', body: JSON.stringify({resume_token: button.dataset.resumeToken}) });
      toast("Очередь продолжена.");
    } catch (error) { toast(error.message); }
    finally {
      button.disabled = false;
      refresh().catch(error => toast(error.message));
    }
  });
  bindSimpleLogin();
  bindTelegramSettings();
  $("#profile-search").addEventListener("input", filterProfileList);
  $("#profile-search-clear").addEventListener("click", () => {
    $("#profile-search").value = "";
    filterProfileList();
    $("#profile-search").focus();
  });
  $("#create-profile-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const button = form.querySelector("button");
    const status = $("#profile-create-status");
    const name = $("#new-profile-key").value;
    const selected = state.selectedProfileKey;
    status.textContent = "";
    button.disabled = true;
    try {
      const result = await api("/api/profile-action", { method: "POST", body: JSON.stringify({ action: "create", profile_key: name.trim() }) });
      if ($("#new-profile-key").value === name) {
        form.reset();
        if (state.activeView === "profiles" && state.selectedProfileKey === selected) state.selectedProfileKey = result.key;
      }
      await refresh({ full: true });
      toast(`Профиль ${result.key} создан. Добавьте адресата и войдите в TikTok.`);
    } catch (error) {
      if ($("#new-profile-key").value === name) status.textContent = error.message;
      else toast(`Профиль ${name.trim()}. ${error.message}`);
    }
    finally { button.disabled = false; }
  });

  $("#add-target-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const button = form.querySelector("button");
    const status = $("#target-create-status");
    const profileKey = form.dataset.profile;
    if (!profileKey || profileKey !== state.selectedProfileKey) { status.textContent = "Сначала создайте или выберите профиль."; return; }
    const name = $("#new-target-name").value;
    const url = $("#new-target-url").value;
    status.textContent = "";
    button.disabled = true;
    try {
      await api("/api/target-action", { method: "POST", body: JSON.stringify({ action: "add", profile_key: profileKey, target_name: name.trim(), profile_url: url.trim() }) });
      if (form.dataset.profile === profileKey && name === $("#new-target-name").value && url === $("#new-target-url").value) form.reset();
      const saved = targetDrafts.get(profileKey);
      if (saved?.name === name && saved.url === url) targetDrafts.delete(profileKey);
      await refresh({ full: true });
      toast(`Адресат добавлен в профиль ${profileKey}.`);
    } catch (error) {
      if (form.dataset.profile === profileKey) status.textContent = error.message;
      else toast(`Профиль ${profileKey}. ${error.message}`);
    }
    finally { button.disabled = false; }
  });

  $("#profile-import-shortcut").addEventListener("click", () => {
    if (state.loginInProgress) { toast("Сначала завершите или отмените вход."); return; }
    if (!state.selectedProfileKey) { toast("Сначала выберите профиль"); return; }
    $("#bot-profile").value = state.selectedProfileKey;
    activateView("browser");
    loadSelectedBrowserProfile().catch((error) => toast(error.message));
  });

  document.addEventListener("click", async (event) => {
    const button = event.target.closest("[data-action]");
    if (!button) return;
    const restoreFocus = document.activeElement === button;
    button.disabled = true;
    try {
      await runAction(button.dataset.action);
    } catch (error) {
      toast(error.message);
    } finally {
      button.disabled = false;
      const focused = document.activeElement;
      if (restoreFocus && button.isConnected &&
          (focused === document.body || focused?.closest("#confirm-dialog:not([open])"))) {
        button.focus({preventScroll: true});
      }
    }
  });

  document.addEventListener("click", async (event) => {
    const button = event.target.closest("[data-profile-select], [data-queue-profile]");
    if (!button) return;
    if (button.dataset.queueProfile) $("#profile-search").value = "";
    state.selectedProfileKey = button.dataset.profileSelect || button.dataset.queueProfile;
    renderProfiles(state.diagnostics || {});
    const recipients = $("#profile-targets");
    const singleColumn = recipients.offsetTop > $("#profiles-list").offsetTop;
    if (singleColumn) recipients.focus();
    else $("#profiles-list .selected [data-profile-select]")?.focus({preventScroll: !button.dataset.queueProfile});
  });

  document.addEventListener("click", (event) => {
    const button = event.target.closest("[data-go-view]");
    if (!button) return;
    activateView(button.dataset.goView);
  });

  document.addEventListener("click", (event) => {
    const button = event.target.closest("[data-open-log-source]");
    if (!button) return;
    activateView("logs", button.dataset.openLogSource);
  });

  document.addEventListener("click", async (event) => {
    const button = event.target.closest("[data-open-kind], [data-open-path], [data-open-current-log]");
    if (!button) return;
    button.disabled = true;
    try {
      let payload = {};
      if (button.hasAttribute("data-open-current-log")) {
        payload = { path: state.currentLogPath };
      } else if (button.dataset.openKind) {
        payload = { kind: button.dataset.openKind };
        if (payload.kind === "browser_profile") {
          payload.bot_profile_key = button.closest("#view-browser") ? $("#bot-profile").value : state.diagnostics?.state?.active_profile;
        }
      } else {
        let targetPath = button.dataset.openPath || "";
        if (button.dataset.openParent === "1") {
          const normalized = targetPath.replaceAll("\\", "/");
          targetPath = normalized.slice(0, normalized.lastIndexOf("/")) || targetPath;
        }
        payload = { path: targetPath };
      }
      const result = await api("/api/open-path", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      toast(`Открыто: ${result.path}`);
    } catch (error) {
      toast(error.message);
    } finally {
      button.disabled = false;
    }
  });

  document.addEventListener("click", async (event) => {
    const button = event.target.closest("[data-copy-path], [data-copy-text]");
    if (!button) return;
    const value = button.dataset.copyText ?? button.dataset.copyPath ?? "";
    const label = button.dataset.copyLabel || (button.dataset.copyText !== undefined ? "Ссылка" : "Путь");
    const success = button.dataset.copyText !== undefined ? `${label} скопирована` : `${label} скопирован`;
    try {
      await navigator.clipboard.writeText(value);
      toast(success);
    } catch {
      toast(value || `${label} недоступна`);
    }
  });

  document.addEventListener("click", async (event) => {
    const button = event.target.closest("[data-export-diagnostics]");
    if (!button) return;
    button.disabled = true;
    try {
      const result = await api("/api/export-diagnostics", {
        method: "POST",
        body: JSON.stringify({ format: button.dataset.exportDiagnostics }),
      });
      toast(`Диагностика экспортирована: ${result.name}`);
      await api("/api/open-path", {
        method: "POST",
        body: JSON.stringify({ path: result.path }),
      });
    } catch (error) {
      toast(error.message);
    } finally {
      button.disabled = false;
    }
  });

  document.addEventListener("click", async (event) => {
    const button = event.target.closest("[data-profile-action]");
    if (!button) return;
    const op = button.dataset.profileAction;
    const key = button.dataset.profileKey;
    if (profileActionPending(op, key)) return;
    try {
      const result = await postProfileAction({
        action: op, profile_key: key,
        pid: button.dataset.pid ? Number(button.dataset.pid) : undefined,
        started_at: button.dataset.startedAt ? Number(button.dataset.startedAt) : undefined,
        launch_revision: button.dataset.launchRevision,
        cancel_token: button.dataset.cancelToken,
      });
      toast(op === "start" ? (result?.queued ? `Профиль в очереди. Место: ${result.queue_position}` : "Запуск начат. Результат появится в журнале.") : op === "stop" ? "Отправка профиля остановлена" : op === "cancel_queue" ? "Ожидание отменено" : op === "set_active" ? "Профиль выбран для расписания" : "Профиль обновлён");
      await refresh({ full: true });
    } catch (error) {
      toast(error.message);
      if (["start", "stop", "cancel_queue"].includes(op)) {
        await refresh({full: true}).catch(refreshError => toast(refreshError.message));
      }
    }
  });

  document.addEventListener("click", async (event) => {
    const button = event.target.closest("[data-target-action]");
    if (!button) return;
    button.disabled = true;
    try {
      let value = 0;
      let streakInput;
      if (button.dataset.unconfirmed === "true") {
        const confirmed = await confirmAction({
          title: "Разрешить новую попытку?",
          message: "Предыдущий результат неизвестен. Проверьте чат TikTok: повторная попытка может создать дубликат. Вы проверили, что сообщение не отправлено?",
          confirmLabel: "Проверил, разрешить",
        });
        if (!confirmed) return;
      }
      if (button.dataset.targetAction === "set_streak") {
        streakInput = button.closest(".target-item")?.querySelector("[data-streak-input]");
        if (!streakInput?.reportValidity()) return;
        value = streakInput.valueAsNumber;
      }
      await api("/api/target-action", {
        method: "POST",
        body: JSON.stringify({
          action: button.dataset.targetAction,
          reviewed_guard: button.dataset.unconfirmed === "true" ? button.dataset.guardRevision : "",
          profile_key: button.dataset.profileKey,
          profile_url: button.closest(".target-item").dataset.profileUrl,
          target_name: button.dataset.targetName,
          value,
        }),
      });
      if (streakInput) {
        streakInput.defaultValue = String(value);
        streakInput.closest(".target-actions").querySelector(".streak-draft").hidden =
          streakInput.valueAsNumber === value;
      }
      toast(streakInput ? `Серия сохранена: ${value}` : "Пауза сброшена");
      await refresh({ full: true });
    } catch (error) {
      toast(error.message);
    } finally {
      button.disabled = false;
    }
  });

  $("#refresh-button").addEventListener("click", () => {
    if (state.activeView === "messages") {
      if (state.messageDirty) toast("Несохранённый текст оставлен в редакторе.");
      else loadMessages({force: true}).catch(error => toast(error.message));
    }
    if (state.activeView === "protection") loadProtection().catch(error => toast(error.message));
    if (state.activeView === "services" && !state.telegramDirty) loadTelegramSettings();
    if (state.activeView === "diagnostics" && !state.diagnosticBusy) {
      loadAppChecks();
      loadCheckHistory();
    }
    const full = state.fullDiagnosticsLoaded || isAdvancedView(state.activeView);
    refresh({ full }).catch((error) => toast(error.message));
  });
  $("#bot-profile").addEventListener("change", () => {
    loadSelectedBrowserProfile().catch((error) => toast(error.message));
  });
  $("#backup-list").addEventListener("change", (event) => {
    if (event.target.closest(".backup-check")) updateSelectedBackupButton();
  });
  $("#refresh-toggle").addEventListener("click", () => {
    state.autoRefresh = !state.autoRefresh;
    $("#refresh-toggle").classList.toggle("on", state.autoRefresh);
    $("#refresh-toggle").textContent = state.autoRefresh ? "Включено" : "Выключено";
  });
  $("#theme-toggle").addEventListener("click", () => {
    applyTheme(state.theme === "dark" ? "light" : "dark");
  });
  $("#mode-toggle").addEventListener("click", () => {
    applyUiMode(state.uiMode === "simple" ? "advanced" : "simple");
  });
  $("#diagnostic-technical-summary").addEventListener("toggle", (event) => {
    if (event.currentTarget.open) {
      loadFullDiagnostics().catch((error) => toast(error.message));
    }
  });

  const editor = $("#message-editor");
  function updateMessageDraft() {
    state.messageDirty = editor.value !== state.messageOriginal;
    $("#message-save").disabled = !state.messageDirty;
    $("#message-editor-state").textContent = state.messageDirty ? "Есть несохранённые изменения" : "Без изменений";
    renderMessagesStats(messageStatsFromText(editor.value));
  }
  editor.addEventListener("input", updateMessageDraft);

  $("#message-save").addEventListener("click", async () => {
    setMessageControls(true);
    try {
      const result = await api(state.messageScope ? "/api/profile-messages" : "/api/message-pool", {
        method: "POST",
        body: JSON.stringify({
          text: $("#message-editor").value,
          profile_key: state.messageScope,
          revision: state.messageRevision,
          backup: true,
          normalize: false,
        }),
      });
      if (state.messageScope) displayMessages(result);
      else {
        state.messageRevision = result.revision;
        state.messageOriginal = editor.value;
        state.messageDirty = false;
        renderMessagesStats(result?.count != null ? result : messageStatsFromText(editor.value));
      }
      $("#message-editor-state").textContent = "Сохранено";
      toast("Сообщения сохранены");
      refresh().catch(error => toast(error.message));
    } catch (error) {
      toast(error.message);
    } finally {
      setMessageControls(false);
    }
  });

  $("#message-normalize").addEventListener("click", async () => {
    const editor = $("#message-editor");
    editor.value = [...new Set(editor.value.split(/\r?\n/).map(line => line.trim()).filter(Boolean))].join("\n");
    updateMessageDraft();
    if (state.messageDirty) $("#message-editor-state").textContent = "Повторы и пустые строки убраны. Нажмите «Сохранить».";
  });

  $("#message-backup").addEventListener("click", async () => {
    setMessageControls(true);
    try {
      await api("/api/message-pool/backup", {
        method: "POST",
        body: JSON.stringify({ text: $("#message-editor").value }),
      });
      toast("Копия списка сообщений создана");
    } catch (error) {
      toast(error.message);
    } finally {
      setMessageControls(false);
    }
  });

  $("#logs-refresh").addEventListener("click", () => loadLogs().catch((error) => toast(error.message)));
  for (const button of $$("#log-older, #log-newer, #log-newest")) {
    button.addEventListener("click", () => {
      if (button.id === "log-older" && state.logOlder) state.logPages.push(state.logOlder);
      else if (button.id === "log-newer") state.logPages.pop();
      else state.logPages = [];
      state.logNewest = false;
      loadLogs().catch(error => toast(error.message));
    });
  }
  for (const button of $$("#log-latest, #log-alternate, #log-reset")) {
    button.addEventListener("click", () => {
      if (button.id === "log-latest") {
        state.logPages = [];
        state.logProfile = button.dataset.profile;
        state.logSource = "worker_stdout";
        state.logNewest = true;
      } else if (button.id === "log-alternate") {
        state.logNewest = false;
        state.logSource = button.dataset.source;
      }
      $("#log-search").value = "";
      $("#log-filter").value = "all";
      $("#logs").scrollTop = 0;
      loadLogs().catch(error => toast(error.message));
    });
  }
  $("#log-source").addEventListener("change", event => {
    state.logNewest = false;
    state.logSource = event.target.value;
    loadLogs().catch(error => toast(error.message));
  });
  $("#log-profile").addEventListener("change", event => {
    state.logProfile = event.target.value;
    loadLogs().catch(error => toast(error.message));
  });
  $("#log-filter").addEventListener("change", () => loadLogs().catch((error) => toast(error.message)));
  $("#log-lines").addEventListener("change", event => {
    event.target.value = Math.max(40, Math.min(900, Math.trunc(Number(event.target.value) || 160)));
    loadLogs().catch(error => toast(error.message));
  });
  $("#log-search").addEventListener("input", () => {
    ++state.logRequest;
    clearTimeout(state.logSearchTimer);
    state.logSearchTimer = setTimeout(() => loadLogs().catch((error) => toast(error.message)), 220);
  });

  for (const input of $$("#schedule-enabled, #schedule-12h")) {
    input.addEventListener("change", () => {
      state.scheduleDirty = true;
      if (!$("#schedule-enabled").checked) $("#schedule-12h").checked = false;
      renderSchedule(state.diagnostics?.worker_schedule || {});
    });
  }
  $("#schedule-save").addEventListener("click", async () => {
    const button = $("#schedule-save");
    if (state.scheduleSaveInFlight) return;
    state.scheduleSaveInFlight = true;
    button.disabled = true;
    const oldText = button.textContent;
    button.textContent = "Сохраняю";
    try {
      $("#schedule-enabled").disabled = $("#schedule-12h").disabled = true;
      const result = await api("/api/schedule", {
        method: "POST",
        body: JSON.stringify({
          enabled: $("#schedule-enabled").checked,
          at_startup: true,
          at_logon: false,
          every_12_hours: $("#schedule-12h").checked,
        }),
      });
      if (result?.busy) {
        toast("Расписание уже сохраняется. Ваши изменения не применены. Повторите позже.");
        return;
      }
      state.scheduleDirty = false;
      toast("Автозапуск сохранён");
      await refresh({fresh: true});
    } catch (error) {
      toast(error.message);
    } finally {
      state.scheduleSaveInFlight = false;
      renderSchedule(state.diagnostics?.worker_schedule || {});
      button.textContent = oldText;
    }
  });

  $("#worker-self-test-button").addEventListener("click", async () => {
    await runWorkerSelfTestFromButton($("#worker-self-test-button"));
  });
  $("#overview-worker-self-test-button").addEventListener("click", async () => {
    await runWorkerSelfTestFromButton($("#overview-worker-self-test-button"));
  });

  $("#auth-backup-button").addEventListener("click", async () => {
    const button = $("#auth-backup-button");
    const key = $("#bot-profile").value;
    button.disabled = true;
    try {
      const result = await api("/api/auth-backup", {
        method: "POST",
        body: JSON.stringify({ bot_profile_key: key }),
      });
      if ($("#bot-profile").value !== key) { toast(`Копия авторизации создана для профиля «${key}».`); return; }
      renderMaintenanceResult("Резервная копия авторизации", result);
      const status = $("#auth-backup-result");
      if (status) {
        status.textContent = `${result.name || "резервная копия"} · ${formatBytes(result.size_bytes || 0)} · файлов: ${result.included_count || 0}`;
        flashChange(status);
      }
      toast(`Копия авторизации создана · ${formatBytes(result.size_bytes || 0)}`);
      if (result.path) {
        await api("/api/open-path", {
          method: "POST",
          body: JSON.stringify({ path: parentPath(result.path) }),
        });
      }
      await loadSelectedBrowserProfile();
    } catch (error) {
      toast(error.message);
    } finally {
      if ($("#bot-profile").value === key) button.disabled = !key;
    }
  });

  $("#project-backup-button").addEventListener("click", async () => {
    const button = $("#project-backup-button");
    button.disabled = true;
    try {
      const result = await api("/api/project-backup", {
        method: "POST",
        body: JSON.stringify({}),
      });
      renderMaintenanceResult("Резервная копия исходников", result);
      toast(`Копия исходников создана · ${formatBytes(result.size_bytes || 0)}`);
      if (result.path) {
        await api("/api/open-path", {
          method: "POST",
          body: JSON.stringify({ path: parentPath(result.path) }),
        });
      }
    } catch (error) {
      toast(error.message);
    } finally {
      button.disabled = false;
    }
  });

  $("#maintenance-button").addEventListener("click", async () => {
    const button = $("#maintenance-button");
    const confirmed = await confirmBrowserAction({
      title: "Очистить кэш и старые копии?",
      message: `Профиль «${$("#bot-profile").value}». Будут удалены ненужные временные данные. Последние резервные копии сохранятся.`,
      confirmLabel: "Очистить",
    });
    if (!confirmed) return;
    button.disabled = true;
    try {
      const result = await api("/api/maintenance", {
        method: "POST",
        body: JSON.stringify({
          bot_profile_key: $("#bot-profile").value,
        }),
      });
      renderMaintenanceResult("Обслуживание", result);
      toast(`Обслуживание завершено · ${formatBytes(result.freed_bytes || 0)}`);
      await refresh();
    } catch (error) {
      toast(error.message);
    } finally {
      button.disabled = false;
    }
  });

  for (const action of ["open", "verify", "cancel"]) {
    $(`#dedicated-login-${action}`).addEventListener("click", async () => {
      const profileKey = $("#bot-profile").value;
      if (!profileKey || state.loginInProgress || state.dedicatedLoginPending.has(profileKey)) return;
      const status = $("#dedicated-login-result");
      const progress = action === "open"
        ? "Открываем TikTok…"
        : action === "verify" ? "Проверяем вход…" : "Отменяем вход…";
      state.dedicatedLoginPending.set(profileKey, progress);
      updateBrowserLoginControls();
      try {
        await api(`/api/dedicated-login/${action}`, {
          method: "POST", body: JSON.stringify({ bot_profile_key: profileKey }),
        });
        if ($("#bot-profile").value !== profileKey) return;
        status.textContent = action === "open"
          ? "Окно входа открыто."
          : action === "verify"
            ? "Вход в TikTok подтверждён."
            : "Вход отменён.";
        state.dedicatedLoginPending.set(profileKey, status.textContent);
        await refresh({full: true});
      } catch (error) {
        if ($("#bot-profile").value !== profileKey) return;
        status.textContent = error.message;
        state.dedicatedLoginPending.set(profileKey, status.textContent);
        // Если Chrome не открылся, отметка начатого входа могла сохраниться.
        if (action === "open") await loadSelectedBrowserProfile().catch(err => toast(err.message));
      } finally {
        state.dedicatedLoginPending.delete(profileKey);
        updateBrowserLoginControls();
      }
    });
  }

  $("#session-import-button").addEventListener("click", async () => {
    const button = $("#session-import-button");
    const key = $("#bot-profile").value;
    const input = $("#session-request");
    const status = $("#session-import-result");
    if (!input.value.trim()) {
      status.textContent = "Сначала скопируйте запрос в Chrome по инструкции выше и вставьте его в поле.";
      input.focus();
      return;
    }
    button.disabled = true;
    status.textContent = "Проверяем вход в отдельном профиле браузера… Дождитесь результата.";
    try {
      const body = JSON.stringify({ request_text: input.value, bot_profile_key: key });
      input.value = "";
      const result = await api("/api/import-chrome-request", { method: "POST", body });
      if ($("#bot-profile").value !== key) return;
      status.textContent = `Вход подтверждён и сохранён в профиле «${result.bot_profile_key}». Можно запускать worker.${result.backup ? " Предыдущая авторизация сохранена в резервной копии." : ""}`;
      toast("Авторизация TikTok сохранена");
      await refresh({full: true});
    } catch (error) {
      if ($("#bot-profile").value === key) status.textContent = error.message;
    } finally {
      if ($("#bot-profile").value === key) button.disabled = !key;
    }
  });

  $("#import-button").addEventListener("click", async () => {
    const button = $("#import-button");
    const confirmed = await confirmBrowserAction({
      title: "Импортировать данные из Chrome?",
      message: "Данные выбранного профиля Chrome будут скопированы в профиль приложения. Текущая авторизация может измениться.",
      confirmLabel: "Импортировать",
      danger: false,
    });
    if (!confirmed) return;
    button.disabled = true;
    try {
      const result = await api("/api/import-chrome", {
        method: "POST",
        body: JSON.stringify({
          chrome_profile_id: $("#chrome-profile").value,
          bot_profile_key: $("#bot-profile").value,
          copy_mode: $("#import-mode").value,
        }),
      });
      const cookies = result.cookies || {};
      const cookieText = cookies.copied ? ` · записей авторизации: ${cookies.kept}/${cookies.before}` : "";
      const modeText = result.copy_mode === "tiktok_session" ? "авторизация TikTok" : "полный профиль";
      const recoveryText = result.pre_import_auth_backup ? " · создана резервная копия" : "";
      const backoffText = result.auth_backoff_preserved ? " · пауза входа сохранена до подтверждения сессии" : "";
      toast(`Импортирована ${modeText} · ${formatBytes(result.size_bytes)}${cookieText}${recoveryText}${backoffText}`);
      await refresh();
    } catch (error) {
      toast(error.message);
    } finally {
      button.disabled = false;
    }
  });

  $("#compact-browser-button").addEventListener("click", async () => {
    const button = $("#compact-browser-button");
    const confirmed = await confirmBrowserAction({
      title: "Очистить кэш профиля?",
      message: "Временные файлы браузера будут удалены. Авторизация и рабочие cookies сохранятся.",
      confirmLabel: "Очистить",
    });
    if (!confirmed) return;
    button.disabled = true;
    try {
      const result = await api("/api/compact-browser", {
        method: "POST",
        body: JSON.stringify({
          bot_profile_key: $("#bot-profile").value,
          filter_cookies: true,
        }),
      });
      const cookies = (result.cookies || [])[0] || {};
      const cookieText = cookies.copied ? ` · cookies ${cookies.kept}/${cookies.before}` : "";
      toast(`Профиль очищен · освобождено ${formatBytes(result.freed_bytes)}${cookieText}`);
      await refresh();
    } catch (error) {
      toast(error.message);
    } finally {
      button.disabled = false;
    }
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
      const result = await api("/api/prune-browser-backups", {
        method: "POST",
        body: JSON.stringify({
          bot_profile_key: $("#bot-profile").value,
          keep_latest: 1,
        }),
      });
      toast(`Старые копии удалены · ${result.removed_count} · освобождено ${formatBytes(result.freed_bytes)}`);
      await loadSelectedBrowserProfile();
    } catch (error) {
      toast(error.message);
    }
  });

  $("#restore-selected-backup-button").addEventListener("click", async () => {
    const button = $("#restore-selected-backup-button");
    const items = selectedBackupItems().filter((item) => item.kind === "auth");
    if (items.length !== 1) {
      toast("Выберите одну копию авторизации для восстановления");
      return;
    }
    if (items[0].valid === false) {
      toast("Эта копия не прошла проверку");
      return;
    }
    const confirmed = await confirmBrowserAction({
      title: "Восстановить авторизацию?",
      message: `Текущая авторизация профиля ${$("#bot-profile").value} будет сохранена в отдельной резервной копии перед восстановлением.`,
      confirmLabel: "Восстановить",
      danger: false,
    });
    if (!confirmed) return;
    button.disabled = true;
    try {
      const result = await api("/api/restore-auth-backup", {
        method: "POST",
        body: JSON.stringify({
          bot_profile_key: $("#bot-profile").value,
          name: items[0].name,
          include_global: false,
        }),
      });
      renderMaintenanceResult("Восстановление авторизации", result);
      toast(`Авторизация восстановлена · файлов: ${result.restored_count || 0}`);
      await loadSelectedBrowserProfile();
      await refresh();
    } catch (error) {
      toast(error.message);
      updateSelectedBackupButton();
    }
  });

  $("#delete-selected-backups-button").addEventListener("click", async () => {
    const button = $("#delete-selected-backups-button");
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
      const result = await api("/api/delete-backups", {
        method: "POST",
        body: JSON.stringify({
          bot_profile_key: $("#bot-profile").value,
          items,
        }),
      });
      toast(`Удалено ${result.removed_count} · освобождено ${formatBytes(result.freed_bytes)}`);
      await loadSelectedBrowserProfile();
    } catch (error) {
      toast(error.message);
      updateSelectedBackupButton();
    }
  });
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

async function loadProtection() {
  const request = ++protectionRequest;
  let data;
  try {
    data = await api('/api/protection');
  } catch (error) {
    if (request !== protectionRequest) return;
    $("#protection-enable").hidden = $("#protection-recovery").hidden = true;
    $("#protection-status").textContent = "Не удалось проверить защиту. Нажмите «Обновить».";
    throw error;
  }
  if (request !== protectionRequest) return;
  const keyId = data.enabled && data.key_available ? data.key_id : null;
  if (protectionKeyId && protectionKeyId !== keyId) {
    clearRecoveryResult();
    $("#protection-recovery-warning").hidden = true;
  }
  protectionKeyId = keyId;
  const running = state.diagnostics?.worker?.running || state.diagnostics?.telegram_bot?.running;
  const disabled = running ? "Защита выключена. Сначала остановите отправку и управление Telegram." : "Защита выключена.";
  $("#protection-status").textContent = data.error || (data.enabled ? (data.problem_profiles ? `Защита требует внимания у ${data.problem_profiles} профилей. Исходные файлы сохранены.` : `Защита включена. Код ключа: ${data.key_id || "—"}.`) : disabled);
  $("#protection-enable").hidden = data.enabled && (!data.problem_profiles || !data.key_available);
  $("#protection-enable").textContent = data.enabled ? "Повторить защиту" : "Включить защиту";
  $("#protection-recovery").hidden = !data.enabled || !data.key_available;
}

function bindProtection() {
  const showRecovery = async () => {
    const button = $("#protection-recovery");
    if (button.disabled || state.activeView !== "protection") return;
    clearRecoveryResult();
    const request = recoveryRequest;
    button.disabled = true;
    try {
      const data = await api('/api/protection/recovery', { method: 'POST', body: '{}' });
      if (request !== recoveryRequest || state.activeView !== "protection") return;
      if (data.key_id && data.key_id !== protectionKeyId) {
        throw new Error("Ключ защиты изменился. Обновите данные и создайте файл восстановления заново.");
      }
      $("#protection-recovery-path").textContent = `Файл сохранён: ${data.path}`;
      $("#protection-phrase").value = data.phrase;
      $("#protection-recovery-result").hidden = false;
      $("#protection-recovery-warning").hidden = true;
    } catch (error) {
      if (request !== recoveryRequest || state.activeView !== "protection") return;
      const warning = $("#protection-recovery-warning");
      warning.textContent = "Не удалось получить данные восстановления. " + error.message;
      warning.hidden = false;
      throw error;
    } finally { button.disabled = false; }
  };
  $("#protection-enable").addEventListener("click", async (event) => {
    const button = event.currentTarget;
    const request = recoveryRequest;
    button.disabled = true;
    try {
      const result = await api('/api/protection/enable', { method: 'POST', body: '{}' });
      const outcome = result.errors?.length
        ? "Не все профили защищены. Проверьте журнал. Исходные файлы сохранены."
        : "Защита включена.";
      let note;
      try {
        await loadProtection();
        if (request === recoveryRequest && !$("#protection-recovery").hidden) await showRecovery();
        note = $("#protection-recovery-result").hidden
          ? "Создайте файл восстановления в разделе «Защита»."
          : "Сохраните файл восстановления и секретную фразу.";
      } catch (error) {
        note = "Для восстановления повторите создание файла. " + error.message;
      }
      try {
        await refresh({ full: true });
      } catch {
        note += " Обновите данные приложения.";
      }
      toast(outcome + " " + note);
    } catch (error) { toast(error.message); }
    finally { button.disabled = false; }
  });
  $("#protection-recovery").addEventListener("click", () => showRecovery().catch((error) => toast(error.message)));
  $("#protection-hide-phrase").addEventListener("click", clearRecoveryResult);
  $("#protection-restore-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const input = $("#protection-restore-phrase");
    const phrase = input.value;
    input.value = "";
    const button = event.currentTarget.querySelector('button');
    button.disabled = true;
    try {
      const file = $("#protection-file").files[0];
      if (!file || file.size > 65536) throw new Error('Выберите небольшой файл восстановления .heart-recovery.');
      const packageData = JSON.parse(await file.text());
      await api('/api/protection/restore', { method: 'POST', body: JSON.stringify({ package: packageData, phrase }) });
      await loadProtection();
      await refresh({ full: true });
      toast("Прежний ключ восстановлен.");
    } catch (error) { toast(error.message); }
    finally { button.disabled = false; }
  });
}

function startAutoRefresh() {
  setInterval(() => {
    if (!state.autoRefresh || document.hidden) return;
    if (Date.now() - state.lastRefreshAt < state.autoRefreshIntervalMs - 1000) return;
    refresh({ silent: true }).catch((error) => toast(error.message));
  }, state.autoRefreshIntervalMs);
}

function homeStatus(tone, value, meta = "") {
  const box = $("#home-status");
  if (box.dataset.tone !== tone) {
    box.dataset.tone = tone;
    const icon = {ready: "m8 12 3 3 5-6", warn: "M12 7v6m0 4h.01", info: "M12 11v5m0-9h.01", wait: "M12 7v5l4 2"};
    $("#home-status-icon").setAttribute("d", icon[tone]);
  }
  setPlainText("#queue-value", value);
  setPlainText("#queue-meta", meta);
}

function renderHomeQueue() {
  const queue = state.homeQueue;
  const status = state.homeReadiness;
  const key = state.launchProfileKey;
  if (!key) return homeStatus("info", "Создайте первый профиль", "Затем войдите в TikTok и добавьте адресата.");
  if (!queue || !status) return homeStatus(status ? "warn" : "info", status?.label || "Проверяем профиль…");
  const deadline = Number(queue.next_send_at || 0) * 1000;
  const remaining = deadline || (queue.next_send_in_s > 0 ? queue.receivedAt + queue.next_send_in_s * 1000 : 0);
  const left = Math.max(0, Math.ceil((remaining - Date.now()) / 1000));
  const ready = Number(queue.ready_count || 0);
  const cooling = Number(queue.cooldown_count || 0);
  const scheduledNow = deadline && !left && cooling;
  if (scheduledNow && !document.hidden && state.activeView === "overview" &&
      (state.homeDeadlineChecked?.key !== key || state.homeDeadlineChecked?.deadline !== deadline)) {
    // Recheck once at this deadline, including with automatic refresh disabled.
    // No launch and no repeated requests if the server still returns this date.
    state.homeDeadlineChecked = {key, deadline};
    loadHomeProfile().catch(error => toast(error.message));
  }
  if (profileActionPending("start", key)) return homeStatus("info", "Запрашиваем запуск…");
  if (status.kind === "warn" || status.kind === "bad") {
    const details = {
      queue: (status.position ? `Место в очереди: ${status.position}. ` : "") + "Продолжите работу в очереди, когда будете готовы.",
      browser: "Подтвердите вход для этого профиля.",
      messages: "Выберите общий набор или добавьте свой текст.",
      profiles: queue.duplicate_targets ? "Проверьте имена и ссылки в профиле."
        : queue.unconfirmed_count ? "Проверьте чат TikTok перед повтором."
        : status.addTarget
          ? "Укажите имя и ссылку на профиль TikTok. Затем проверьте вход в разделе «Браузер»." : "",
      diagnostics: "Не удалось прочитать очередь.",
    };
    return homeStatus("warn", status.label, details[status.action]);
  }
  if (status.running || status.waiting) return homeStatus("info", status.label, "Результат появится после завершения.");
  if (queue.duplicate_targets) return homeStatus("warn", "Адресаты повторяются", "Проверьте имена и ссылки в профиле.");
  if (queue.unconfirmed_count) return homeStatus("warn", "Проверьте чат", "Есть отправка без подтверждения.");
  if (!queue.target_count) return homeStatus("info", "Нет адресата", "Добавьте адресата в профиле.");
  if (status.dryRun) return homeStatus("info", "Проверка без отправки", "Запуск не отправит сообщения в TikTok.");
  if (ready) {
    if (status.enqueue) return homeStatus("info", "Можно добавить в очередь", "Запуск начнётся после предыдущей заявки.");
    const meta = cooling && left ? "Следующая пауза закончится через " + formatDuration(left)
      : ready < queue.target_count ? "Запуск коснётся только доступных адресатов." : "";
    return homeStatus("ready", "Можно отправить", meta);
  }
  if (!left) return homeStatus("info", scheduledNow ? "Пауза истекла" : "Нет данных о времени", "Обновите данные для уточнения.");
  const at = new Date(remaining);
  const day = at.toDateString() === new Date().toDateString() ? "сегодня" : at.toLocaleDateString("ru-RU", {day: "numeric", month: "short"});
  const time = at.toLocaleTimeString("ru-RU", {hour: "2-digit", minute: "2-digit"});
  const when = deadline ? ` · ${day} в ${time}` : "";
  homeStatus("wait", "Через " + formatDuration(left) + when, status.enqueue
    ? "При запуске из очереди время проверится заново." : "Сейчас отправка будет пропущена из-за паузы.");
}

function startQueueClock() {
  window.setInterval(() => {
    if (document.hidden || state.activeView !== "overview") return;
    renderHomeQueue();
  }, 1000);
}

document.addEventListener("visibilitychange", () => {
  if (!document.hidden && state.autoRefresh) {
    refresh({ silent: true }).catch((error) => toast(error.message));
  }
});

function bindShortcuts() {
  document.addEventListener("keydown", async (event) => {
    if (event.altKey || event.isComposing || event.defaultPrevented) return;
    const refreshKey = event.ctrlKey && (event.code === "KeyR" || event.key.toLowerCase() === "r");
    if (event.key === "F5" || (refreshKey && !event.shiftKey)) {
      event.preventDefault();
      if (!event.repeat) $("#refresh-button").click();
      return;
    }
    const searchLogs = event.ctrlKey && !event.shiftKey && (event.code === "KeyL" || event.key.toLowerCase() === "l");
    if (searchLogs || (event.ctrlKey && !event.shiftKey && event.key === "8")) {
      event.preventDefault();
      if (event.repeat) return;
      if (state.uiMode === "simple") applyUiMode("advanced");
      if (searchLogs) activity.selectTab(false);
      activateView("logs");
      if (searchLogs) $("#log-search").focus();
      return;
    }
    if (event.ctrlKey && !event.shiftKey && /^[1-8]$/.test(event.key)) {
      event.preventDefault();
      const item = $$(".nav-item")[Number(event.key) - 1];
      if (item) activateView(item.dataset.view);
      return;
    }
    if (event.ctrlKey && event.shiftKey && event.key.toLowerCase() === "c") {
      event.preventDefault();
      const active = $(".view.active");
      try {
        await navigator.clipboard.writeText(active ? active.innerText : "");
        toast("Раздел скопирован");
      } catch {
        toast("Не удалось скопировать раздел");
      }
      return;
    }
    if (refreshKey && event.shiftKey) {
      event.preventDefault();
      if (!event.repeat) runAction("restart_all").catch((error) => toast(error.message));
      return;
    }
    if (event.ctrlKey && event.key === ".") {
      event.preventDefault();
      runAction("stop_all").catch((error) => toast(error.message));
    }
  });
}

applyTheme(state.theme);
applyUiMode(state.uiMode);
bindNavigation();
bindActions();
activity.bind();
updates.bind();
bindAppChecks();
bindShortcuts();
refresh().catch((error) => toast(error.message));
startAutoRefresh();
startQueueClock();
