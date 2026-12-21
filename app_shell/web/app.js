const state = {
  diagnostics: null,
  autoRefresh: true,
  autoRefreshIntervalMs: 30000,
  lastRefreshAt: 0,
  connectionNotice: "",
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
  refreshWaiters: [],
  staleRecipients: new Set(),
  workerWatch: null,
  activeView: "overview",
  // У редактора, разового запуска и диагностики свой выбор профиля.
  // Расписание читает active_profile на сервере. Его меняет действие set_active.
  selectedProfileKey: null,
  launchProfileKey: null,
  diagnosticProfileKey: null,
  diagnosticBusy: false,
  diagnosticReport: null,
  homeReadiness: null,
  homeQueue: null,
  homeDeadlineChecked: null,
  pendingProfileActions: new Map(),
  unconfirmedLaunches: new Map(),
  messageScope: "",
  messageRevision: null,
  messageRequest: 0,
  homeRequest: 0,
  homePresented: false,
  messageLoaded: false,
  messageDirty: false,
  messageOriginal: "",
  messageHasText: false,
  messageComparison: null,
  messageUnconfirmed: null,
  currentLogPath: "",
  logRequest: 0,
  logProfile: null,
  logSource: "log",
  logQuery: "",
  logSearchTimer: null,
  selectedBrowserProfile: null,
  browserRequest: 0,
  browserSelection: null,
  dedicatedLoginPending: new Map(),
  loginProfile: null,
  loginInProgress: false,
  modeChange: null,
  restarting: false,
  updateEditingLocked: false,
  scheduleSaveInFlight: false,
  scheduleDirty: false,
  fullDiagnosticsLoaded: false,
  telegramLoaded: false,
  telegramBusy: false,
  telegramRevision: null,
  telegramRecipientCount: 0,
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
  // The first connection error already has an inline explanation and retry action.
  if (message === state.connectionNotice && $("#view-overview").matches(".active.startup-error")) return;
  const node = $("#toast");
  if ($("#confirm-dialog")?.open) {
    // Под затемнением уведомление может исчезнуть раньше, чем его увидят.
    node._pendingMessage = message;
    return;
  }
  delete node._pendingMessage;
  node.textContent = message;
  node.classList.add("show");
  node.classList.remove("above-editor");
  if (message === state.connectionNotice && document.activeElement.matches(".view :is(input, textarea, select)")) {
    const field = document.activeElement.getBoundingClientRect();
    const notice = node.getBoundingClientRect();
    if (field.bottom > notice.top - 10 && field.right > notice.left) node.classList.add("above-editor");
  }
  clearTimeout(node._timer);
  node._timer = setTimeout(() => node.classList.remove("show"), 3200);
}

// Only a transport failure can leave previously authorised journal rows visible.
class ConnectionError extends Error {}
class UnconfirmedLaunch extends Error {}

async function api(path, options = {}) {
  const method = String(options.method || "GET").toUpperCase();
  const timeoutMs = Number(options.timeoutMs || (method === "GET" ? 20000 : 180000));
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), Math.max(1000, timeoutMs));
  const { timeoutMs: _timeoutMs, headers = {}, signal, ...fetchOptions } = options;
  const cancel = () => controller.abort();
  if (signal?.aborted) cancel();
  else signal?.addEventListener("abort", cancel, {once: true});
  const requestPath = method === "GET"
    ? `${path}${path.includes("?") ? "&" : "?"}_=${Date.now()}`
    : path;
  try {
    const response = await fetch(requestPath, {
      headers: { "Content-Type": "application/json", ...headers },
      cache: "no-store",
      signal: controller.signal,
      ...fetchOptions,
    });
    if (method === "GET" && [502, 503, 504].includes(response.status) &&
        /^\/api\/(?:logs|log-watch|journal-feed|run-activity)\?/.test(path)) {
      throw new ConnectionError("Приложение временно недоступно. Нажмите «Обновить».");
    }
    const payload = await response.json();
    if (!response.ok || payload.ok === false) {
      const error = new Error(payload.error || "Приложение не смогло выполнить запрос. Обновите данные.");
      error.status = response.status;
      error.restartRequired = payload.restart_required === true;
      if (payload.type === "DamagedSettings") {
        error.settingsFile = payload.settings_file;
        error.settingsRevision = payload.settings_revision;
        error.copies = payload.copies || [];
      }
      throw error;
    }
    return payload.data;
  } catch (error) {
    if (error && error.name === "AbortError") {
      throw new ConnectionError("Приложение долго не отвечает. Обновите данные и проверьте результат.");
    }
    if (error instanceof TypeError) throw new ConnectionError("Нет связи с приложением. Нажмите «Обновить».");
    if (error instanceof SyntaxError) throw new ConnectionError("Не удалось прочитать ответ приложения. Нажмите «Обновить».");
    throw error;
  } finally {
    signal?.removeEventListener("abort", cancel);
    window.clearTimeout(timer);
  }
}

function text(value, fallback = "--") {
  if (value === null || value === undefined || value === "") return fallback;
  return String(value);
}

function setText(selector, value, animate = true) {
  const node = $(selector);
  if (!node) return;
  const next = String(value);
  if (node.textContent === next) return;
  node.textContent = next;
  if (animate) flashChange(node);
}

function setPlainText(selector, value) {
  setText(selector, value, false);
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
  if (schedule?.state === "pending") return "Проверяем…";
  return {unknown: "Нет данных", enabled: "Включён", disabled: "Выключен"}[scheduleState(schedule)];
}

function scheduleIsStale(schedule = {}) {
  if (scheduleState(schedule) !== "enabled" || !schedule.every_12_hours) return false;
  if (schedule.next_run_stale) return true;
  const nextRun = scheduleNextRunTimestamp(schedule);
  return nextRun !== null && nextRun < Date.now() - 60000;
}

function scheduleKind(schedule = {}) {
  if (schedule.state === "pending") return "info";
  if (scheduleState(schedule) !== "enabled" || scheduleIsStale(schedule)) return "warn";
  return "ok";
}

function scheduleShortLabel(schedule = {}) {
  if (scheduleState(schedule) !== "enabled") return scheduleStatusLabel(schedule);
  if (scheduleIsStale(schedule)) return "Проверьте время";
  return compactDateTime(schedule.next_run_time) || "Включён";
}

function scheduleMetaLabel(schedule = {}) {
  if (schedule.state === "pending") return "Читаем расписание Windows";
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
  const nextClass = `status-pill ${kind || ""}`.trim();
  if (node.textContent === label && (node.className === nextClass || node.className === nextClass + " changed")) return;
  node.textContent = label;
  node.title = label;
  node.className = nextClass;
  flashChange(node);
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
  state.staleRecipients.clear();
  for (const notice of $$("[data-needs-refresh]")) {
    notice.textContent = notice.dataset.needsRefresh;
    delete notice.dataset.needsRefresh;
  }
  renderLiveStatus(diag, { full: true });
  renderHealthSignals((diag.health || {}).signals || []);
  renderRecommendations(diag.health || {});
  renderSelectors(diag);
  loadSelectedBrowserProfile(diag.browser_profile).catch((error) => toast(error.message));
  renderProfiles(diag);
  renderDiagnosticsPanel(diag);
  renderOverviewSummary(diag);
}

function displayedWorker(diag) {
  return diag?.worker_queue?.current || (diag?.worker?.running ? diag.worker : null);
}

function watchDisplayedWorker(diag) {
  const worker = displayedWorker(diag);
  const stop = $('[data-action="stop_worker"]');
  const running = Boolean(worker);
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
      if (state.workerWatch !== watch) return;
      if (!result?.changed) {
        // A failed wait is finished too. Rearm on the next ordinary read.
        state.workerWatch = null;
        return;
      }
      watch.exited = true;
      ++state.homeRequest;
      return refresh({fresh: true, silent: true, waitForResult: true});
    })
    .catch(() => {
      // При потере связи следующий обычный запрос заново проверит состояние.
      if (state.workerWatch === watch) state.workerWatch = null;
    });
}

const launchActions = new Set(["restart_worker", "restart_all", "reset_runtime_flags"]);

function renderMode(diag, dryRun) {
  const change = state.modeChange;
  for (const action of launchActions) {
    const button = document.querySelector('[data-action="' + action + '"]');
    button.disabled = Boolean(change || state.restarting || state.unconfirmedLaunches.size || button.hasAttribute("aria-busy"));
  }
  if (change) dryRun = change.confirmed;
  const unknown = dryRun === null;
  const pending = change?.offline ? "Режим не подтверждён" : "Проверяем режим…";
  setHomeStatus("#home-mode", unknown ? pending : dryRun ? "Проверка без отправки" : "Отправка сообщений", unknown || dryRun ? "warn" : "");
  $("#dry-run-button").textContent = unknown ? "Режим" : dryRun ? "Проверка" : "Отправка";
  setPlainText(".home-system-item[data-change-mode] small", change?.offline ? "Обновить режим" : "Режим работы");
  renderMessageNextStep(undefined, diag, dryRun);
  for (const button of $$("[data-change-mode]")) {
    if (change?.offline && button.classList.contains("home-system-item")) {
      button.disabled = false;
      button.title = "Обновить данные без смены режима";
      continue;
    }
    button.dataset.check = String(dryRun);
    button.disabled = Boolean(change || state.restarting || state.unconfirmedLaunches.size) || !diag.state || Boolean(diag.worker?.running || diag.worker_queue?.current);
    button.title = change ? "Дождитесь обновления данных" : button.disabled ? "Смена режима доступна после завершения запуска"
      : dryRun ? "Включить отправку для всех профилей" : "Включить проверку без отправки для всех профилей";
  }
}

function renderModeChange() {
  const diag = state.diagnostics || {};
  renderMode(diag);
  renderHomeQueue();
  renderProfileRunControls(diag);
  renderWorkerQueue(diag.worker_queue || {}, Boolean(diag.state?.stop_requested));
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
    worker.running ? (appState.dry_run ? "Идёт проверка" : "Отправка выполняется") : (waitingForSchedule ? "Ожидаем расписание" : "Отправка не запущена"),
    worker.running || waitingForSchedule ? "ok" : "info",
  );
  setPill(
    "#telegram-pill",
    telegram.issue?.title || (telegram.running ? "Бот включён" : diag.telegram_ready ? "Бот выключен" : "Telegram не настроен"),
    telegram.issue ? "warn" : telegram.running ? "ok" : "info",
  );
  setPill("#browser-pill", browser.default_profile_exists ? "Профиль Chromium готов" : "Профиль Chromium пуст", browser.default_profile_exists ? "ok" : "warn");
  setPill("#schedule-pill", `Автозапуск · ${scheduleShortLabel(schedule)}`, scheduleKind(schedule));

  renderMode(diag, Boolean(appState.dry_run));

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
    `Принято  : ${text(run.outcome?.confirmed_count, 0)}`,
    `Пропуск  : ${text(run.skipped_count, 0)}`,
    `Ошибок   : ${text(run.failed_count, 0)}`,
    `Очередь   : ${queue.ready_count || 0} готово / ${queue.cooldown_count || 0} ожидают`,
    `Ближайший : ${queue.next_target ? `${queue.next_target} через ${formatDuration(queue.next_send_in_s)}` : "—"}`,
  ].join("\n");

  renderSchedule(schedule);

  renderRunProgress(run);
  if (options.full || Array.isArray(diag.recent_attempts)) {
    renderRunHistory(diag.recent_attempts || []);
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

function profileOptionsSignature(profiles) {
  return JSON.stringify(profiles.map(p => [p.key, p.label]));
}

function profileOptions(profiles, names = distinctProfileNames(profiles)) {
  return profiles.map(p => new Option(names.get(p.key), p.key));
}

function renderProfileSelectors(diag) {
  $("#view-overview").classList.remove("startup-error");
  const profiles = diag.profiles?.items;
  if (!Array.isArray(profiles)) return;
  const launch = $("#launch-profile");
  const messages = $("#message-scope");
  const signature = profileOptionsSignature(profiles);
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
      ...profileOptions(profiles, names));
    if (state.messageScope && !profiles.some(p => p.key === state.messageScope)) {
      const removed = new Option("Профиль больше недоступен", state.messageScope);
      removed.disabled = true;
      messages.add(removed);
      detachMessageProfile();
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
  const {waitingCount, changed, needsLogin} = queueCounts(queue);
  const resumable = held.filter(canResumeAfterLogin).length;
  const counts = [
    waitingCount && `Ожидают запуска: ${waitingCount}`,
    changed && `${changedAccessLabel}: ${changed}`,
    needsLogin && `Ждут входа: ${needsLogin}`,
    resumable && `Можно продолжить: ${resumable}`,
  ].filter(Boolean);
  if (diag.state?.paused || queue.paused) counts.unshift("Очередь на паузе");
  const updateStatus = state.homePresented ? setText : setPlainText;
  updateStatus("#home-queue-status", diag.state?.stop_requested ? "Остановка ещё не завершена"
    : queue.error ? "Проверьте очередь в диагностике"
    : counts.join(" · ") || "Нет ожидающих запусков");
}

function clearHomeProfile(error = "") {
  activity.clearHome();
  state.homeQueue = null;
  state.homeReadiness = error ? {key: state.launchProfileKey, kind: "warn", label: "Не удалось проверить"} : null;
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
  if (report.reason === "no_recipients") return "Для отчёта Telegram не было доступных получателей.";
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
  shortcut.disabled = action === "verify-launch" && $("#verify-launch").disabled;
  shortcut.dataset.destination = replaceLaunch ? action : "";
  shortcut.textContent = replaceLaunch ? caption : "";
  $("#launch-selected").hidden = replaceLaunch;
}

function renderHomeEditors(data) {
  const queue = data.queue || {};
  const messages = data.message_summary;
  const total = Number(queue.target_count ?? data.targets?.length ?? 0);
  const targets = queue.duplicate_targets ? "Есть повторы" : !total ? "Пока нет"
    : state.homeReadiness?.kind === "ok" ? `Готовы · ${queue.ready_count || 0} из ${total}` : `Всего · ${total}`;
  setPlainText("#home-targets-info", targets);
  setPlainText("#home-messages-info", !messages ? "Открыть редактор" : messages.error ? "Проверить набор"
    : `${messages.source === "personal" ? "Личный набор" : "Общий набор"} · ${messages.count}`);
  $("#home-editors").hidden = false;
}

const recoveryHint = "Проверьте профиль расписания и режим перед снятием паузы.";
function renderHomeReadiness(data, { queue, paused, stopping, dryRun, waiting, held }) {
  const key = state.launchProfileKey;
  let { label, kind, action } = data.readiness;
  let hint = dryRun ? "Без отправки сообщений" : data.scheduled ? "Профиль расписания" : "Не меняет расписание";
  if (queue.error || stopping) {
    label = queue.error ? "Ошибка очереди" : "Остановка";
    kind = "warn";
    action = stopping ? null : "diagnostics";
    hint = stopping ? "Дождитесь завершения остановки" : "";
  } else if ((waiting || held)?.access_changed && !data.worker_running) {
    label = changedAccessLabel;
    kind = "warn";
    action = "queue";
    hint = "Заявка заблокирована";
  } else if (paused) {
    label = state.diagnostics?.state?.settings_recovered_at ? "Настройки запуска сброшены" : "Общая пауза";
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
    position: waiting?.position, running: data.worker_running, accessChanged: (waiting || held)?.access_changed };
  renderHomeReadinessLabel();
  setPlainText("#launch-readiness", hint);
  const caption = { browser: "Войти в TikTok", profiles: addTarget ? "Добавить адресата" : "Открыть профиль",
    messages: "К сообщениям", queue: "К очереди", diagnostics: "Диагностика" }[action];
  showHomeAction(action, caption);
  renderHomeEditors(data);
}

function focusSetupForm(form) {
  form.scrollIntoView({block: "nearest"});
  form.querySelector("input").focus();
}

async function openHomeDestination(destination, key = state.launchProfileKey) {
  if (destination === "create") {
    activateView("profiles");
    focusSetupForm($("#create-profile-form"));
    return;
  }
  if (destination === "verify-launch") return verifyLaunches();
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
    if (state.homeQueue?.target_count === 0) focusSetupForm($("#add-target-form"));
  } else if (destination === "profiles") {
    $("#profiles-list .selected")?.scrollIntoView({ block: "nearest" });
  } else {
    $(".profile-queue-panel").scrollIntoView({ block: "nearest" });
  }
}

function markPendingLaunch(button) {
  button.disabled = true;
  if (state.unconfirmedLaunches.has(state.launchProfileKey)) {
    button.removeAttribute("aria-busy");
    button.textContent = "Нет ответа";
    return;
  }
  button.setAttribute("aria-busy", "true");
  button.textContent = button.dataset.dryRun === "true" ? "Запускаем проверку…" : "Запускаем…";
}

function profileActionPending(action, key) {
  return state.pendingProfileActions.has(action + ":" + key);
}

// Cards are rebuilt when another profile is selected. Keep the pending state
// on the operation, not on the original (possibly detached) DOM node.
function syncProfileActions() {
  for (const button of $$("[data-profile-action], [data-queue-cancel]")) {
    const pending = profileActionPending(button.dataset.profileAction || "cancel_queue", button.dataset.profileKey);
    if (pending && !button.disabled) {
      button.disabled = true;
      button.setAttribute("aria-busy", "true");
    } else if (!pending && button.hasAttribute("aria-busy")) {
      button.disabled = false;
      button.removeAttribute("aria-busy");
    }
  }
}

function launchMessage(result, dryRun) {
  if (result?.queued) {
    return (dryRun ? "Проверка в очереди" : "В очереди") + ". Место: " + result.queue_position;
  }
  return dryRun ? "Проверка запущена. Сообщения не отправляются." : "Отправка запущена";
}

function renderLaunchRecovery() {
  const keys = [...state.unconfirmedLaunches.keys()];
  $("#launch-recovery").hidden = !keys.length;
  setPlainText("#launch-recovery-label", keys.length
    ? "Нет ответа о запуске · " + keys.join(", ") + ". Проверьте результат без повторного запуска." : "");
  renderMode(state.diagnostics || {}, Boolean(state.diagnostics?.state?.dry_run));
  renderWorkerQueue(state.diagnostics?.worker_queue || {}, Boolean(state.diagnostics?.state?.stop_requested));
  renderHomeQueue();
  syncProfileActions();
}

function validQueuePosition(position) {
  return Number.isInteger(position) && position > 0;
}

async function readLaunchReceipt(token) {
  const receipt = await api("/api/launch-result", {
    method: "POST", headers: {"X-Launch-Id": token}, body: "{}", timeoutMs: 12000,
  });
  if (receipt?.status === "queued" && validQueuePosition(receipt.queue_position)) {
    return {queued: true, queue_position: receipt.queue_position};
  }
  if (receipt?.status === "running") return {running: true};
  if (receipt?.status === "unknown") return null;
  throw new Error("Не удалось проверить запуск.");
}

async function sendLaunch(path, payload) {
  const token = Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, "0")).join("");
  const key = payload.profile_key;
  const dryRun = payload.dry_run ?? (key === state.launchProfileKey && state.activeView === "overview"
    ? $("#launch-selected").dataset.dryRun === "true" : state.diagnostics?.state?.dry_run);
  try {
    const data = await api(path, {method: "POST", headers: {"X-Launch-Id": token}, body: JSON.stringify(payload)});
    const worker = data?.worker || data;
    if (worker?.queued === true && validQueuePosition(worker.queue_position)) return data;
    if (worker?.running === true && !worker.queued) return data;
    if (worker?.running === false && !worker.queued) throw new Error("Запуск не состоялся. Проверьте журнал.");
    // Even an HTTP 200 may lack a usable result. Look up the original launch below.
  } catch (error) {
    if (!(error instanceof ConnectionError)) throw error;
  }
  // The POST may have finished even if its response was lost. Never retry it.
  let result;
  try {
    result = await readLaunchReceipt(token);
  } catch {
    state.unconfirmedLaunches.set(key, {token, dryRun});
    state.pendingProfileActions.set("start:" + key, "unconfirmed");
    renderLaunchRecovery();
    throw new UnconfirmedLaunch();
  }
  if (!result) throw new Error("Запуск не подтверждён. Перед повтором проверьте журнал и очередь.");
  return result;
}

async function verifyLaunches() {
  const button = $("#verify-launch");
  if (button.disabled) return;
  button.disabled = true;
  if ($("#home-next-step").dataset.destination === "verify-launch") $("#home-next-step").disabled = true;
  const messages = [];
  try {
    for (const [key, request] of [...state.unconfirmedLaunches]) {
      if (!("result" in request)) request.result = await readLaunchReceipt(request.token);
      state.pendingProfileActions.set("start:" + key, "updating");
      messages.push(key + " · " + (request.result ? launchMessage(request.result, request.dryRun)
        : "Запуск не подтверждён. Перед повтором проверьте журнал и очередь."));
    }
  } catch {
    messages.push("Нет связи. Проверьте запуск позже.");
  } finally {
    if (await syncSetup()) toast(messages.join(" "));
    else toast("Нет связи. Проверьте запуск позже.");
    button.disabled = false;
    if ($("#home-next-step").dataset.destination === "verify-launch") $("#home-next-step").disabled = false;
  }
}

function postProfileAction(payload) {
  return trackProfileAction(payload.action, payload.profile_key, () => payload.action === "start"
    ? sendLaunch("/api/profile-action", payload)
    : api("/api/profile-action", {method: "POST", body: JSON.stringify(payload)}));
}

async function trackProfileAction(action, key, send) {
  const id = action + ":" + key;
  state.pendingProfileActions.set(id, "sending");
  syncProfileActions();
  try {
    const result = await send();
    state.pendingProfileActions.set(id, "updating");
    return result;
  } catch (error) {
    if (state.pendingProfileActions.get(id) !== "unconfirmed") state.pendingProfileActions.delete(id);
    syncProfileActions();
    throw error;
  }
}

const runReasons = Object.freeze({
  cooldown: "Ещё не прошла пауза до следующей отправки.",
  chat_not_ready: "Чат TikTok не открылся. Отправка не начиналась.",
  chat_blocked: "Чат не удалось открыть. Отправка не начиналась.",
  chat_not_confirmed: "Не удалось проверить адресата. Отправка не начиналась.",
  auth_failed: "Не удалось проверить вход в TikTok.",
  session_import_required: "Нужно снова войти в TikTok.",
  auth_check_inconclusive: "Страница TikTok не загрузилась для проверки.",
  previous_unconfirmed: "Предыдущая отправка требует проверки. Перед повтором проверьте чат TikTok.",
  send_not_attempted: "Не удалось подготовить сообщение. Отправка не начиналась.",
  delivery_unconfirmed: "Перед повтором проверьте чат TikTok.",
  run_incomplete: "Процесс не найден, итог запуска не записан.",
  queue_interrupted: "Процесс завершился без сохранённого итога.",
  run_unreadable: "Не удалось прочитать последний итог. Сверьте журнал.",
  send_failed: "Перед повтором проверьте чат TikTok.",
  recent_guard: "Сообщение недавно отправлено. Повтор пропущен.",
  send_rejected: "TikTok отклонил сообщение.",
  target_error: "Ошибка обработки адресата. Подробности в журнале.",
  unhandled_exception: "Ошибка запуска. Подробности в журнале.",
  session_unavailable: "Не удалось открыть сеанс. Данные сохранены. Проверьте доступ в диагностике.",
  inbox_unavailable: "Раздел сообщений TikTok недоступен. Проверьте соединение и повторите позже.",
  offline: "Не было соединения с TikTok.",
  no_targets: "В профиле нет адресата.",
  stop_requested: "Остановлено пользователем.",
  paused: "Была включена пауза.",
  dry_run: "Проверка без отправки.",
});

async function loadHomeProfile() {
  const key = state.launchProfileKey;
  if (!key) return;
  // При быстром переключении профилей старый ответ может прийти последним.
  // Номер запроса нужен и при возврате к тому же профилю.
  const request = ++state.homeRequest;
  try {
    const data = await api(`/api/profile-overview?profile_key=${encodeURIComponent(key)}&compact=1`);
    if (request !== state.homeRequest || key !== state.launchProfileKey) return;
    if ((data.profile_key && data.profile_key !== key) || (data.queue?.profile_key && data.queue.profile_key !== key) ||
        (data.run?.profile_name && data.run.profile_name !== key)) {
      throw new Error("Профиль изменился. Обновите данные.");
    }
    const previous = state.homeReadiness;
    const previousResult = $("#home-last-result").textContent;
    const previousQueue = state.homeQueue;
    const queue = state.diagnostics?.worker_queue || {};
    const stopping = Boolean(state.diagnostics?.state?.stop_requested);
    const paused = Boolean(state.diagnostics?.state?.paused || queue.paused);
    const dryRun = Boolean(data.dry_run ?? state.diagnostics?.state?.dry_run);
    // The profile response can be newer than the global snapshot.
    if (state.activeView === "overview" && !state.modeChange) renderMode(state.diagnostics || {}, dryRun);
    $("#launch-selected").dataset.launchRevision = data.launch_revision || "";
    $("#launch-selected").dataset.dryRun = String(dryRun);
    const waiting = (queue.waiting || []).find(p => p.profile === key);
    const held = (queue.awaiting_login || []).find(p => p.profile === key);
    const running = Boolean(data.worker_running || queue.current?.profile === key);
    const workerActive = Boolean(running || queue.current || state.diagnostics?.worker?.running);
    const blocked = held && !canResumeAfterLogin(held);
    renderHomeReadiness({ ...data, worker_running: running }, { queue, paused, stopping, dryRun, waiting, held });
    $("#launch-selected").removeAttribute("aria-busy");
    $("#launch-selected").disabled = Boolean(state.modeChange) || data.readiness.kind !== "ok" || stopping || paused || Boolean(queue.error || waiting || running || blocked);
    $("#launch-selected").textContent = stopping ? "Остановка…" : running ? (dryRun ? "Проверка…" : "Отправляется…")
      : (waiting || held)?.access_changed ? "Запуск недоступен" : waiting ? `В очереди · №${waiting.position}`
      : blocked ? "Нужен вход" : held ? "Продолжить" : workerActive || queue.waiting?.length ? "В очередь"
      : dryRun ? "Запустить проверку" : "Запустить";
    if (profileActionPending("start", key) && !stopping) markPendingLaunch($("#launch-selected"));
    state.homeQueue = {...data.queue, receivedAt: Date.now()};
    renderHomeQueue();
    const result = data.run?.outcome;
    const run = data.run || {};
    const at = Number(run.completed_at || run.updated_at || 0);
    const results = run.summary?.results || [];
    const reason = run.reason || results.find(item => ["delivery_unconfirmed", "send_failed"].includes(item?.reason))?.reason
      || results.find(item => item?.success === false && !item.skipped)?.reason
      || results.find(item => item?.success === false)?.reason || "";
    const cooldownSkip = reason === "cooldown" && result?.code === "skipped" && !run.dry_run && !run.summary?.dry_run;
    $("#home-last-result").textContent = cooldownSkip ? "Пропущено: ещё не прошла пауза"
      : result?.label || "Запусков пока нет";
    const total = Number(run.total_targets || run.summary?.total_targets || 0);
    const accepted = Number(result?.confirmed_count || 0);
    const count = total > 1 && accepted > 0 && accepted <= total ? `TikTok принял: ${accepted} из ${total}` : "";
    let detail = cooldownSkip || reason === "dry_run" ? "" : result?.warning || runReasons[reason] || "";
    if (result?.code === "unknown") detail = ["offline", "queue_interrupted", "run_incomplete", "run_unreadable", "inbox_unavailable"].includes(reason)
      ? runReasons[reason] + " " + runReasons.delivery_unconfirmed : runReasons.delivery_unconfirmed;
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
    const resultClass = `result-${result?.kind || "info"}`;
    if (!$("#home-last-result").classList.contains(resultClass)) $("#home-last-result").className = resultClass;
    $("#home-notification").textContent = notificationSummary(data.run?.notification);
    activity.showHome(key, data);
    // Подсвечиваем только новые данные. Отсчёт секунд и обычное обновление остаются неподвижными.
    const presented = state.homePresented;
    state.homePresented = true;
    if (presented && state.activeView === "overview" && !document.hidden) {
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
    if (error instanceof ConnectionError && state.activeView === "overview") {
      showConnectionFailure(error);
      return false;
    }
  }
}

function renderProfileLoginShortcut(diag) {
  const button = $("#profile-import-shortcut");
  if (!button) return;
  const profileKey = state.selectedProfileKey || diag.state?.active_profile;
  button.hidden = !profileKey || diag.profile_login_confirmed?.[profileKey] === true ||
    [diag.worker_queue?.waiting, diag.worker_queue?.awaiting_login].some(list =>
      list?.some(job => job.profile === profileKey && job.access_changed));
  button.dataset.loginProfile = profileKey || "";
  const notice = $("#target-create-status");
  if (button.hidden && notice.dataset.loginHint === profileKey) {
    notice.textContent = "";
    delete notice.dataset.loginHint;
  }
}

// Keep unsent names and links in this window only, scoped to their original profile.
const targetDrafts = new Map();
const pendingTargetAdds = new Set();
const streakEditors = new Map();
const pendingStreakReads = new WeakMap();
const recipientId = (profile, target) => JSON.stringify([profile, target.name, target.url]);

// Keep only edited rows. Reusing the actual input and save button also keeps
// a pending reply tied to the right recipient when the profile changes.
function keepStreakEditors(previous, profiles) {
  if (previous) {
    const rows = $$("#targets-list .target-item").filter(row => {
      const field = row.querySelector("[data-streak-input]");
      return field.value !== field.defaultValue || row.querySelector('[data-target-action="set_streak"]').disabled;
    });
    if (rows.length) streakEditors.set(previous, rows);
  }
  for (const [key, rows] of streakEditors) {
    const profile = profiles.find(item => item.key === key);
    const ids = new Set((profile?.targets || []).map(target => recipientId(key, target)));
    const retained = rows.filter(row => ids.has(row.dataset.recipient));
    if (retained.length) streakEditors.set(key, retained);
    else streakEditors.delete(key);
  }
}

function showTargetDraft(key, profiles) {
  const form = $("#add-target-form");
  const previous = form.dataset.profile;
  const name = $("#new-target-name");
  const url = $("#new-target-url");
  keepStreakEditors(previous !== key && previous, profiles);
  if (previous !== key && previous && (name.value || url.value)) {
    targetDrafts.set(previous, {name: name.value, url: url.value});
  }
  for (const id of targetDrafts.keys()) {
    if (!profiles.some(profile => profile.key === id)) targetDrafts.delete(id);
  }
  if (previous === key) return;
  form.dataset.profile = key;
  form.querySelector("button").disabled = pendingTargetAdds.has(key);
  const draft = targetDrafts.get(key);
  targetDrafts.delete(key);
  name.value = draft?.name || "";
  url.value = draft?.url || "";
  $("#target-create-status").textContent = "";
  delete $("#target-create-status").dataset.loginHint;
  delete $("#target-create-status").dataset.needsRefresh;
}

// Keep the warning local. Never send or persist form contents during an update.
function guardUpdateDrafts() {
  const sections = [];
  if (state.messageDirty || state.messageUnconfirmed) sections.push("сообщения");
  if ($("#new-profile-key").value.trim()) sections.push("профили");
  if (targetDrafts.size || $("#new-target-name").value || $("#new-target-url").value) sections.push("адресаты");
  const changed = field => field.value !== field.defaultValue || pendingStreakReads.has(field.closest(".target-item"));
  if ($$("#targets-list [data-streak-input]").some(changed) ||
      [...streakEditors.values()].some(rows => rows.some(row => changed(row.querySelector("[data-streak-input]"))))) {
    sections.push("серии");
  }
  if (state.telegramDirty) sections.push("Telegram");
  if (state.scheduleDirty) sections.push("расписание");
  return sections.join(", ");
}

function setUpdateEditingLock(locked, reason) {
  if (!locked && !state.updateEditingLocked) return;
  state.updateEditingLocked = locked;
  // Leave navigation, stopping, the journal and copying message text available.
  for (const form of $$("#create-profile-form, #profile-targets, #telegram-settings-form, .schedule-panel, " +
      "#message-scope, #message-compare, #view-messages .editor-actions, #message-to-check")) {
    form.inert = locked;
  }
  $("#message-editor").readOnly = locked || (state.messageDirty && !state.messageLoaded);
  $("#update-notice").hidden = !locked;
  $("#update-notice-label").textContent = reason === "restart"
    ? "Чтобы снова редактировать данные, закройте и откройте приложение."
    : reason === "unknown" ? "Проверьте результат обновления перед редактированием."
    : "Пока меняются файлы приложения, редактирование приостановлено.";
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

function showStreakDraft(field, conflict = field.hasAttribute("data-conflict")) {
  const hint = field.closest(".target-actions").querySelector(".streak-draft");
  if (pendingStreakReads.has(field.closest(".target-item"))) {
    hint.hidden = false;
    hint.textContent = "Нажмите «Обновить», чтобы проверить серию.";
    return;
  }
  hint.hidden = field.value === field.defaultValue;
  field.toggleAttribute("data-conflict", conflict && !hint.hidden);
  hint.textContent = conflict && !hint.hidden
    ? (field.defaultValue ? "Сейчас сохранено " + field.defaultValue : "Серия недоступна")
    : "Не сохранено";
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
    targetsBox.hidden = false;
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
            <span class="profile-meta">Адресатов: ${targetCount}</span>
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
  const restored = streakEditors.get(selectedProfile.key) || [];
  streakEditors.delete(selectedProfile.key);
  targetsBox.hidden = state.staleRecipients.has(selectedProfile.key);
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
    const canReview = unconfirmed && targetState.can_review_delivery && targetState.guard_revision;
    const cooldownText = unconfirmed
      ? (canReview ? "Сообщение видно в чате TikTok?" : "Перед новой попыткой проверьте чат TikTok.")
      : (targetState.reviewed_pause ? "Сообщение найдено в чате. " : "") + 'Отправка через ' + cooldownLeft + (nextSend ? " · " + nextSend : "");
    const reviewAttrs = 'data-unconfirmed="true" data-guard-revision="' + escapeHtml(targetState.guard_revision || "") +
      '" data-profile-key="' + escapeHtml(selectedProfile.key) + '" data-target-name="' + escapeHtml(target.name || target.url || "") + '"';
    const badge = unconfirmed ? `<span class="badge warn">проверьте чат</span>` : (ready ? `<span class="badge ok">без паузы</span>` : `<span class="badge warn">пауза</span>`);
    const streak = targetState.streak_count === null ? "" : Number(targetState.streak_count || 0);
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
        ${ready || unconfirmed ? "" : `<div class="target-meta">${escapeHtml(cooldownText)}</div>`}
        ${ready || unconfirmed ? "" : `<div class="target-cooldown"><span style="width:${cooldownProgress}%"></span></div>`}
        ${unconfirmed ? `<div class="target-review" role="group" aria-label="Проверка отправки">
          <strong>${escapeHtml(cooldownText)}</strong>
          ${canReview ? `<button class="btn secondary" data-target-action="confirm_visible" ${reviewAttrs}>Да, есть в чате</button>` : ""}
          <button class="btn secondary" data-target-action="reset_cooldown" ${reviewAttrs} ${targetState.guard_revision ? "" : "disabled"}>${canReview ? "Нет, разрешить повтор" : "Разрешить новую попытку"}</button>
        </div>` : ""}
        ${streak === "" ? '<div class="target-meta">Не удалось прочитать серию. Проверьте доступ к файлу или укажите число дней вручную.</div>' : ""}
        <div class="target-actions">
          <label>Серия <input class="mini-input" type="number" min="0" max="1000000" step="1" value="${streak}" data-streak-input required /></label>
          <small class="streak-draft" role="status" hidden>Не сохранено</small>
          <button class="btn secondary" data-target-action="set_streak" data-profile-key="${escapeHtml(selectedProfile.key)}" data-target-name="${escapeHtml(target.name || target.url || "")}">Сохранить серию</button>
          <button class="btn secondary" data-target-action="reset_cooldown" data-profile-key="${escapeHtml(selectedProfile.key)}" data-target-name="${escapeHtml(target.name || target.url || "")}" ${ready || unconfirmed || targetState.reviewed_pause ? 'hidden' : ''}>Сброс паузы</button>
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
  const editor = document.activeElement.closest("#targets-list [data-streak-input]");
  const bounds = editor?.getBoundingClientRect();
  const wasVisible = bounds && bounds.top >= 0 && bounds.bottom <= innerHeight;
  const existing = new Map();
  for (const row of [...targetsBox.children, ...restored]) {
    const id = row.dataset.recipient;
    if (!id) continue;
    if (!existing.has(id)) existing.set(id, []);
    existing.get(id).push(row);
  }
  targetCards.forEach((card, index) => {
    const template = document.createElement("template");
    template.innerHTML = card.trim();
    const item = template.content.firstElementChild;
    const target = targets[index];
    item.dataset.recipient = recipientId(selectedProfile.key, target);
    const old = existing.get(item.dataset.recipient)?.shift();
    const atIndex = targetsBox.children[index] || null;
    if (!old) {
      targetsBox.insertBefore(item, atIndex);
      return;
    }
    if (old !== atIndex) {
      if (targetsBox.moveBefore && old.isConnected) targetsBox.moveBefore(old, atIndex);
      else {
        const focus = document.activeElement;
        targetsBox.insertBefore(old, atIndex);
        if (old.contains(focus)) focus.focus({preventScroll: true});
      }
    }
    const remove = old.querySelector("[data-remove-target]");
    if (remove.dataset.removeTarget !== String(index)) remove.dataset.removeTarget = String(index);
    // Switching profiles reuses the same snapshot. Only a new read of this
    // recipient can clear an unanswered save and permit another one.
    if (pendingStreakReads.get(old) === target) return;
    const recovered = pendingStreakReads.delete(old);
    if (recovered || !old.isEqualNode(item)) {
      const actions = old.querySelector(".target-actions");
      const field = actions.querySelector("[data-streak-input]");
      const save = actions.querySelector('[data-target-action="set_streak"]');
      const saved = item.querySelector("[data-streak-input]").defaultValue;
      if (field.defaultValue !== saved) {
        const draft = field.value !== field.defaultValue || save.disabled;
        field.defaultValue = saved;
        if (!draft) field.value = saved;
        showStreakDraft(field, draft);
      } else if (recovered) showStreakDraft(field);
      if (recovered) save.disabled = false;
      while (actions.previousElementSibling) actions.previousElementSibling.remove();
      const nextActions = item.querySelector(".target-actions");
      while (item.firstElementChild !== nextActions) actions.before(item.firstElementChild);
      const reset = actions.querySelector('[data-target-action="reset_cooldown"]');
      const nextReset = nextActions.querySelector('[data-target-action="reset_cooldown"]');
      if (!reset.isEqualNode(nextReset)) reset.replaceWith(nextReset);
    }
  });
  while (targetsBox.children.length > targetCards.length) targetsBox.lastElementChild.remove();
  if (wasVisible && editor.isConnected) editor.scrollIntoView({block: "nearest"});
}

function renderProfileRunControls(diag) {
  const queue = diag.worker_queue || {};
  const stopping = Boolean(diag.state?.stop_requested);
  const paused = Boolean(diag.state?.paused || queue.paused);
  const dryRun = Boolean(diag.state?.dry_run);
  const profiles = diag.profiles?.items || [];
  const scheduled = scheduleState(diag.worker_schedule) === "enabled";
  for (const item of $$("#profiles-list .profile-item")) {
    const key = item.dataset.profileKey;
    const profile = profiles.find((p) => p.key === key);
    if (!profile) continue;
    const waiting = (queue.waiting || []).find((p) => p.profile === key);
    const held = (queue.awaiting_login || []).find((p) => p.profile === key);
    const blocked = held && !canResumeAfterLogin(held);
    const login = item.querySelector(".profile-login");
    const confirmed = diag.profile_login_confirmed?.[key];
    login.textContent = confirmed === true ? "Вход подтверждён"
      : confirmed === false ? "Вход не подтверждён" : "Нет данных о входе";
    login.classList.toggle("confirmed", confirmed === true);
    login.title = "По последней локальной проверке. Текущее состояние входа можно проверить в разделе «Браузер».";
    const running = queue.current?.profile === key;
    const count = Number(profile.target_count || profile.targets?.length || 0);
    const empty = !count;
    const scheduleText = !profile.active ? "" : scheduled ? " · По расписанию" : " · Основной";
    const stale = state.staleRecipients.has(key);
    item.querySelector(".profile-meta").textContent = (stale ? "Список изменился" : "Адресатов: " + count) + scheduleText;
    let label = "Не запущен";
    if (queue.error) label = "Нет данных";
    else if (running) label = stopping ? "Остановка…" : dryRun ? "Проверка" : "Выполняется";
    else if ((waiting || held)?.access_changed) label = changedAccessLabel;
    else if (waiting) label = `В очереди · №${waiting.position}`;
    else if (stale) label = "Обновите данные";
    else if (!profile.enabled) label = "Отключён";
    else if (profile.duplicate_targets) label = "Адресаты повторяются";
    else if (empty) label = "Нет адресата";
    else if (stopping) label = "Остановка…";
    else if ((held && !held.can_resume) || confirmed === false) label = "Нужен вход";
    else if (paused) label = "На паузе";
    else if (held) label = "Можно продолжить";
    login.hidden = label === "Нужен вход" && confirmed === false;
    const badge = item.querySelector(".profile-run-status");
    badge.textContent = label;
    const tone = queue.error ? "bad" : stopping ? "warn" : running ? "ok" : waiting?.access_changed ? "warn" : waiting ? "info"
      : profile.duplicate_targets || blocked ? "warn" : "";
    badge.className = `badge profile-run-status ${tone}`;
    const action = running ? "stop" : waiting || blocked ? "cancel_queue" : "start";
    const buttonText = action === "start" && state.modeChange ? "Запуск недоступен" : running ? "Остановить"
      : (waiting || held)?.access_changed ? "Отменить заявку" : action === "cancel_queue" ? "Отменить ожидание" : held ? "Продолжить"
      : queue.current || queue.waiting?.length ? "В очередь" : dryRun ? "Запустить проверку" : "Запустить";
    const reason = queue.error || (stopping ? "Дождитесь окончания остановки"
      : state.modeChange ? "Обновите режим запуска"
      : stale ? "Обновите список адресатов"
      : profile.duplicate_targets ? "Уберите повтор адресата" : empty ? "Добавьте адресата"
      : paused ? "Снимите общую паузу" : !profile.enabled ? "Включите профиль в его настройках" : "");
    const disabled = action === "start" && Boolean(reason);
    const process = running ? `data-pid="${escapeHtml(queue.current.pid)}" data-started-at="${escapeHtml(queue.current.started_at ?? "")}"` : "";
    const html = `<button class="btn ${action === "start" ? "primary" : "secondary"}" data-profile-action="${action}" data-profile-key="${escapeHtml(key)}" ${process} data-launch-revision="${escapeHtml(profile.launch_revision || "")}" data-cancel-token="${escapeHtml((waiting || held)?.cancel_token || "")}" title="${escapeHtml(disabled ? reason : buttonText)}" ${disabled ? "disabled" : ""}>${buttonText}</button>`;
    const actions = item.querySelector(".profile-run-actions");
    // The selected profile already has a login button next to its target form.
    const needsLogin = action === "start" && confirmed === false && !disabled && !held;
    const controls = needsLogin
      ? (state.selectedProfileKey === key ? "" :
        '<button type="button" class="btn secondary" data-login-profile="' + escapeHtml(key) + '">Войти в TikTok</button>')
      : html;
    if (actions.dataset.content !== controls) { actions.innerHTML = controls; actions.dataset.content = controls; }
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
  const run = diag.run || {};
  const app = diag.app || {};
  setText("#home-version", app.version ? `v${app.version}` : "");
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

  renderRunProgress(run);
  renderRunHistory(diag.recent_attempts || []);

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

function showSettingsRecovery(error) {
  const panel = $("#settings-recovery");
  const controls = error.settingsFile === "control";
  const first = panel.hidden;
  panel.hidden = false;
  document.documentElement.classList.toggle("settings-blocked", !state.diagnostics);
  document.documentElement.dataset.connection = "online";
  setPlainText("#settings-recovery-title", controls ? "Повреждены настройки запуска" : "Не удалось прочитать профили");
  const picker = $("#settings-copy");
  const copies = !controls && error.copies.length > 0;
  $("#settings-copy-field").hidden = !copies;
  const previous = picker.value;
  const ids = error.copies.map(copy => copy.id).join(",");
  if (picker.dataset.ids !== ids) {
    picker.dataset.ids = ids;
    picker.replaceChildren(...error.copies.map(copy =>
      new Option(`${formatDate(copy.created)} · ${copy.profile}`, copy.id)));
    if (error.copies.some(copy => copy.id === previous)) picker.value = previous;
  }
  setPlainText("#settings-recovery-details", controls
    ? "Создайте настройки заново. Приложение сохранит повреждённый файл и включит паузу и проверку без отправки. Профили, адресаты и сообщения останутся на месте."
    : copies ? "Верните профили, адресатов и личные сообщения из своей копии. Входы в браузер и настройки Telegram останутся текущими. Перед снятием паузы проверьте адресатов и доступ к профилям."
    : "Сохраните повреждённый profiles.json отдельно. Верните в папку настроек файл profiles.json из своей резервной копии и нажмите «Проверить снова». Остальные файлы заменять не нужно.");
  const button = $("#settings-rebuild");
  button.hidden = (!controls && !copies) || !error.settingsRevision;
  button.textContent = controls ? "Создать настройки" : "Восстановить профили";
  button.dataset.revision = error.settingsRevision || "";
  if (first && !state.diagnostics) $("#settings-recovery-title").focus();
}

function bindSettingsRecovery() {
  const panel = $("#settings-recovery");
  const rebuild = $("#settings-rebuild");
  const retry = $("#settings-retry");
  const notice = $("#settings-recovery-error");
  async function check(recreate) {
    if (rebuild.disabled || retry.disabled) return;
    const revision = rebuild.dataset.revision;
    const picker = $("#settings-copy");
    const copy = picker.value;
    const prompt = copy ? {
      title: "Восстановить список всех профилей?",
      message: `Копия от ${picker.selectedOptions[0].textContent}. Повреждённый файл сохранится отдельно. Проверьте профили, адресатов и права Telegram перед снятием паузы.`,
      confirmLabel: "Восстановить профили",
      danger: false,
    } : {
      title: "Создать настройки запуска?",
      message: "Текущий файл сохранится в папке копий. После восстановления проверьте профиль расписания, режим и интервал перед снятием паузы.",
      confirmLabel: "Сохранить копию и создать",
      danger: false,
    };
    if (recreate && (!revision || !await confirmAction(prompt))) return;
    rebuild.disabled = retry.disabled = picker.disabled = true;
    notice.hidden = true;
    let message;
    try {
      if (recreate) {
        try {
          await api(copy ? "/api/recover-profiles" : "/api/recover-controls",
            {method: "POST", body: JSON.stringify({revision, copy})});
        } catch (error) {
          message = error.message;
        }
      }
      const refreshed = await syncSetup();
      if (!panel.hidden) {
        notice.textContent = message || (recreate && copy && rebuild.dataset.revision !== revision
          ? "Профили восстановлены. Теперь проверьте настройки запуска."
          : "Данные пока недоступны. Проверьте файл и повторите попытку.");
        notice.hidden = false;
      } else if (refreshed) {
        $("#refresh-button").focus({preventScroll: true});
        toast(state.diagnostics?.state?.settings_recovered_at
          ? "Включена общая пауза. Проверьте настройки запуска." : "Настройки загружены.");
      }
    } finally {
      rebuild.disabled = retry.disabled = picker.disabled = false;
    }
  }
  rebuild.addEventListener("click", () => check(true));
  retry.addEventListener("click", () => check(false));
}

function showConnectionFailure(error) {
  document.documentElement.dataset.connection = "offline";
  if (error instanceof ConnectionError) state.connectionNotice = error.message;
  if (state.workerWatch?.exited && state.diagnostics) {
    // The displayed process is gone. Keep pending jobs, but don't offer
    // controls for the old PID until a fresh snapshot identifies its successor.
    const worker = displayedWorker(state.diagnostics);
    const hint = "Состояние запуска изменилось. Обновите данные.";
    const queue = {...state.diagnostics.worker_queue, current: null, error: hint};
    state.diagnostics = {...state.diagnostics, worker: {}, worker_queue: queue};
    watchDisplayedWorker(state.diagnostics);
    renderWorkerQueue(queue);
    renderProfileRunControls(state.diagnostics);
    setPlainText("#home-queue-status", hint);
    if (!worker?.profile || worker.profile === state.launchProfileKey) clearHomeProfile(hint);
    else {
      delete $("#home-current-state").dataset.running;
      setPlainText("#home-current-state", hint);
    }
  }
  if (!state.diagnostics) {
    $(".home-picker").hidden = true;
    $("#view-overview").classList.add("startup-error");
    clearHomeProfile("Список профилей недоступен");
  }
  const status = $("#refresh-state");
  const ageSeconds = state.lastRefreshAt ? Math.max(0, Math.round((Date.now() - state.lastRefreshAt) / 1000)) : 0;
  status.textContent = ageSeconds ? `нет связи · данные ${formatDuration(ageSeconds)} назад` : "нет связи с приложением";
  status.classList.remove("active");
  status.classList.add("error");
}

function clearConnectionNotice() {
  const notice = state.connectionNotice;
  if (!notice) return;
  state.connectionNotice = "";
  const node = $("#toast");
  if (node._pendingMessage === notice) delete node._pendingMessage;
  if (node.textContent === notice) {
    clearTimeout(node._timer);
    node.classList.remove("show");
    node.textContent = "";
  }
}

async function refresh(options = {}) {
  // Пока идёт запрос, пропускаем фоновые обновления. Запрос пользователя выполним следом.
  if (state.refreshInFlight) {
    if (!options.silent || options.full || options.fresh) {
      state.refreshQueued = true;
      state.refreshQueuedFull = state.refreshQueuedFull || Boolean(options.full);
      state.refreshQueuedFresh = state.refreshQueuedFresh || Boolean(options.fresh);
      if (options.waitForResult) {
        return new Promise(resolve => state.refreshWaiters.push(resolve));
      }
    }
    return;
  }
  state.refreshInFlight = true;
  let watching = state.workerWatch?.exited ? null : state.workerWatch;
  // Only a request started after the action was accepted can confirm its state.
  const accepted = Array.from(state.pendingProfileActions)
    .filter(([, phase]) => phase === "updating").map(([id]) => id);
  const status = $("#refresh-state");
  // A read already in flight when the mode changed cannot unlock launches.
  const modeChange = state.modeChange?.settled ? state.modeChange : null;
  let useLive = !options.full && !modeChange;
  // Join the read already queued by the exit listener. Return its promise
  // without awaiting it here, so finally can start that read.
  const afterExit = () => refresh({fresh: true, full: !useLive, waitForResult: true});
  if (status && !options.silent) {
    status.textContent = "обновление";
    status.classList.add("active");
  }
  try {
    const livePath = options.fresh || accepted.length ? "/api/live?fresh=1"
      : options.startup ? "/api/live?startup=1" : "/api/live";
    let diag = await api(useLive ? livePath : "/api/diagnostics?fresh=1");
    if (useLive && state.fullDiagnosticsLoaded && diag.profiles?.revision &&
        diag.profiles.revision !== state.diagnostics?.profiles?.revision) {
      // Профили могли изменить в Telegram, даже если их количество осталось прежним.
      diag = await api("/api/diagnostics?fresh=1");
      useLive = false;
    }
    if (watching?.exited) return afterExit();
    if (modeChange && state.modeChange === modeChange) {
      if (typeof diag.state?.dry_run !== "boolean") throw new Error("Не удалось проверить режим запуска.");
      ++state.homeRequest;
      state.modeChange = null;
    }
    if (diag.update_restart_required) updates.showRestart();
    else if (diag.recovery_notice) updates.showRecovery(diag.recovery_notice);
    if (diag.profile_restore_notice && !state.restoreNoticeShown) {
      state.restoreNoticeShown = true;
      toast(diag.profile_restore_notice);
    }
    for (const id of accepted) {
      state.pendingProfileActions.delete(id);
      if (id.startsWith("start:") && state.unconfirmedLaunches.delete(id.slice(6))) renderLaunchRecovery();
    }
    $("#settings-recovery").hidden = true;
    document.documentElement.classList.remove("settings-blocked");
    if (useLive) {
      const authKeys = ["profile_key", "exists", "local_state_exists", "preferences_exists", "cookies_exists",
        "needs_recovery", "session_import_required", "session_validation", "manual_login_pending", "manual_login_revision"];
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
        // The home login shortcut can be used before the full diagnostics arrive.
        renderSelectors(merged);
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
    watching = state.workerWatch?.exited ? null : state.workerWatch;
    if (state.activeView === "overview" && await loadHomeProfile() === false) return false;
    if (state.activeView === "logs" && (!options.silent || !readingEventHistory())) {
      await loadLogs();
    }
    if (watching?.exited) return afterExit();
    state.lastRefreshAt = Date.now();
    document.documentElement.dataset.connection = "online";
    clearConnectionNotice();
    if (status) {
      status.textContent = `${useLive ? "актуально" : "обновлено"} ${new Date().toLocaleTimeString()}`;
      status.classList.remove("active", "error");
      if (!useLive) flashChange(status);
    }
    return true;
  } catch (error) {
    if (watching?.exited) return afterExit();
    if (state.diagnostics?.worker_schedule?.state === "pending") {
      state.diagnostics.worker_schedule = { state: "unknown" };
      renderLiveStatus(state.diagnostics, { full: true });
    }
    if (error.settingsFile) {
      showSettingsRecovery(error);
      if (status) {
        status.textContent = "Проверьте настройки";
        status.classList.remove("active");
        status.classList.add("error");
      }
      if (!options.waitForResult) return;
      throw error;
    }
    showConnectionFailure(error);
    if (!options.silent) toast(error.message);
    throw error;
  } finally {
    state.refreshInFlight = false;
    if (state.refreshQueued) {
      state.refreshQueued = false;
      const full = state.refreshQueuedFull;
      const fresh = state.refreshQueuedFresh;
      state.refreshQueuedFresh = false;
      state.refreshQueuedFull = false;
      const waiters = state.refreshWaiters.splice(0);
      const next = refresh({full, fresh, silent: !full || waiters.length > 0});
      if (waiters.length) waiters.forEach(resolve => resolve(next));
      else next.catch(error => toast(error.message));
    }
  }
}

// A lost reply is not a rejected command. Read fresh state without replaying the POST.
async function postSetup(path, fields) {
  try {
    const data = await api(path, {method: "POST", body: JSON.stringify(fields)});
    return {confirmed: true, data};
  } catch (error) {
    if (!(error instanceof ConnectionError)) throw error;
    return {confirmed: false};
  }
}

async function syncSetup() {
  try {
    return await refresh({full: true, silent: true, waitForResult: true});
  } catch {
    return false;
  }
}

async function refreshMode(change) {
  const refreshed = await syncSetup();
  if (state.modeChange === change) {
    change.offline = true;
    renderModeChange();
  }
  return refreshed;
}

function setupNotice(element, result) {
  element.dataset.needsRefresh = result;
  const retry = document.createElement("button");
  retry.type = "button";
  retry.className = "home-link";
  retry.textContent = "Обновить";
  retry.onclick = async () => {
    retry.disabled = true;
    try {
      if (!await syncSetup()) toast("Пока не удалось обновить данные. Попробуйте ещё раз.");
    } finally { retry.disabled = false; }
  };
  element.replaceChildren(result + " ", retry);
}

async function loadFullDiagnostics(options = {}) {
  if (state.fullDiagnosticsLoaded && !options.force) return;
  await refresh({ full: true, silent: Boolean(options.silent) });
}

function copySectionKey(event) {
  return event.ctrlKey && event.shiftKey && (event.code === "KeyC" || event.key.toLowerCase() === "c");
}

function stopAllKey(event) {
  return event.ctrlKey && !event.shiftKey && (event.code === "Period" || event.key === ".");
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
  const warning = $("#confirm-message");
  warning.textContent = message;
  const accept = $("#confirm-accept");
  accept.textContent = confirmLabel;
  accept.className = `btn ${danger ? "danger" : "primary"}`;
  return new Promise((resolve) => {
    dialog.returnValue = "";
    dialog.showModal();
    warning.scrollTop = 0;
    dialog.dataset.confirming = "true";
    dialog.onkeydown = (event) => {
      // Горячие клавиши основной страницы не должны менять контекст подтверждения.
      event.stopPropagation();
      // Длинное предупреждение можно прочесть, оставив фокус на «Отмена».
      if (!event.ctrlKey && !event.altKey && !event.metaKey &&
          ["PageUp", "PageDown", "Home", "End"].includes(event.key)) {
        event.preventDefault();
        const step = Math.max(24, warning.clientHeight - 24);
        if (event.key === "Home") warning.scrollTop = 0;
        else if (event.key === "End") warning.scrollTop = warning.scrollHeight;
        else warning.scrollTop += event.key === "PageUp" ? -step : step;
        return;
      }
      if (event.key === "F5" || copySectionKey(event) || stopAllKey(event) ||
          (event.ctrlKey && (/^[1-46-8lrs]$/i.test(event.key) || ["KeyR", "KeyL", "KeyS"].includes(event.code)))) {
        event.preventDefault();
      }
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
  stop_worker: {
    title: "Остановить текущее задание?",
    message: "Остальные профили останутся в очереди. Следующий сможет запуститься автоматически.",
    confirmLabel: "Остановить",
  },
  stop_telegram: {
    title: "Выключить управление из Telegram?",
    message: "Кнопки бота перестанут отвечать до включения. Итоги отправки продолжат приходить автоматически.",
    confirmLabel: "Выключить управление",
  },
  reset_runtime_flags: {
    title: "Снять паузу и запрос остановки?",
    message: "Ожидающие профили смогут запуститься автоматически в текущем режиме. Настройки и данные профилей сохранятся.",
    confirmLabel: "Снять паузу",
  },
};

async function runAction(action) {
  if (["start_telegram", "restart_all"].includes(action) && (state.telegramDirty || state.telegramBusy)) {
    toast(state.telegramBusy ? "Дождитесь завершения операции Telegram."
      : "Сохраните изменения Telegram или загрузите сохранённые настройки в разделе «Управление».");
    return false;
  }
  // Keep the process and queue that were visible when the dialog opened.
  const diag = state.diagnostics;
  const queue = diag?.worker_queue || {};
  const current = displayedWorker(diag);
  const worker = current ? {pid: current.pid, started_at: current.started_at ?? null} : undefined;
  if (action === "stop_worker") {
    if (!worker) return false;
    return performAction({action, worker});
  }
  if (action === "set_pause") {
    const paused = !queue.paused;
    if (!paused && (state.modeChange || state.unconfirmedLaunches.size)) {
      toast("Сначала проверьте режим и предыдущий запуск.");
      return false;
    }
    return performAction({action, paused, resume_token: paused ? undefined : queue.resume_token || ""});
  }
  if (!launchActions.has(action)) return performAction({action});
  if (state.restarting) return false;
  if (state.unconfirmedLaunches.size) {
    toast("Сначала проверьте предыдущий запуск.");
    return false;
  }
  if (state.modeChange) {
    toast("Перед запуском обновите режим.");
    return false;
  }
  if (action === "reset_runtime_flags") return performAction({action, resume_token: queue.resume_token || ""});
  const profile = diag?.profiles?.items?.find(item => item.key === diag.state?.active_profile);
  const check = diag?.state?.dry_run;
  if (!profile?.launch_revision || typeof check !== "boolean") {
    toast("Перед перезапуском обновите режим и профиль расписания.");
    return false;
  }
  const all = action === "restart_all";
  const payload = {action, profile_key: profile.key, dry_run: check, launch_revision: profile.launch_revision, worker};
  if (all && (queue.waiting?.length || queue.awaiting_login?.length)) payload.cancel_token = queue.cancel_token;
  const mode = check ? "Проверка без отправки." : "Возможна отправка сообщений в TikTok.";
  const warning = all ? "Очередь будет отменена. Настроенный бот Telegram перезапустится." : "Очередь сохранится.";
  const confirmed = await confirmAction({
    title: all ? "Перезапустить всё?" : "Перезапустить задание?",
    message: `Текущий запуск прервётся. Запустится профиль расписания «${profile.key}». ${mode} ${warning}`,
    confirmLabel: "Перезапустить",
  });
  if (!confirmed || state.modeChange || state.restarting) return false;
  state.restarting = true;
  renderMode(state.diagnostics, Boolean(state.diagnostics.state?.dry_run));
  try {
    return await performAction(payload);
  } finally {
    state.restarting = false;
    renderMode(state.diagnostics || {}, Boolean(state.diagnostics?.state?.dry_run));
  }
}

function controlAfterReconnect(payload, diag) {
  const queue = diag?.worker_queue;
  if (!queue || queue.error) return "";
  if (payload.action === "set_pause" && diag.state?.stop_requested) return "Остановка ещё не завершена.";
  if (payload.action === "set_pause" && queue.paused === payload.paused) {
    return queue.paused ? "Общая пауза включена." : "Общая пауза снята.";
  }
  if (payload.action === "stop_worker") {
    const current = displayedWorker(diag);
    if (!current && queue.current === null && !diag.worker?.running) return "Задание завершено.";
    if (current?.pid && (current.pid !== payload.worker.pid ||
        (current.started_at && current.started_at !== payload.worker.started_at))) {
      return "Уже выполняется другое задание.";
    }
  }
  return "";
}

async function performAction(payload) {
  const {action} = payload;
  const confirmation = ACTION_CONFIRMATIONS[action];
  if (confirmation && !(await confirmAction(confirmation))) return false;
  const stopping = ["stop_all", "restart_all", "restart_worker"].includes(action);
  const warning = $("#home-stop-error");
  if (stopping) warning.hidden = true;
  let result;
  try {
    result = action === "restart_worker" || action === "restart_all"
      ? await sendLaunch("/api/action", payload)
      : await api("/api/action", {method: "POST", body: JSON.stringify(payload)});
  } catch (error) {
    if (error instanceof UnconfirmedLaunch) return false;
    if (stopping) {
      warning.textContent = action === "stop_all" && error instanceof ConnectionError
        ? "Остановка не подтверждена. После восстановления связи проверьте очередь и бота."
        : error.message;
      warning.hidden = false;
    }
    if (stopping || ["stop_worker", "set_pause", "reset_runtime_flags"].includes(action)) {
      const refreshed = await syncSetup();
      if (refreshed && error instanceof ConnectionError) {
        const observed = controlAfterReconnect(payload, state.diagnostics);
        if (observed) {
          toast(observed);
          return false;
        }
      }
    }
    throw error;
  }
  const worker = result?.worker || result;
  if (action === "stop_all") toast("Работа остановлена. Расписание сохранено.");
  else if (action === "stop_worker") toast("Задание остановлено.");
  else if (action === "set_pause") toast(result.paused ? "Общая пауза включена." : "Общая пауза снята.");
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

function openAppPath(payload) {
  return api("/api/open-path", {method: "POST", body: JSON.stringify(payload)});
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

function restoreServiceFocus(control, status) {
  // Пока шёл запрос, пользователь мог перейти к другим настройкам.
  if (!control || document.activeElement !== document.body || !control.getClientRects().length) return;
  control.focus({preventScroll: true});
  if (status.textContent) status.scrollIntoView({block: "nearest"});
}

function activateView(view, logSource = null, shortcut = false) {
  const previous = state.activeView;
  const fromContent = document.activeElement?.closest(".view");
  const keyboardNav = document.activeElement?.matches(".nav-item:focus-visible");
  if (view !== "logs") {
    journal.stopWatch();
    ++state.logRequest;
    clearTimeout(state.logSearchTimer);
  }
  if (previous === "browser" && view !== "browser") resetLegacyRecovery();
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
  if (view !== previous || shortcut) window.scrollTo({top: 0, behavior: "instant"});
  $("#page-title").textContent = navButton ? navButton.textContent.trim() : "TikTok Heart";
  if (shortcut || keyboardNav || (fromContent && view !== previous)) {
    $(".view.active").focus({preventScroll: true});
  }
  if (["browser", "profiles", "services"].includes(view)) {
    loadFullDiagnostics().catch((error) => toast(error.message));
  }
  const contextProfile = previous === "profiles" ? state.selectedProfileKey
    : previous === "browser" ? $("#bot-profile").value
    : previous === "messages" ? state.messageScope
    : previous === "overview" ? state.launchProfileKey : null;
  if (view === "diagnostics") refreshAppChecks(contextProfile);
  if (view === "messages") {
    loadMessages().catch((error) => toast(error.message));
  }
  if (view === "overview") loadHomeProfile().catch(error => toast(error.message));
  if (view === "browser") loadLegacyRecovery();
  if (view === "services" && !state.telegramDirty) {
    loadTelegramSettings();
  }
  if (view === "services") updates.showVersion(state.diagnostics?.app?.version);
  if (view === "logs") {
    if (previous !== "logs") {
      state.logProfile = previous === "diagnostics" ? state.diagnosticProfileKey : contextProfile || state.launchProfileKey;
      activity.selectTab(logSource === "runs", !logSource);
      activity.resetFilters();
      state.logSource = logSource && logSource !== "runs" ? logSource : (state.logProfile ? preferredWorkerLog() : "launcher_log");
      $("#log-search").value = "";
      $("#log-filter").value = "all";
      state.logQuery = "";
    }
    loadLogs().catch(error => toast(error.message));
  }
}

function bindNavigation() {
  $$(".nav-item").forEach((button) => {
    button.addEventListener("click", () => activateView(button.dataset.view));
  });
}

async function refreshEditor(load) {
  // Temporarily disabling a field drops keyboard focus onto the document body.
  const field = document.activeElement;
  const scope = state.messageScope;
  const selection = field.selectionStart != null ? [field.selectionStart, field.selectionEnd] : null;
  try {
    await load();
  } finally {
    const lostFocus = document.activeElement === document.body ||
      (document.activeElement === field && field.matches(":disabled, [hidden]"));
    if (lostFocus && field.closest(".view.active") && scope === state.messageScope) {
      const messageAction = field.matches("#message-save, #message-compare, #message-use-shared");
      if (messageAction && !$("#message-compare").hidden) {
        $("#message-compare").focus();
      } else if (messageAction && (field.disabled || field.hidden)) {
        const editor = $("#message-editor");
        const next = $("#message-queue-note").hidden ? editor : $("#message-open-queue");
        next.focus();
        if (next === editor) $("#message-editor-state").scrollIntoView({block: "nearest"});
      } else if (!field.matches(":disabled")) {
        field.focus({preventScroll: true});
        if (selection) field.setSelectionRange(...selection);
      }
    }
  }
}

function bindActions() {
  $("#targets-list").addEventListener("input", event => {
    const field = event.target.closest("[data-streak-input]");
    if (!field) return;
    showStreakDraft(field);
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
      if (error instanceof UnconfirmedLaunch) return;
      toast(error.message);
    }
    if (result) {
      const notice = launchMessage(result, dryRun);
      toast(key === state.launchProfileKey ? notice : `${key} · ${notice}`);
      try { await refresh(); }
      catch { if (key === state.launchProfileKey) clearHomeProfile("Не удалось обновить состояние. Проверьте запуск."); }
    } else if (key === state.launchProfileKey) {
      await loadHomeProfile();
    }
  });
  const refreshMessages = bindMessageEditor();
  document.addEventListener("click", async event => {
    const button = event.target.closest('[data-remove-target]');
    if (!button) return;
    const profile = state.diagnostics?.profiles?.items?.find(p => p.key === button.dataset.profileKey);
    const index = Number(button.dataset.removeTarget);
    const target = profile?.targets?.[index];
    if (!target) return;
    const profileName = distinctProfileNames(state.diagnostics.profiles.items).get(profile.key);
    if (!await confirmAction({title: "Удалить адресата?", message: `Убрать ${target.name} из профиля ${profileName}? История сохранится.`, confirmLabel: "Удалить", danger:true})) return;
    button.disabled = true;
    try {
      const {confirmed, data} = await postSetup("/api/target-action", {
        action: "remove", profile_key: profile.key, index, target_name: target.name, profile_url: target.url || null,
      });
      const refreshed = await syncSetup();
      if (!refreshed) {
        state.staleRecipients.add(profile.key);
        renderProfiles(state.diagnostics);
      }
      if (!confirmed) {
        const updated = state.diagnostics?.profiles?.items?.find(item => item.key === profile.key);
        const absent = refreshed && Array.isArray(updated?.targets) &&
          !updated.targets.some(item => item.name === target.name || (target.url && item.url === target.url));
        toast(absent ? "Адресата больше нет в списке. Проверьте очередь."
          : "Удаление не подтверждено. Обновите список адресатов перед повтором.");
        return;
      }
      const notice = profileEditNotice("Адресат удалён", data);
      toast(refreshed ? notice : notice + " Обновите список адресатов.");
    } catch (error) {
      toast(error.message);
    } finally {
      button.disabled = false;
    }
  });
  bindBrowserActions();
  bindQueueActions();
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
    delete status.dataset.needsRefresh;
    button.disabled = true;
    try {
      const {confirmed, data} = await postSetup("/api/profile-action", {action: "create", profile_key: name.trim()});
      const key = confirmed ? data.key : name.trim();
      const refreshed = await syncSetup();
      const listed = refreshed && state.diagnostics.profiles?.items?.some(item => item.key === key);
      if (!confirmed && !listed) {
        throw new Error("Нет подтверждения. Нажмите «Обновить» и проверьте список профилей перед повтором.");
      }
      const unchanged = $("#new-profile-key").value === name;
      if (unchanged) {
        form.reset();
        if (listed && state.activeView === "profiles" && state.selectedProfileKey === selected) {
          state.selectedProfileKey = key;
          renderProfiles(state.diagnostics);
        }
      }
      const result = confirmed ? `Профиль ${key} создан.` : `Профиль ${key} уже в списке.`;
      if (!refreshed) setupNotice(status, result);
      else if (listed && unchanged && state.activeView === "profiles" && state.selectedProfileKey === key &&
          (document.activeElement === document.body || form.contains(document.activeElement)) &&
          !$("#targets-list .target-item") && !$("#new-target-name").value && !$("#new-target-url").value) {
        const target = $("#add-target-form");
        const hint = $("#target-create-status");
        $("#targets-list").before(hint);
        hint.textContent = result + " Добавьте адресата.";
        focusSetupForm(target);
      } else toast(result + " Добавьте адресата и войдите в TikTok.");
    } catch (error) {
      if ($("#new-profile-key").value === name) status.textContent = error.message;
      else toast(`Профиль ${name.trim()}. ${error.message}`);
    }
    finally { button.disabled = false; }
  });

  $("#add-target-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const profileKey = form.dataset.profile;
    if (pendingTargetAdds.has(profileKey)) return;
    const button = form.querySelector("button");
    const status = $("#target-create-status");
    if (!form.contains(status)) form.append(status);
    delete status.dataset.loginHint;
    delete status.dataset.needsRefresh;
    if (!profileKey || profileKey !== state.selectedProfileKey) { status.textContent = "Сначала создайте или выберите профиль."; return; }
    const name = $("#new-target-name").value;
    const url = $("#new-target-url").value;
    status.textContent = "";
    pendingTargetAdds.add(profileKey);
    button.disabled = true;
    try {
      const {confirmed} = await postSetup("/api/target-action", {
        action: "add", profile_key: profileKey, target_name: name.trim(), profile_url: url.trim()
      });
      const refreshed = await syncSetup();
      if (!refreshed) {
        state.staleRecipients.add(profileKey);
        renderProfiles(state.diagnostics);
      }
      if (!confirmed) {
        const profile = state.diagnostics?.profiles?.items?.find(item => item.key === profileKey);
        const handle = url.trim().replace(/^https:\/\/(www\.)?tiktok\.com\//, "").split(/[/?#]/)[0];
        if (!refreshed || !profile?.targets?.some(item =>
          item.name === name.trim() && item.url === "https://www.tiktok.com/" + handle)) {
          throw new Error("Нет подтверждения. Нажмите «Обновить» и проверьте список адресатов перед повтором.");
        }
      }
      const outcome = confirmed ? "Адресат добавлен." : "Адресат уже в списке.";
      if (form.dataset.profile === profileKey && name === $("#new-target-name").value && url === $("#new-target-url").value) form.reset();
      const saved = targetDrafts.get(profileKey);
      if (saved?.name === name && saved.url === url) targetDrafts.delete(profileKey);
      if (!refreshed && form.dataset.profile === profileKey) {
        status.dataset.loginHint = profileKey;
        setupNotice(status, outcome);
      } else if (state.activeView === "profiles" && form.dataset.profile === profileKey &&
          !$("#profile-import-shortcut").hidden && !$("#new-target-name").value && !$("#new-target-url").value) {
        status.dataset.loginHint = profileKey;
        status.textContent = outcome + " Следующий шаг — войти в TikTok для этого профиля.";
        if (document.activeElement === document.body || form.contains(document.activeElement)) {
          const login = $("#profile-import-shortcut");
          const heading = login.closest(".editor-heading");
          heading.after(status);
          login.focus({preventScroll: true});
          heading.scrollIntoView({block: "nearest"});
        }
      } else {
        toast(`Профиль ${profileKey}. ${outcome}`);
      }
    } catch (error) {
      if (form.dataset.profile === profileKey) status.textContent = error.message;
      else toast(`Профиль ${profileKey}. ${error.message}`);
    } finally {
      pendingTargetAdds.delete(profileKey);
      if (form.dataset.profile === profileKey) button.disabled = false;
    }
  });

  $("#view-profiles").addEventListener("click", event => {
    const button = event.target.closest("[data-login-profile]");
    if (!button || button.hidden) return;
    if (state.loginInProgress) { toast("Сначала завершите или отмените вход."); return; }
    const key = button.dataset.loginProfile;
    if (!key || !Array.from($("#bot-profile").options).some(option => option.value === key)) {
      toast("Профиль недоступен. Обновите список профилей.");
      return;
    }
    $("#bot-profile").value = key;
    activateView("browser");
    loadSelectedBrowserProfile().catch((error) => toast(error.message));
  });

  document.addEventListener("click", async (event) => {
    const button = event.target.closest("[data-action]");
    if (!button) return;
    const restoreFocus = document.activeElement === button;
    button.disabled = true;
    button.setAttribute("aria-busy", "true");
    try {
      await runAction(button.dataset.action);
    } catch (error) {
      toast(error.message);
    } finally {
      button.removeAttribute("aria-busy");
      button.disabled = Boolean(state.modeChange || state.restarting || state.unconfirmedLaunches.size) && launchActions.has(button.dataset.action);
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
      const result = await openAppPath(payload);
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
      await openAppPath({ path: result.path });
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
    const dryRun = Boolean(state.diagnostics?.state?.dry_run);
    try {
      const result = await postProfileAction({
        action: op, profile_key: key,
        pid: button.dataset.pid ? Number(button.dataset.pid) : undefined,
        started_at: button.dataset.startedAt ? Number(button.dataset.startedAt) : undefined,
        launch_revision: button.dataset.launchRevision,
        cancel_token: button.dataset.cancelToken,
      });
      toast(op === "start" ? launchMessage(result, dryRun)
        : op === "stop" ? "Отправка профиля остановлена" : op === "cancel_queue" ? "Ожидание отменено"
        : op === "set_active" ? "Профиль выбран для расписания" : "Профиль обновлён");
      await refresh({ full: true });
    } catch (error) {
      if (error instanceof UnconfirmedLaunch) return;
      toast(error.message);
      if (["start", "stop", "cancel_queue"].includes(op)) {
        await refresh({full: true}).catch(refreshError => toast(refreshError.message));
      }
    }
  });

  document.addEventListener("click", async (event) => {
    const button = event.target.closest("[data-target-action]");
    if (!button || button.disabled) return;
    const row = button.closest(".target-item");
    const profileKey = button.dataset.profileKey;
    const displayedRecipient = () => {
      const profile = state.diagnostics?.profiles?.items?.find(item => item.key === profileKey);
      return profile?.targets?.find(item => recipientId(profileKey, item) === row.dataset.recipient);
    };
    let value = 0;
    button.disabled = true;
    try {
      let streakInput, expectedStreak;
      const profileUrl = row.dataset.profileUrl;
      const visible = button.dataset.targetAction === "confirm_visible";
      if (button.dataset.unconfirmed === "true") {
        const confirmed = await confirmAction(visible ? {
          title: "Сообщение есть в чате?",
          message: "Для адресата «" + button.dataset.targetName + "» начнётся пауза с текущего момента. Серия останется прежней.",
          confirmLabel: "Да, включить паузу",
          danger: false,
        } : {
          title: "Разрешить новую попытку?",
          message: "Повторная попытка может создать дубликат. Вы проверили чат TikTok и убедились, что сообщения там нет?",
          confirmLabel: "Проверил, разрешить",
        });
        if (!confirmed) return;
      }
      if (button.dataset.targetAction === "set_streak") {
        streakInput = button.closest(".target-item")?.querySelector("[data-streak-input]");
        if (!streakInput?.reportValidity()) return;
        value = streakInput.valueAsNumber;
        const saved = streakInput.defaultValue;
        expectedStreak = saved === "" ? null : Number(saved);
        if (streakInput.hasAttribute("data-conflict")) {
          const confirmed = await confirmAction({
            title: "Серия изменилась",
            message: (saved ? "Сейчас сохранено " + saved + "." : "Сохранённое число недоступно.") +
              " Записать " + value + " для «" + button.dataset.targetName + "»?",
            confirmLabel: "Сохранить " + value,
            danger: false,
          });
          if (!confirmed) return;
          if (!streakInput.isConnected || saved !== streakInput.defaultValue || value !== streakInput.valueAsNumber) {
            toast("Данные изменились. Проверьте адресата и число дней.");
            return;
          }
        }
      }
      const result = await api("/api/target-action", {
        method: "POST",
        body: JSON.stringify({
          action: button.dataset.targetAction,
          expected_streak: expectedStreak,
          reviewed_guard: button.dataset.unconfirmed === "true" ? button.dataset.guardRevision : "",
          profile_key: button.dataset.profileKey,
          profile_url: profileUrl,
          target_name: button.dataset.targetName,
          value,
        }),
      });
      if (streakInput) {
        if (result?.value !== value) throw new ConnectionError("Число дней не подтверждено.");
        streakInput.defaultValue = String(value);
        showStreakDraft(streakInput, false);
        const fresh = await syncSetup();
        const target = displayedRecipient();
        const current = target?.state?.streak_count;
        const prefix = state.selectedProfileKey === profileKey ? "" : `Профиль ${profileKey}. `;
        if (fresh && current !== value) {
          toast(prefix + (Number.isInteger(current) ? `Серия изменилась. Сейчас в списке: ${current}.`
            : "Не удалось сверить серию. Проверьте список адресатов."));
          return;
        }
        // Switching profiles reuses the last snapshot even if a refresh failed.
        if (!fresh && target?.state && current === expectedStreak) target.state.streak_count = value;
        toast(prefix + `Серия сохранена: ${value}` + (fresh ? "" : ". Обновите список адресатов."));
        return;
      }
      toast(visible ? "Проверка сохранена. Началась пауза" :
        button.dataset.unconfirmed === "true" ? "Новая попытка разрешена" : "Пауза сброшена");
      await refresh({ full: true });
    } catch (error) {
      if (button.dataset.targetAction === "set_streak") {
        // A read already in flight cannot tell us whether this save succeeded.
        const fresh = await syncSetup();
        if (error instanceof ConnectionError) {
          const target = displayedRecipient();
          if (!fresh && target) {
            pendingStreakReads.set(row, target);
            showStreakDraft(row.querySelector("[data-streak-input]"));
          }
          toast(fresh && target?.state?.streak_count === value ? `В списке уже сохранена серия: ${value}`
            : "Нет подтверждения. Обновите список и проверьте серию перед повтором.");
          return;
        }
      }
      toast(error.message);
    } finally {
      button.disabled = button.dataset.targetAction === "set_streak" && pendingStreakReads.has(row);
    }
  });

  $("#verify-launch").addEventListener("click", verifyLaunches);
  $("#refresh-button").addEventListener("click", () => {
    if (state.unconfirmedLaunches.size) return verifyLaunches();
    if (state.activeView === "messages") {
      refreshMessages().catch(error => toast(error.message));
    }
    if (state.activeView === "browser") loadLegacyRecovery();
    if (state.activeView === "services" && !state.telegramDirty) refreshEditor(loadTelegramSettings);
    if (state.activeView === "diagnostics" && !state.diagnosticBusy) refreshAppChecks();
    const full = state.fullDiagnosticsLoaded || isAdvancedView(state.activeView);
    refresh({ full }).catch((error) => toast(error.message));
  });
  $("#refresh-toggle").addEventListener("click", () => {
    state.autoRefresh = !state.autoRefresh;
    if (!state.autoRefresh) journal.stopWatch();
    else if (state.activeView === "logs" && !readingEventHistory()) loadLogs();
    updateEventMode();
    $("#refresh-toggle").classList.toggle("on", state.autoRefresh);
    $("#refresh-toggle").textContent = state.autoRefresh ? "Включено" : "Выключено";
  });
  let themeTimer;
  let themeRows = [];
  function finishThemeChange() {
    document.documentElement.classList.remove("theme-changing");
    for (const row of themeRows) row.classList.remove("theme-visible");
    themeRows = [];
  }
  $("#theme-toggle").addEventListener("click", () => {
    clearTimeout(themeTimer);
    if (!document.hidden && matchMedia("(prefers-reduced-motion: no-preference)").matches) {
      // Read layout before writing classes. Large journals can contain 900 rows.
      const visible = [];
      for (const id of ["logs", "run-list", "profiles-list", "targets-list"]) {
        const list = document.getElementById(id);
        if (!list?.closest(".view.active")) continue;
        const box = list.getBoundingClientRect();
        const top = Math.max(0, box.top);
        const bottom = Math.min(innerHeight, box.bottom);
        if (top >= bottom) continue;
        const rows = list.children;
        if (list.id === "logs") {
          // Event rows are stacked, but may wrap and have different heights.
          // Locate the first intersecting line without measuring the full page.
          for (let row = firstVisibleLogRow(list, rows, top); row; row = row.nextElementSibling) {
            if (row.getBoundingClientRect().top >= bottom) break;
            visible.push(row);
          }
        } else {
          for (const row of rows) {
            const rect = row.getBoundingClientRect();
            if (rect.top < bottom && rect.bottom > top) visible.push(row);
          }
        }
      }
      for (const row of themeRows) row.classList.remove("theme-visible");
      themeRows = visible;
      for (const row of themeRows) row.classList.add("theme-visible");
      document.documentElement.classList.add("theme-changing");
      themeTimer = setTimeout(finishThemeChange, 380);
    } else {
      finishThemeChange();
    }
    applyTheme(state.theme === "dark" ? "light" : "dark");
  });
  for (const button of $$("[data-change-mode]")) {
    button.addEventListener("click", async () => {
      if (button.disabled) return;
      if (state.modeChange?.offline) {
        const change = state.modeChange;
        change.offline = false;
        renderModeChange();
        await refreshMode(change);
        return;
      }
      if (state.modeChange) return;
      const fromMessages = button.id === "message-to-check";
      const key = state.messageScope;
      if (fromMessages && (!key || button.hidden || $("#message-next").hidden)) return;
      const enabled = fromMessages || button.dataset.check !== "true";
      const queue = state.diagnostics?.worker_queue;
      const warning = queue?.waiting?.length || queue?.awaiting_login?.length
        ? " Заявки прежнего режима потребуется запустить заново." : "";
      const accepted = await confirmAction({
        title: enabled ? "Включить проверку без отправки?" : "Разрешить отправку сообщений?",
        message: (enabled
          ? "Для всех профилей, включая запуски по расписанию, приложение будет проверять чаты без отправки сообщений в TikTok. Режим действует, пока вы его не смените."
          : "Для всех профилей следующие запуски, в том числе по расписанию, смогут отправлять сообщения в TikTok.") + warning,
        confirmLabel: enabled ? "Включить проверку" : "Разрешить отправку",
        danger: !enabled,
      });
      if (!accepted || button.disabled || state.modeChange) return;
      if (fromMessages && (button.hidden || !returnFromMessages(key, false))) return;
      const change = {settled: false, confirmed: null, offline: false};
      state.modeChange = change;
      ++state.homeRequest;
      renderModeChange();
      let errorMessage = "";
      try {
        const {confirmed, data} = await postSetup("/api/action", {action: "set_dry_run", enabled});
        if (confirmed && data?.dry_run === enabled) change.confirmed = enabled;
      } catch (error) {
        errorMessage = error.message;
      }
      change.settled = true;
      renderModeChange();
      const refreshed = await refreshMode(change);
      if (errorMessage) toast(errorMessage);
      else if (refreshed && state.diagnostics?.state?.dry_run === enabled) {
        toast(enabled ? "Включена проверка без отправки." : "Отправка сообщений разрешена.");
      } else if (refreshed) toast("Режим не изменился. Проверьте данные.");
    });
  }
  $("#mode-toggle").addEventListener("click", () => {
    applyUiMode(state.uiMode === "simple" ? "advanced" : "simple");
  });
  $("#diagnostic-technical-summary").addEventListener("toggle", (event) => {
    if (event.currentTarget.open) {
      loadFullDiagnostics().catch((error) => toast(error.message));
    }
  });

  bindEventViewer();

  for (const input of $$("#schedule-enabled, #schedule-12h")) {
    input.addEventListener("change", () => {
      const schedule = state.diagnostics?.worker_schedule || {};
      const enabled = $("#schedule-enabled").checked;
      const repeat = $("#schedule-12h");
      if (!enabled) repeat.checked = false;
      state.scheduleDirty = scheduleState(schedule) === "unknown" ||
        enabled !== (scheduleState(schedule) === "enabled") || (enabled && repeat.checked !== Boolean(schedule.every_12_hours));
      $("#schedule-result").textContent = "";
      renderSchedule(schedule);
    });
  }
  $("#schedule-save").addEventListener("click", async () => {
    const button = $("#schedule-save");
    if (state.scheduleSaveInFlight) return;
    const status = $("#schedule-result");
    const control = document.activeElement === button ? button : null;
    status.dataset.error = "false";
    status.textContent = "";
    state.scheduleSaveInFlight = true;
    button.disabled = true;
    const oldText = button.textContent;
    button.textContent = "Сохраняю";
    let saved = false;
    try {
      $("#schedule-enabled").disabled = $("#schedule-12h").disabled = true;
      const {confirmed, data} = await postSetup("/api/schedule", {
        enabled: $("#schedule-enabled").checked,
        every_12_hours: $("#schedule-12h").checked,
      });
      if (data?.busy) {
        status.dataset.error = "true";
        status.textContent = "Расписание уже сохраняется. Ваши изменения не применены. Повторите позже.";
        return;
      }
      if (!confirmed || data?.save_confirmed !== true) {
        status.dataset.error = "true";
        status.textContent = confirmed
          ? "Windows не подтвердила настройки. Проверьте расписание на главной."
          : "Ответ не получен. Проверьте расписание на главной. Повторный запрос не отправлялся.";
        await refresh({fresh: true, silent: true, waitForResult: true}).catch(() => {
          status.textContent = "Сохранение не подтверждено. Нажмите «Обновить» и проверьте расписание.";
        });
        return;
      }
      saved = true;
      state.scheduleDirty = false;
      status.textContent = "Автозапуск сохранён.";
      await refresh({fresh: true, silent: true, waitForResult: true});
    } catch (error) {
      status.dataset.error = "true";
      status.textContent = saved
        ? "Автозапуск сохранён. Не удалось обновить данные. Нажмите «Обновить»."
        : error.message;
    } finally {
      state.scheduleSaveInFlight = false;
      renderSchedule(state.diagnostics?.worker_schedule || {});
      button.textContent = oldText;
      restoreServiceFocus(control, status);
    }
  });

  for (const button of $$("#worker-self-test-button, #overview-worker-self-test-button")) {
    button.addEventListener("click", () => runWorkerSelfTestFromButton(button));
  }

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
      if (result.path) await openAppPath({path: parentPath(result.path)});
    } catch (error) {
      toast(error.message);
    } finally {
      button.disabled = false;
    }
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
  if (state.unconfirmedLaunches.has(key)) {
    markPendingLaunch($("#launch-selected"));
    showHomeAction("verify-launch", "Проверить запуск");
    return homeStatus("warn", "Нет ответа о запуске", "Можно проверить результат без повторного запуска.");
  }
  if ($("#home-next-step").dataset.destination === "verify-launch") showHomeAction(null);
  if (state.modeChange) {
    const {offline, confirmed} = state.modeChange;
    const launch = $("#launch-selected");
    launch.disabled = true;
    launch.textContent = offline ? "Запуск недоступен" : "Обновляем…";
    setPlainText("#launch-readiness", "");
    if (!offline) return homeStatus("wait", "Проверяем режим…");
    const mode = confirmed === null ? "Режим не подтверждён" : confirmed ? "Проверка без отправки" : "Отправка разрешена";
    return homeStatus("warn", mode, "Обновите данные перед запуском.");
  }
  if (!state.diagnostics && !key) {
    return document.documentElement.dataset.connection === "offline"
      ? homeStatus("warn", "Не удалось загрузить данные", "Связь с приложением прервалась. Отправка и очередь могут продолжать работу.")
      : homeStatus("info", "Загружаем данные…");
  }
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
  if (status.addTarget && status.action === "profiles" && !queue.duplicate_targets && !queue.unconfirmed_count && status.kind === "warn") {
    return homeStatus("info", "Настройка профиля", "Укажите имя и ссылку на профиль TikTok. Затем проверьте вход в разделе «Браузер».");
  }
  if (status.kind === "warn" || status.kind === "bad") {
    const details = {
      queue: status.accessChanged ? "Отмените старую заявку в очереди."
        : state.diagnostics?.state?.settings_recovered_at ? recoveryHint : (status.position ? `Место в очереди: ${status.position}. ` : "") + "Продолжите работу в очереди, когда будете готовы.",
      browser: "Подтвердите вход для этого профиля.",
      messages: "Выберите общий набор или добавьте свой текст.",
      profiles: queue.duplicate_targets ? "Проверьте имена и ссылки в профиле."
        : queue.unconfirmed_count ? "Проверьте чат TikTok перед повтором."
        : "",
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
  if (document.hidden) journal.stopWatch();
  if (!document.hidden && state.autoRefresh) {
    refresh({ silent: true }).catch((error) => toast(error.message));
  }
});

function bindShortcuts() {
  const sidebar = $(".sidebar");
  const updateScrollInset = () => {
    const inset = sidebar.offsetWidth >= document.documentElement.clientWidth - 1 && getComputedStyle(sidebar).position === "sticky"
      ? sidebar.offsetHeight : 0;
    document.documentElement.style.setProperty("--nav-inset", inset + "px");
  };
  new ResizeObserver(updateScrollInset).observe(sidebar);
  matchMedia("(max-height: 480px)").addEventListener("change", updateScrollInset);
  updateScrollInset();

  document.addEventListener("keydown", async (event) => {
    if (event.altKey || event.isComposing || event.defaultPrevented) return;
    if (event.key === "Tab") {
      // Chromium can leave part of the focus ring under the wrapped navigation.
      requestAnimationFrame(() => {
        const field = document.activeElement;
        if (!field?.closest(".workspace") || field.matches(".view")) return;
        const rect = field.getBoundingClientRect();
        const top = parseFloat(getComputedStyle(document.documentElement).scrollPaddingTop) || 0;
        if (rect.top < top + 5 || rect.bottom > innerHeight - 5) {
          field.scrollIntoView({block: "nearest", inline: "nearest", behavior: "instant"});
        }
      });
      return;
    }
    if (event.ctrlKey && !event.shiftKey && state.activeView === "messages" &&
        (event.code === "KeyS" || event.key.toLowerCase() === "s")) {
      event.preventDefault();
      if (!event.repeat && !state.updateEditingLocked && !$("dialog[open]")) $("#message-save").click();
      return;
    }
    const refreshKey = event.ctrlKey && (event.code === "KeyR" || event.key.toLowerCase() === "r");
    if (event.key === "F5" || (refreshKey && !event.shiftKey)) {
      event.preventDefault();
      if (!event.repeat) $("#refresh-button").click();
      return;
    }
    if (document.documentElement.classList.contains("settings-blocked")) return;
    const searchLogs = event.ctrlKey && !event.shiftKey && (event.code === "KeyL" || event.key.toLowerCase() === "l");
    if (searchLogs || (event.ctrlKey && !event.shiftKey && event.key === "8")) {
      event.preventDefault();
      if (event.repeat) return;
      if (state.uiMode === "simple") applyUiMode("advanced");
      if (searchLogs) activity.selectTab(false);
      activateView("logs", searchLogs ? preferredWorkerLog() : null, !searchLogs);
      if (searchLogs) $("#log-search").focus();
      return;
    }
    if (event.ctrlKey && !event.shiftKey && /^[0-9]$/.test(event.key)) {
      const item = $('.nav-item[aria-keyshortcuts="Control+' + event.key + '"]');
      if (!item) return;
      event.preventDefault();
      activateView(item.dataset.view, null, true);
      return;
    }
    if (copySectionKey(event)) {
      event.preventDefault();
      if (event.repeat) return;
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
    if (stopAllKey(event)) {
      event.preventDefault();
      if (!event.repeat) runAction("stop_all").catch((error) => toast(error.message));
    }
  });
}

applyTheme(state.theme);
applyUiMode(state.uiMode);
bindNavigation();
bindSettingsRecovery();
bindActions();
journal.bind();
activity.bind();
$("#update-notice-open").addEventListener("click", () => {
  if (state.activeView !== "services") activateView("services");
  const status = $("#update-status");
  const target = !status.hidden && !status.disabled ? status : $("#update-message");
  target.focus({preventScroll: true});
  target.scrollIntoView({block: "center"});
});
updates.bind();
bindAppChecks();
bindShortcuts();
refresh({ startup: true }).catch((error) => toast(error.message));
startAutoRefresh();
startQueueClock();
