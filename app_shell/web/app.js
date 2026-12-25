const state = {
  diagnostics: null,
  autoRefresh: true,
  autoRefreshIntervalMs: 30000,
  lastRefreshAt: 0,
  connectionNotice: "",
  theme: readPreference("theme"),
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
};

function readPreference(key) {
  try { return localStorage.getItem("tiktok-heart-" + key); }
  catch { return null; }
}

function savePreference(key, value) {
  // При запрете localStorage настройки действуют до закрытия окна.
  try { localStorage.setItem("tiktok-heart-" + key, value); } catch {}
}

const $ = (selector) => document.querySelector(selector);
const $$ = (selector) => Array.from(document.querySelectorAll(selector));

async function copyWithNotice(value, success, failure) {
  try {
    await navigator.clipboard.writeText(value);
    toast(success, "ok");
  } catch {
    toast(failure, "error");
  }
}

function showError(error) {
  toast(error.message, "error");
}

function toast(message, kind = "info") {
  // The first connection error already has an inline explanation and retry action.
  if (message === state.connectionNotice && $("#view-overview").matches(".active.startup-error")) return;
  const node = $("#toast");
  if ($("#confirm-dialog")?.open) {
    // Под затемнением уведомление может исчезнуть раньше, чем его увидят.
    node._pendingMessage = {message, kind};
    return;
  }
  delete node._pendingMessage;
  node.dataset.kind = kind;
  if (node.textContent !== message) node.textContent = message;
  node.classList.add("show");
  node.classList.remove("above-editor");
  // A just-disabled button can already have lost focus when its reply arrives.
  const notice = node.getBoundingClientRect();
  const interactive = ".view :is(button, input, textarea, select, summary)";
  const control = document.activeElement?.closest(interactive) ||
    document.elementFromPoint(notice.left + notice.width / 2, notice.top + notice.height / 2)
      ?.closest(interactive);
  if (control) {
    const field = control.getBoundingClientRect();
    const inset = parseFloat(document.documentElement.style.getPropertyValue("--nav-inset")) || 0;
    if (field.right > notice.left && field.bottom > notice.top - 10 && field.top - inset > innerHeight - field.bottom) {
      node.classList.add("above-editor");
    }
  }
  clearTimeout(node._timer);
  const duration = Math.max(3200, Math.min(8500, String(message).length * 60));
  node._timer = setTimeout(() => node.classList.remove("show"), duration);
}

// Only a transport failure can leave previously authorised journal rows visible.
class ConnectionError extends Error {}
class UnconfirmedLaunch extends Error {}

async function api(path, options = {}) {
  const isGet = String(options.method || "GET").toUpperCase() === "GET";
  const {timeoutMs, headers = {}, signal, ...fetchOptions} = options;
  const controller = new AbortController();
  const cancel = () => controller.abort();
  const timer = window.setTimeout(cancel, Math.max(1000, timeoutMs || (isGet ? 20000 : 180000)));
  if (signal?.aborted) cancel();
  else signal?.addEventListener("abort", cancel, {once: true});
  const requestPath = isGet
    ? `${path}${path.includes("?") ? "&" : "?"}_=${Date.now()}`
    : path;
  try {
    const response = await fetch(requestPath, {
      headers: { "Content-Type": "application/json", ...headers },
      cache: "no-store",
      signal: controller.signal,
      ...fetchOptions,
    });
    if (isGet && [502, 503, 504].includes(response.status) &&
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
    if (error?.name === "AbortError") {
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

function postJson(path, fields, options = {}) {
  return api(path, {...options, method: "POST", body: JSON.stringify(fields)});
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
}

function backupSummary(count, bytes) {
  const total = Number(count || 0);
  return total > 0 ? `${total} · ${formatBytes(bytes)}` : "нет";
}

function formatDuration(seconds) {
  const left = Math.round(Number(seconds || 0));
  if (left <= 0) return "сейчас";
  const hours = Math.floor(left / 3600);
  const minutes = Math.floor(left / 60) % 60;
  const secs = left % 60;
  if (hours > 0) return `${hours} ч ${minutes} мин`;
  if (minutes > 0) return `${minutes} мин ${secs.toString().padStart(2, "0")} с`;
  return `${secs} с`;
}

function scheduleState(schedule = {}) {
  if (schedule.error || schedule.available === false || schedule.state === "unknown" || schedule.installed == null) return "unknown";
  return schedule.installed && schedule.enabled !== false ? "enabled" : "disabled";
}

function scheduleSummary(schedule = {}) {
  const status = scheduleState(schedule);
  const enabled = status === "enabled";
  const pending = schedule.state === "pending";
  const time = schedule.next_run_time || "";
  const raw = String(time).trim();
  const date = raw.match(/^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})(?::(\d{2}))?/);
  const compact = date ? `${date[3]}.${date[2]} ${date[4]}:${date[5]}` : raw;
  const seconds = Number(schedule.next_run_timestamp);
  const next = Number.isFinite(seconds) && seconds > 0 ? seconds * 1000
    : date ? new Date(date[1], date[2] - 1, date[3], date[4], date[5], date[6] || 0).getTime() : NaN;
  const stale = Boolean(enabled && schedule.every_12_hours && (schedule.next_run_stale || next < Date.now() - 60000));
  const label = pending ? "Проверяем…" : {unknown: "Нет данных", enabled: "Включён", disabled: "Выключен"}[status];
  return {
    status, label, stale,
    clock: enabled && !stale && date ? date[4] + ":" + date[5] : "",
    day: enabled && !stale && date ? shortDay(new Date(date[1], date[2] - 1, date[3])) : "",
    kind: pending ? "info" : enabled && !stale ? "ok" : "warn",
    short: !enabled ? label : stale ? "Проверьте время" : compact || "Включён",
    title: !enabled ? "" : stale ? "Просрочено: " + time : time,
    meta: scheduleMetaLabel(schedule, status, stale),
  };
}

function scheduleMetaLabel(schedule, status, stale) {
  if (schedule.state === "pending") return "Читаем расписание Windows";
  if (schedule.other_installation) return "Расписание настроено для другой папки";
  if (status === "unknown") return "Состояние задач не удалось прочитать";
  if (!schedule.installed) return "ручной режим";
  if (schedule.enabled === false) return "Задачи Windows отключены";
  if (stale) return "Дата в прошлом. Сохраните расписание заново.";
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
  return ["critical", "warning", "ok"].includes(status) ? status : "info";
}

function badgeKind(status) {
  if (["critical", "bad", "error"].includes(status)) return "bad";
  if (status === "warning" || status === "warn") return "warn";
  return status === "ok" || status === "ready" ? "ok" : "";
}

const motionPreference = matchMedia("(prefers-reduced-motion: no-preference)");
const motionAllowed = () => !document.hidden && motionPreference.matches;
motionPreference.addEventListener("change", () => {
  if (motionPreference.matches) return;
  // CSS отключает переходы стилей, но animate() продолжает менять высоту и положение.
  delete $(".workspace").dataset.travel;
  for (const effect of document.getAnimations()) effect.cancel();
});
const pendingEffects = new WeakMap();
function flashChange(node) {
  if (!node || document.hidden || node.closest(".view:not(.active)")) return;
  if (!motionPreference.matches && node.id !== "refresh-state") return;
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
  const dark = theme === "dark";
  state.theme = dark ? "dark" : "light";
  document.documentElement.dataset.theme = state.theme;
  const button = $("#theme-toggle");
  button.classList.toggle("on", dark);
  button.setAttribute("aria-pressed", String(dark));
  button.title = dark ? "Включить светлую тему" : "Включить тёмную тему";
  savePreference("theme", state.theme);
}

function renderDiagnostics(diag) {
  state.diagnostics = diag;
  state.fullDiagnosticsLoaded = true;
  state.staleRecipients.clear();
  for (const notice of $$("[data-needs-refresh]")) {
    notice.textContent = notice.dataset.needsRefresh;
    delete notice.dataset.needsRefresh;
  }
  renderLiveStatus(diag, true);
  renderHealthSignals((diag.health || {}).signals || []);
  renderRecommendations(diag.health || {});
  renderSelectors(diag);
  loadSelectedBrowserProfile(diag.browser_profile).catch(showError);
  renderProfiles(diag);
  renderDiagnosticsPanel(diag);
}

function displayedWorker(diag) {
  return diag?.worker_queue?.current || (diag?.worker?.running ? diag.worker : null);
}

async function watchDisplayedWorker(diag) {
  const worker = displayedWorker(diag);
  $('[data-action="stop_worker"]').hidden = !worker;
  if (!worker?.pid) {
    state.workerWatch = null;
    return;
  }
  // Один запрос ждёт выхода процесса в Windows. Быстрый пропуск тоже завершает ожидание.
  const query = new URLSearchParams({pid: worker.pid, started_at: worker.started_at ?? ""}).toString();
  if (state.workerWatch?.id === query) return;
  const watch = {id: query};
  state.workerWatch = watch;
  try {
    const result = await api(`/api/worker-exit?${query}`, {timeoutMs: 2 * 60 * 60 * 1000 + 10000});
    if (state.workerWatch !== watch) return;
    if (result?.changed) {
      watch.exited = true;
      ++state.homeRequest;
      await refresh({fresh: true, silent: true, waitForResult: true});
      return;
    }
  } catch {
    // При потере связи следующий обычный запрос заново проверит состояние.
  }
  if (state.workerWatch === watch) state.workerWatch = null;
}

const launchActions = new Set(["restart_worker", "restart_all", "reset_runtime_flags"]);

function renderMode(diag, dryRun = Boolean(diag.state?.dry_run)) {
  const change = state.modeChange;
  const busy = Boolean(change || state.restarting || state.unconfirmedLaunches.size);
  for (const action of launchActions) {
    const button = document.querySelector('[data-action="' + action + '"]');
    button.disabled = busy || button.hasAttribute("aria-busy");
  }
  if (change) dryRun = change.confirmed;
  const unknown = dryRun === null;
  const pending = change?.offline ? "Режим не подтверждён" : "Проверяем режим…";
  setPlainText("#home-mode", unknown ? pending : dryRun ? "Проверка без отправки" : "Отправка сообщений");
  $("#retry-mode").hidden = !change?.offline;
  renderMessageNextStep(undefined, diag, dryRun);
  for (const button of $$("[data-change-mode]")) {
    if (button.id === "retry-mode") {
      button.disabled = button.hidden;
      continue;
    }
    button.dataset.check = String(dryRun);
    button.disabled = busy || !diag.state || Boolean(displayedWorker(diag));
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

function renderLiveStatus(diag, rebuildingProfiles = false) {
  updates.showVersion(diag.app?.version ?? state.diagnostics?.app?.version);
  watchDisplayedWorker(diag);
  renderTelegramControls(diag);
  renderWorkerQueue(diag.worker_queue || {}, Boolean(diag.state?.stop_requested));
  if (!rebuildingProfiles) {
    renderProfileRunControls(diag);
    renderProfileLoginShortcut(diag);
  }
  const worker = diag.worker || {};
  const telegram = diag.telegram_bot || {};
  const browser = diag.browser_profile || {};
  const schedule = diag.worker_schedule || {};
  const appState = diag.state || {};
  const run = diag.run || {};
  const queue = diag.queue || {};

  renderHomeReadinessLabel();

  const summary = scheduleSummary(schedule);
  const waitingForSchedule = summary.kind === "ok";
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
  setPill("#schedule-pill", `Автозапуск · ${summary.short}`, summary.kind);
  setText("#schedule-clock", summary.clock || summary.short);
  setPlainText("#schedule-day", summary.day);
  $("#schedule-value").title = summary.title;
  setText("#schedule-card-meta", summary.meta);
  renderSchedule(schedule, summary);
  renderMode(diag);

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

  renderRunProgress(run);
  renderRunHistory(diag.recent_attempts || []);
  renderPerformanceSummary(diag.performance || {});
  renderWorkerLifecycle(diag.worker_lifecycle || {});
  renderOverviewSummary(diag, summary);
}

function findProfile(key) {
  return state.diagnostics?.profiles?.items?.find(item => item.key === key);
}

function indexBy(items, field) {
  const index = new Map();
  for (const item of items || []) {
    if (item && !index.has(item[field])) index.set(item[field], item);
  }
  return index;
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

// Если профиль исчез, нельзя незаметно переключать журнал или диагностику на первый в списке.
function selectProfile(select, profiles, key, placeholder = "Выберите профиль") {
  const missing = !profiles.some(p => p.key === key);
  const signature = profileOptionsSignature(profiles);
  if (select.dataset.options !== signature || Boolean(select.firstElementChild?.disabled) !== missing) {
    const options = profileOptions(profiles);
    if (missing) {
      const option = new Option(placeholder, "");
      option.disabled = true;
      options.unshift(option);
    }
    select.replaceChildren(...options);
    select.dataset.options = signature;
  }
  select.value = missing ? "" : key;
  return !missing;
}

const recoveryHint = "Проверьте профиль расписания и режим перед снятием паузы.";

function focusSetupForm(form) {
  form.scrollIntoView({block: "nearest"});
  form.querySelector("input").focus();
}

function profileActionPending(action, key) {
  return state.pendingProfileActions.has(action + ":" + key);
}

// Действие может отображаться одновременно в очереди и в карточке профиля.
function syncProfileActions() {
  for (const button of $$("[data-profile-action], [data-queue-cancel]")) {
    const pending = profileActionPending(button.dataset.profileAction || "cancel_queue", button.dataset.profileKey);
    if (pending && !button.disabled) {
      if (document.activeElement === button) {
        const owner = button.closest(".profile-item")?.querySelector(".profile-top")
          || button.closest(".worker-queue-row")?.querySelector(".queue-profile-link:enabled");
        (owner || $("#worker-queue-status")).focus();
      }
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
  renderModeChange();
}

const unconfirmedHint = "Запуск не подтверждён. Перед повтором проверьте журнал и очередь.";

function validQueuePosition(position) {
  return Number.isInteger(position) && position > 0;
}

async function readLaunchReceipt(token) {
  const receipt = await postJson("/api/launch-result", {}, {
    headers: {"X-Launch-Id": token}, timeoutMs: 12000,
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
    const data = await postJson(path, payload, {headers: {"X-Launch-Id": token}});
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
  if (!result) throw new Error(unconfirmedHint);
  return result;
}

async function verifyLaunches() {
  const button = $("#verify-launch");
  if (button.disabled) return;
  const next = $("#home-next-step");
  function setBusy(busy) {
    button.disabled = busy;
    if (next.dataset.destination === "verify-launch") next.disabled = busy;
  }
  setBusy(true);
  const messages = [];
  const unavailable = "Нет связи. Проверьте запуск позже.";
  try {
    for (const [key, request] of [...state.unconfirmedLaunches]) {
      if (!("result" in request)) request.result = await readLaunchReceipt(request.token);
      state.pendingProfileActions.set("start:" + key, "updating");
      messages.push(key + " · " + (request.result ? launchMessage(request.result, request.dryRun) : unconfirmedHint));
    }
  } catch {
    messages.push(unavailable);
  } finally {
    toast(await syncSetup() ? messages.join(" ") : unavailable);
    setBusy(false);
  }
}

function postProfileAction(payload) {
  return trackProfileAction(payload.action, payload.profile_key, () => payload.action === "start"
    ? sendLaunch("/api/profile-action", payload)
    : postJson("/api/profile-action", payload));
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

function renderProfileLoginShortcut(diag) {
  const button = $("#profile-import-shortcut");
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
    const profile = profiles.get(key);
    const ids = new Set((profile?.targets || []).map(target => recipientId(key, target)));
    const retained = rows.filter(row => ids.has(row.dataset.recipient));
    if (retained.length) streakEditors.set(key, retained);
    else streakEditors.delete(key);
  }
}

function showTargetDraft(key, profiles) {
  const form = $("#add-target-form");
  const previous = form.dataset.profile;
  const leaving = previous !== key && previous;
  const name = $("#new-target-name");
  const url = $("#new-target-url");
  keepStreakEditors(leaving, profiles);
  if (leaving && (name.value || url.value)) {
    targetDrafts.set(leaving, {name: name.value, url: url.value});
  }
  for (const id of targetDrafts.keys()) {
    if (!profiles.has(id)) targetDrafts.delete(id);
  }
  if (previous === key) return;
  form.dataset.profile = key;
  form.querySelector("button").disabled = pendingTargetAdds.has(key);
  const draft = targetDrafts.get(key);
  targetDrafts.delete(key);
  name.value = draft?.name || "";
  url.value = draft?.url || "";
  const notice = $("#target-create-status");
  notice.textContent = "";
  delete notice.dataset.loginHint;
  delete notice.dataset.needsRefresh;
}

function markListMatches(kind, query) {
  // Подсветка поверх текста оставляет строки и поля ввода на месте при обновлении.
  if (!CSS.highlights) return;
  if (!query) return CSS.highlights.delete(kind);
  const hits = new Highlight();
  const pattern = searchPattern(query);
  const selector = kind === "profile" ? ".profile-name" : ".target-name, .target-top span[title]";
  for (const label of $(`#${kind}s-list`).querySelectorAll(selector)) {
    const node = label.firstChild;
    if (node?.nodeType !== Node.TEXT_NODE || label.closest("[hidden]")) continue;
    for (const match of node.data.matchAll(pattern)) {
      hits.add(new StaticRange({startContainer: node, endContainer: node,
        startOffset: match.index, endOffset: match.index + match[0].length}));
    }
  }
  CSS.highlights.set(kind, hits);
}

// Фильтр только скрывает строки, сохраняя номера адресатов и черновики.
function filterList(kind, rows, fields, emptyMessage) {
  const input = $(`#${kind}-search`);
  if (rows.length < 2) input.value = "";
  input.closest(".list-search").hidden = rows.length < 2;
  const query = input.value.trim().toLowerCase();
  let visible = 0;
  for (const row of rows) {
    row.hidden = !!query && !fields(row).some(text => text.toLowerCase().includes(query));
    if (!row.hidden) visible++;
  }
  markListMatches(kind, visible && query);
  $(`#${kind}-search-clear`).hidden = !input.value;
  const count = $(`#${kind}s-count`);
  count.hidden = !rows.length;
  const value = query ? `${visible} / ${rows.length}` : String(rows.length);
  if (count.textContent !== value) count.textContent = value;
  const summary = `#${kind}-search-summary`;
  const text = visible ? `Найдено: ${visible} из ${rows.length}` : emptyMessage;
  $(summary).classList.toggle("visually-hidden", !!visible);
  setPlainText(summary, query ? text : "");
  return !!query && !visible;
}

function filterProfileList() {
  const search = $("#profile-search");
  const items = $$("#profiles-list .profile-item");
  const selected = items.find(item => item.classList.contains("selected"));
  const fields = row => [row.dataset.profileKey, row.querySelector(".profile-name").textContent];
  const key = selected?.dataset.profileKey || "";
  // После перехода из другого раздела или создания профиля оставляем его видимым.
  if (selected && key !== search.dataset.selected &&
      !fields(selected).some(value => value.toLowerCase().includes(search.value.trim().toLowerCase()))) {
    search.value = "";
  }
  search.dataset.selected = key;
  $("#profile-search-help").hidden = !filterList("profile", items, fields, "Профили не найдены");
}

function filterTargetList() {
  const rows = $("#targets-list").hidden ? [] : $$("#targets-list .target-item");
  filterList("target", rows, row => [row.querySelector(".target-name").textContent, row.dataset.profileUrl],
    "Адресаты не найдены. Проверьте имя или @username.");
}

// Переход из диагностики или с главной не должен вести к скрытой карточке.
function openProfileLists(key, destination = "profiles") {
  $("#profile-search").value = "";
  $("#target-search").value = "";
  state.selectedProfileKey = key;
  activateView("profiles");
  if (state.fullDiagnosticsLoaded) renderProfiles(state.diagnostics);
  $("#targets-list").scrollTop = 0;
  revealProfileInList();
  // Tab продолжает работу в открытом блоке, даже если колонки стоят друг под другом.
  const control = destination === "targets" ? $("#profile-targets")
    : destination === "queue" ? $("#worker-queue-status") : $("#profiles-list .selected .profile-top");
  control?.focus({preventScroll: true});
  control?.scrollIntoView({block: "nearest"});
}

function revealProfileInList() {
  const list = $("#profiles-list");
  const item = list.querySelector(".selected:not([hidden])");
  if (!item || list.scrollHeight <= list.clientHeight) return;
  const offset = item.getBoundingClientRect().top - list.getBoundingClientRect().top;
  if (offset < 0 || offset + item.offsetHeight > list.clientHeight) {
    list.scrollTop += offset - Math.max(0, (list.clientHeight - item.offsetHeight) / 2);
  }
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

// Не храним вторую копию разметки в HTML-атрибуте и сохраняем фокус при обновлении.
function updateMarkup(node, html) {
  if (node._markup === html) return;
  node.innerHTML = html;
  node._markup = html;
}

function renderProfiles(diag) {
  profileEditor.render(diag.profiles?.archived || []);
  const profiles = (diag.profiles?.items || []).filter(Boolean);
  const byKey = indexBy(profiles, "key");
  const profilesBox = $("#profiles-list");
  const targetsBox = $("#targets-list");
  const caption = $("#target-profile-caption");
  const selectedProfile = byKey.get(state.selectedProfileKey)
    || profiles.find(p => p.active) || profiles[0];
  const key = selectedProfile?.key ?? null;
  state.selectedProfileKey = key;
  profilesBox.closest(".profile-layout").classList.toggle("has-target-search",
    profiles.some(profile => profile.targets?.length > 1));
  const previous = $("#add-target-form").dataset.profile;
  if (previous !== key) {
    $("#target-search").value = "";
    $("#targets-list").scrollTop = 0;
  }
  $("#back-to-profiles").hidden = !selectedProfile;
  showTargetDraft(key ?? "", byKey);
  $("#add-target-details").hidden = !selectedProfile;
  $(".profile-guide").hidden = Boolean(selectedProfile);
  setPlainText("#profiles-heading", selectedProfile ? "Профили" : "Первый профиль");
  setPlainText("#profiles-help", selectedProfile ? "" : "До 48 знаков. Имя в приложении можно изменить позже.");
  setPlainText("#targets-heading", selectedProfile ? "Адресаты" : "После создания профиля");
  if (!selectedProfile) {
    caption.textContent = "";
    $("#profile-import-shortcut").hidden = true;
    profilesBox.replaceChildren();
    filterProfileList();
    targetsBox.hidden = true;
    targetsBox.replaceChildren();
    filterTargetList();
    return;
  }

  renderProfileLoginShortcut(diag);
  const names = distinctProfileNames(profiles);
  setPlainText("#target-profile-caption", names.get(key));

  // Изменение одного профиля не должно пересоздавать чужие кнопки и сбрасывать фокус.
  const cards = new Map(Array.from(profilesBox.children, card => [card.dataset.profileKey, card]));
  for (const [id, card] of cards) if (!byKey.has(id)) card.remove();
  for (const [index, profile] of profiles.entries()) {
    const profileKey = escapeHtml(profile.key);
    const card = cards.get(profile.key) || document.createElement("div");
    if (!card.isConnected) {
      card.className = "profile-item";
      card.dataset.profileKey = profile.key;
    }
    const control = (action, label) =>
      `<button class="btn ghost" data-profile-action="${action}" data-profile-key="${profileKey}">${label}</button>`;
    const activateControl = profile.active || !profile.enabled ? "" : control("set_active", "Выбрать для расписания");
    const toggleControl = (!profile.active || !profile.enabled) && profile.supports_enabled
      ? (profile.enabled ? control("disable", "Выключить") : control("enable", "Включить"))
      : "";
    const focused = card.contains(document.activeElement);
    updateMarkup(card, `
        <button class="profile-top" data-profile-select="${profileKey}" aria-pressed="false" aria-controls="profile-targets" aria-describedby="profile-schedule-${profileKey}">
          <span class="profile-initial" aria-hidden="true">${escapeHtml(Array.from((profile.label || profile.key).replace(/^@(?=.)/, ""))[0])}</span>
          <span class="profile-id">
            <span class="profile-title">
              <span class="profile-name" dir="auto">${escapeHtml(names.get(profile.key))}</span>
              <span class="badge profile-run-status"></span>
            </span>
            <span class="profile-details">
              <span class="profile-meta"></span>
              <span class="profile-login"></span>
            </span>
          </span>
        </button>
        ${profile.edit_revision ? `
          <button type="button" class="btn ghost" data-edit-profile="${profileKey}" title="Изменить или удалить профиль"
            aria-label="Изменить профиль ${escapeHtml(names.get(profile.key))}">
            <svg viewBox="0 0 24 24" aria-hidden="true"><use href="#pencil-icon"/></svg>
          </button>` : ""}
        <div class="profile-actions">
          <div class="profile-run-actions"></div>
          <div class="profile-tools"><span class="profile-schedule" id="profile-schedule-${profileKey}"></span>${activateControl}${toggleControl}</div>
        </div>
    `);
    const selected = profile.key === key;
    card.classList.toggle("selected", selected);
    const top = card.querySelector(".profile-top");
    if (top.ariaPressed !== String(selected)) top.ariaPressed = String(selected);
    const anchor = profilesBox.children[index] || null;
    if (anchor !== card) {
      if (profilesBox.moveBefore && card.isConnected) profilesBox.moveBefore(card, anchor);
      else profilesBox.insertBefore(card, anchor);
    }
    if (focused && document.activeElement === document.body) top.focus({preventScroll: true});
  }
  filterProfileList();
  renderProfileRunControls(diag, byKey);
  if (previous !== key && state.activeView === "profiles") revealProfileInList();

  const targets = Array.isArray(selectedProfile.targets) ? selectedProfile.targets : [];
  const restored = streakEditors.get(key) || [];
  streakEditors.delete(key);
  targetsBox.hidden = state.staleRecipients.has(key);
  if (!targets.length) {
    if (!targetsBox.querySelector(".list-item")) targetsBox.innerHTML = `<div class="list-item">
      <svg class="section-icon" viewBox="0 0 24 24" aria-hidden="true"><use href="#profile-icon"/></svg>
      <strong>Здесь появятся адресаты</strong><span>У каждого своя серия и пауза между отправками.</span>
    </div>`;
    filterTargetList();
    return;
  }

  const profileAttr = `data-profile-key="${escapeHtml(key)}"`;
  const template = document.createElement("template");
  template.innerHTML = targets.map((target, index) => {
    const url = escapeHtml(target.url || "");
    const name = target.name ? escapeHtml(target.name) : url;
    const handle = url.replace(/^https:\/\/(?:www\.)?tiktok\.com\/(?=@)/i, "");
    const targetAttrs = `${profileAttr} data-target-name="${name}"`;
    const info = target.state || {};
    const {ready, delivery_unconfirmed: unconfirmed, guard_revision: revision} = info;
    const cooldownLeft = info.cooldown_left_text || `${Number(info.cooldown_left_h || 0).toFixed(1)} ч`;
    const nextSend = info.next_send_at ? formatShortTime(info.next_send_at) : info.next_send_at_text;
    const canReview = unconfirmed && info.can_review_delivery && revision;
    const paused = !ready && !unconfirmed;
    const reviewAttrs = `data-unconfirmed="true" data-guard-revision="${escapeHtml(revision || "")}" ${targetAttrs}`;
    const streak = info.streak_count === null ? "" : Number(info.streak_count || 0);
    const cooldownProgress = Math.max(0, Math.min(100, Number(info.cooldown_progress_percent || 0)));
    return `
      <div class="target-item" ${profileAttr} data-profile-url="${url}" role="group" aria-label="${name || "Адресат"}">
        <div class="target-top">
          <div>
            <div class="target-name">${name || "Адресат"}</div>
            <div class="target-meta">${handle && handle !== name ? `<span title="${url}">${handle}</span>` : ""}
              ${ready && !unconfirmed ? '<span class="badge ok">без паузы</span>' : ""}
            </div>
          </div>
          <div class="target-links">
            <button class="btn ghost" data-copy-text="${url || name}" data-copy-label="Ссылка на адресата" title="Скопировать ссылку" aria-label="Скопировать ссылку"><svg class="section-icon" viewBox="0 0 24 24" aria-hidden="true"><use href="#copy-icon"/></svg></button>
            <button class="btn ghost" data-remove-target="${index}" ${profileAttr} title="Удалить адресата" aria-label="Удалить адресата"><svg class="section-icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M3 6h18M9 6V3h6v3m-9 0 1 14h10l1-14M10 10v6m4-6v6"/></svg></button>
          </div>
        </div>
        ${paused ? `<div class="target-meta">
          ${info.reviewed_pause ? "<span>Сообщение найдено в чате.</span>" : ""}
          <strong>Пауза ещё ${escapeHtml(cooldownLeft)}</strong>
          ${nextSend ? `<span title="${escapeHtml(info.next_send_at_text || nextSend)}">${escapeHtml(nextSend)}</span>` : ""}
        </div><progress class="target-cooldown" value="${cooldownProgress}" max="100" aria-label="Прошедшая часть паузы"></progress>` : ""}
        ${unconfirmed ? `<div class="target-review" role="group" aria-label="Проверка отправки">
          <strong>${canReview ? "Сообщение видно в чате TikTok?" : "Перед новой попыткой проверьте чат TikTok."}</strong>
          ${canReview ? `<button class="btn secondary" data-target-action="confirm_visible" ${reviewAttrs}>Да, есть в чате</button>` : ""}
          <button class="btn secondary" data-target-action="reset_cooldown" ${reviewAttrs} ${revision ? "" : "disabled"}>${canReview ? "Нет, разрешить повтор" : "Разрешить новую попытку"}</button>
        </div>` : ""}
        ${streak === "" ? '<div class="target-meta">Не удалось прочитать серию. Проверьте доступ к файлу или укажите число дней вручную.</div>' : ""}
        <div class="target-actions">
          <label class="streak-editor">
            <svg viewBox="0 0 24 24" aria-hidden="true"><use href="#streak-fire"/></svg>
            <input class="mini-input" aria-label="Серия в днях" type="number" min="0" max="1000000" step="1" value="${streak}" data-streak-input required />
            <span aria-hidden="true">дн.</span>
          </label>
          <small class="streak-draft" role="status" hidden>Не сохранено</small>
          <button class="btn secondary" data-target-action="set_streak" ${targetAttrs} aria-label="Сохранить серию">Сохранить<span> серию</span></button>
          <button class="btn ghost" data-target-action="reset_cooldown" ${targetAttrs} ${!paused || info.reviewed_pause ? 'hidden' : ''}>Сбросить паузу</button>
        </div>
      </div>
    `;
  }).join("");
  // The countdown may change while a streak is being typed. Update the status
  // and reset action in place, keeping the editor only for the same recipient.
  const editor = document.activeElement.closest("#targets-list [data-streak-input]");
  const bounds = editor?.getBoundingClientRect();
  const viewport = editor && targetsBox.getBoundingClientRect();
  const wasVisible = bounds && bounds.top >= Math.max(0, viewport.top) &&
    bounds.bottom <= Math.min(innerHeight, viewport.bottom);
  const existing = new Map();
  for (const row of [...targetsBox.children, ...restored]) {
    const id = row.dataset.recipient;
    if (!id) continue;
    if (!existing.has(id)) existing.set(id, []);
    existing.get(id).push(row);
  }
  // Snapshot the live collection before moving rows out of the template.
  Array.from(template.content.children).forEach((item, index) => {
    const target = targets[index];
    item.dataset.recipient = recipientId(key, target);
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
      const nextActions = item.querySelector(".target-actions");
      // Обновление остатка паузы не должно сбрасывать индикатор и соседние кнопки.
      let slot = 0;
      while (item.firstElementChild !== nextActions) {
        const next = item.firstElementChild;
        const current = old.children[slot++];
        if (current === actions) actions.before(next);
        else {
          if (current.matches("progress") && next.matches("progress")) current.value = next.value;
          if (current.isEqualNode(next)) next.remove();
          else if (current.matches(".target-top")) {
            // У того же адресата меняется отметка о паузе, кнопки остаются на месте.
            current.querySelector(".target-meta").replaceWith(next.querySelector(".target-meta"));
            next.remove();
          } else current.replaceWith(next);
        }
      }
      while (old.children[slot] !== actions) old.children[slot].remove();
      const reset = actions.querySelector('[data-target-action="reset_cooldown"]');
      const nextReset = nextActions.querySelector('[data-target-action="reset_cooldown"]');
      if (!reset.isEqualNode(nextReset)) reset.replaceWith(nextReset);
    }
  });
  while (targetsBox.children.length > targets.length) targetsBox.lastElementChild.remove();
  filterTargetList();
  if (wasVisible && editor.isConnected) editor.scrollIntoView({block: "nearest"});
}

function renderProfileRunControls(diag, profiles = indexBy(diag.profiles?.items, "key")) {
  const queue = diag.worker_queue || {};
  const stopping = Boolean(diag.state?.stop_requested);
  const paused = Boolean(diag.state?.paused || queue.paused);
  const dryRun = Boolean(diag.state?.dry_run);
  const waitingByProfile = indexBy(queue.waiting, "profile");
  const heldByProfile = indexBy(queue.awaiting_login, "profile");
  const scheduled = scheduleState(diag.worker_schedule) === "enabled";
  for (const item of $$("#profiles-list .profile-item")) {
    const key = item.dataset.profileKey;
    const profile = profiles.get(key);
    if (!profile) continue;
    const waiting = waitingByProfile.get(key);
    const held = heldByProfile.get(key);
    const job = waiting || held;
    const blocked = held && !canResumeAfterLogin(held);
    const login = item.querySelector(".profile-login");
    const confirmed = diag.profile_login_confirmed?.[key];
    login.textContent = confirmed === true ? "Вход подтверждён"
      : confirmed === false ? "Вход не подтверждён" : "Нет данных о входе";
    login.classList.toggle("confirmed", confirmed === true);
    login.title = "По последней локальной проверке. Текущее состояние входа можно проверить в разделе «Браузер».";
    const running = queue.current?.profile === key;
    const count = Number(profile.target_count || profile.targets?.length || 0);
    item.querySelector(".profile-schedule").textContent = !profile.active ? "" : scheduled ? "По расписанию" : "Основной";
    const stale = state.staleRecipients.has(key);
    const meta = item.querySelector(".profile-meta");
    meta.textContent = stale ? "Список изменился" : "Адресатов: " + count;
    let label = "Не запущен";
    if (queue.error) label = "Нет данных";
    else if (running) label = stopping ? "Остановка…" : dryRun ? "Проверка" : "Выполняется";
    else if (job?.access_changed) label = changedAccessLabel;
    else if (waiting) label = `В очереди · №${waiting.position}`;
    else if (stale) label = "Обновите данные";
    else if (!profile.enabled) label = "Отключён";
    else if (profile.duplicate_targets) label = "Адресаты повторяются";
    else if (!count) label = "Нет адресата";
    else if (stopping) label = "Остановка…";
    else if ((held && !held.can_resume) || confirmed === false) label = "Нужен вход";
    else if (paused) label = "На паузе";
    else if (held) label = "Можно продолжить";
    meta.hidden = label === "Нет адресата";
    login.hidden = label === "Нужен вход";
    const badge = item.querySelector(".profile-run-status");
    badge.textContent = label;
    const tone = queue.error ? "bad" : stopping ? "warn" : running ? "ok" : waiting?.access_changed ? "warn" : waiting ? "info"
      : profile.duplicate_targets || blocked || stale || paused || confirmed === false ? "warn" : held ? "ok" : "";
    badge.className = `badge profile-run-status ${label === "Не запущен" ? "visually-hidden" : tone}`;
    const action = running ? "stop" : waiting || blocked ? "cancel_queue" : "start";
    const starting = action === "start";
    const buttonText = starting && state.modeChange ? "Запуск недоступен" : running ? "Остановить"
      : job?.access_changed ? "Отменить заявку" : action === "cancel_queue" ? "Отменить ожидание" : held ? "Продолжить"
      : queue.current || queue.waiting?.length ? "В очередь" : dryRun ? "Запустить проверку" : "Запустить";
    const reason = queue.error || (stopping ? "Дождитесь окончания остановки"
      : state.modeChange ? "Обновите режим запуска"
      : stale ? "Обновите список адресатов"
      : profile.duplicate_targets ? "Уберите повтор адресата" : !count ? "Добавьте адресата"
      : paused ? "Снимите общую паузу" : !profile.enabled ? "Включите профиль в его настройках" : "");
    const disabled = starting && Boolean(reason);
    const process = running ? `data-pid="${escapeHtml(queue.current.pid)}" data-started-at="${escapeHtml(queue.current.started_at ?? "")}"` : "";
    const html = `<button class="btn ${starting ? "primary" : "secondary"}" data-profile-action="${action}" data-profile-key="${escapeHtml(key)}" ${process} data-launch-revision="${escapeHtml(profile.launch_revision || "")}" data-cancel-token="${escapeHtml(job?.cancel_token || "")}" title="${escapeHtml(disabled ? reason : buttonText)}" ${disabled ? "disabled" : ""}>${buttonText}</button>`;
    const actions = item.querySelector(".profile-run-actions");
    // The selected profile already has a login button next to its target form.
    const needsLogin = starting && confirmed === false && !disabled && !held;
    const controls = needsLogin
      ? (state.selectedProfileKey === key ? "" :
        '<button type="button" class="btn secondary" data-login-profile="' + escapeHtml(key) + '">Войти в TikTok</button>')
      : html;
    const focused = actions.contains(document.activeElement);
    updateMarkup(actions, controls);
    if (focused && document.activeElement === document.body) {
      // После замены «Запустить» на «Остановить» повторный Enter не должен отменять запуск.
      item.querySelector(".profile-top").focus({preventScroll: true});
    }
  }
  syncProfileActions();
}

function renderSchedule(schedule, summary = scheduleSummary(schedule)) {
  const focused = document.activeElement?.closest(".schedule-panel :is(input, button)");
  const unknown = summary.status === "unknown";
  const enabled = $("#schedule-enabled");
  const repeat = $("#schedule-12h");
  if (!state.scheduleDirty && !unknown) {
    enabled.checked = summary.status === "enabled";
    repeat.checked = enabled.checked && Boolean(schedule.every_12_hours);
  }
  const locked = unknown || schedule.other_installation || state.scheduleSaveInFlight;
  enabled.disabled = locked;
  repeat.disabled = locked || !enabled.checked;
  const draft = state.scheduleDirty && !unknown && !schedule.other_installation;
  const save = $("#schedule-save");
  save.disabled = locked;
  save.className = draft ? "btn primary" : "btn secondary";
  const mode = $("#schedule-mode");
  mode.textContent = draft ? (enabled.checked ? "Есть несохранённые изменения" : "После сохранения автозапуск отключится")
    : summary.kind === "ok" && schedule.at_logon && !schedule.other_installation ? summary.label : summary.meta;
  mode.className = `badge ${draft || schedule.other_installation ? "warn" : summary.kind}`;
  if (!state.scheduleSaveInFlight && focused?.disabled) {
    (enabled.disabled ? mode : enabled).focus();
  }
  const next = $("#schedule-next");
  next.hidden = draft || !!schedule.other_installation || summary.stale || !summary.title;
  setPlainText("#schedule-next strong", next.hidden ? "" : summary.clock || summary.title);
  setPlainText("#schedule-next span", next.hidden ? "" : summary.day);
  next.title = next.hidden ? "" : summary.title;
  if (draft) {
    $("#schedule-meta").textContent = enabled.checked
      ? "После сохранения запуск при входе в Windows" + (repeat.checked ? " и каждые 12 часов." : " без повтора.")
      : "Оба запуска будут отключены. Разовая отправка останется доступна.";
    return;
  }
  $("#schedule-meta").textContent = [
    schedule.other_installation && "Для переноса отключите автозапуск в прежней папке, затем обновите этот экран.",
    schedule.last_task_result != null && schedule.last_task_result !== "" && `Результат: ${schedule.last_task_result}`,
  ].filter(Boolean).join(" · ");
}

function shortDay(date) {
  const year = date.getFullYear() === new Date().getFullYear() ? undefined : "numeric";
  return date.toLocaleDateString("ru-RU", {day: "numeric", month: "short", year});
}

function formatShortTime(at, seconds = false) {
  if (!at) return "Время неизвестно";
  const date = new Date(at * 1000);
  const time = date.toLocaleTimeString("ru-RU", {hour: "2-digit", minute: "2-digit", second: seconds ? "2-digit" : undefined});
  return shortDay(date) + " · " + time;
}

function formatDate(timestamp) {
  return timestamp ? new Date(Number(timestamp) * 1000).toLocaleString() : "--";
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
          await postJson(copy ? "/api/recover-profiles" : "/api/recover-controls", {revision, copy});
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

function showRefreshProblem(message) {
  const status = $("#refresh-state");
  status.textContent = message;
  $("#refresh-button").title = "Обновить данные (F5 или Ctrl+R)";
  status.classList.remove("active");
  status.classList.add("error");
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
      $("#home-current-state").removeAttribute("title");
      setPlainText("#home-current-state", hint);
    }
  }
  if (!state.diagnostics) {
    $(".home-picker").hidden = true;
    $("#view-overview").classList.add("startup-error");
    clearHomeProfile("Список профилей недоступен");
  }
  const ageSeconds = state.lastRefreshAt ? Math.max(0, Math.round((Date.now() - state.lastRefreshAt) / 1000)) : 0;
  showRefreshProblem(ageSeconds ? `нет связи · данные ${formatDuration(ageSeconds)} назад` : "нет связи с приложением");
}

function clearConnectionNotice() {
  const notice = state.connectionNotice;
  if (!notice) return;
  state.connectionNotice = "";
  const node = $("#toast");
  if (node._pendingMessage?.message === notice) delete node._pendingMessage;
  if (node.textContent === notice) {
    clearTimeout(node._timer);
    node.classList.remove("show");
    node.textContent = "";
  }
}

async function refresh(options = {}) {
  // Пока идёт запрос, пропускаем фоновые обновления. Запрос пользователя выполним следом.
  if (state.refreshInFlight) {
    if (options.silent && !options.full && !options.fresh) return;
    state.refreshQueued = true;
    state.refreshQueuedFull ||= Boolean(options.full);
    state.refreshQueuedFresh ||= Boolean(options.fresh);
    if (options.waitForResult) return new Promise(resolve => state.refreshWaiters.push(resolve));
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
  if (!options.silent) {
    status.textContent = "обновление данных";
    $("#refresh-button").title = "Обновляем данные приложения";
    status.classList.remove("error");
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
      const previous = state.diagnostics;
      const oldBrowser = previous?.browser_profile || {};
      const newBrowser = diag.browser_profile || {};
      const merged = {
        ...previous,
        ...diag,
        profiles: {...previous?.profiles, ...diag.profiles},
        browser_profile: {...oldBrowser, ...newBrowser},
      };
      if (!state.fullDiagnosticsLoaded) {
        // The home login shortcut can be used before the full diagnostics arrive.
        renderSelectors(merged);
        merged.health = {status: "info", summary: "Ожидание результата локальной диагностики."};
      }
      const authKeys = ["profile_key", "exists", "local_state_exists", "preferences_exists", "cookies_exists",
        "needs_recovery", "session_import_required", "session_validation", "manual_login_pending", "manual_login_revision"];
      if (!state.fullDiagnosticsLoaded || authKeys.some(key => JSON.stringify(oldBrowser[key]) !== JSON.stringify(newBrowser[key]))) {
        state.refreshQueued = state.refreshQueuedFull = true;
      }
      state.diagnostics = merged;
      renderLiveStatus(merged);
    } else {
      renderDiagnostics(diag);
    }
    renderProfileSelectors(state.diagnostics);
    watching = state.workerWatch?.exited ? null : state.workerWatch;
    if (state.activeView === "overview" && await loadHomeProfile() === false) return false;
    if (state.activeView === "logs" && (!options.silent || !readingEventHistory())) await loadLogs();
    if (watching?.exited) return afterExit();
    state.lastRefreshAt = Date.now();
    document.documentElement.dataset.connection = "online";
    clearConnectionNotice();
    status.textContent = `${useLive ? "актуально" : "обновлено"} ${new Date().toLocaleTimeString()}`;
    status.classList.remove("active", "error");
    $("#refresh-button").title = status.textContent + " · Обновить данные (F5 или Ctrl+R)";
    if (!options.silent && !options.startup) flashChange(status);
    return true;
  } catch (error) {
    if (watching?.exited) return afterExit();
    if (state.diagnostics?.worker_schedule?.state === "pending") {
      state.diagnostics.worker_schedule = { state: "unknown" };
      renderLiveStatus(state.diagnostics);
    }
    if (error.settingsFile) {
      showSettingsRecovery(error);
      showRefreshProblem("Проверьте настройки");
      if (!options.waitForResult) return;
      throw error;
    }
    showConnectionFailure(error);
    if (!options.silent) showError(error);
    throw error;
  } finally {
    state.refreshInFlight = false;
    if (state.refreshQueued) {
      const {refreshQueuedFull: full, refreshQueuedFresh: fresh} = state;
      state.refreshQueued = state.refreshQueuedFull = state.refreshQueuedFresh = false;
      const waiters = state.refreshWaiters.splice(0);
      const next = refresh({full, fresh, silent: !full || waiters.length > 0});
      if (waiters.length) waiters.forEach(resolve => resolve(next));
      else next.catch(showError);
    }
  }
}

// A lost reply is not a rejected command. Read fresh state without replaying the POST.
async function postSetup(path, fields) {
  try {
    return {confirmed: true, data: await postJson(path, fields)};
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
  retry.onclick = () => runButtonTask(retry, async () => {
    if (!await syncSetup()) toast("Пока не удалось обновить данные. Попробуйте ещё раз.");
  });
  element.replaceChildren(result + " ", retry);
}

function loadFullDiagnostics() {
  if (!state.fullDiagnosticsLoaded) refresh({full: true}).catch(showError);
}

// Учитываем физическую клавишу и введённый символ при смене раскладки.
function controlKey({ctrlKey, code, key}) {
  if (!ctrlKey) return "";
  if (code === "Period") return ".";
  return /^Key[CLRS]$/.test(code) ? code.slice(-1) : key.toUpperCase();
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
      const key = controlKey(event);
      if (event.key === "F5" || /^[1-46-8LRS]$/.test(key) || key === (event.shiftKey ? "C" : ".")) {
        event.preventDefault();
      }
    };
    dialog.addEventListener("close", () => {
      delete dialog.dataset.confirming;
      dialog.onkeydown = null;
      const pending = $("#toast")._pendingMessage;
      if (pending) toast(pending.message, pending.kind);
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
  if (action === "stop_worker") return worker ? performAction({action, worker}) : false;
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
  if (state.unconfirmedLaunches.size || state.modeChange) {
    toast(state.unconfirmedLaunches.size ? "Сначала проверьте предыдущий запуск." : "Перед запуском обновите режим.");
    return false;
  }
  if (action === "reset_runtime_flags") return performAction({action, resume_token: queue.resume_token || ""});
  const profile = findProfile(diag?.state?.active_profile);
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
  const updateRestart = restarting => {
    state.restarting = restarting;
    renderMode(state.diagnostics || {});
  };
  updateRestart(true);
  try {
    return await performAction(payload);
  } finally {
    updateRestart(false);
  }
}

function pauseNotice(paused) {
  return paused ? "Общая пауза включена." : "Общая пауза снята.";
}

function controlAfterReconnect(payload, diag) {
  const queue = diag?.worker_queue;
  if (!queue || queue.error) return "";
  if (payload.action === "set_pause") {
    if (diag.state?.stop_requested) return "Остановка ещё не завершена.";
    if (queue.paused === payload.paused) return pauseNotice(queue.paused);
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
  const restarting = action === "restart_worker" || action === "restart_all";
  const stopping = restarting || action === "stop_all";
  const warning = $("#home-stop-error");
  if (stopping) warning.hidden = true;
  let result;
  try {
    result = await (restarting ? sendLaunch : postJson)("/api/action", payload);
  } catch (error) {
    if (error instanceof UnconfirmedLaunch) return false;
    if (stopping) {
      warning.textContent = action === "stop_all" && error instanceof ConnectionError
        ? "Остановка не подтверждена. После восстановления связи проверьте очередь и бота."
        : error.message;
      warning.hidden = false;
    }
    const verify = stopping || ["stop_worker", "set_pause", "reset_runtime_flags"].includes(action);
    if (verify && await syncSetup() && error instanceof ConnectionError) {
      const observed = controlAfterReconnect(payload, state.diagnostics);
      if (observed) {
        toast(observed);
        return false;
      }
    }
    throw error;
  }
  const worker = result?.worker || result;
  if (action === "stop_all") toast("Работа остановлена. Расписание сохранено.", "ok");
  else if (action === "stop_worker") toast("Задание остановлено.", "ok");
  else if (action === "set_pause") toast(pauseNotice(result.paused), "ok");
  else toast(worker?.queued ? `Добавлено в очередь. Место: ${worker.queue_position}. Запуск начнётся автоматически.` : "Действие выполнено");
  await refresh();
  return true;
}

function renderMaintenanceResult(title, result = {}) {
  const box = $("#maintenance-result");
  const actions = Array.isArray(result.actions) ? result.actions : [];
  const lines = [
    title,
    `Статус: ${result.ok === false ? "требует внимания" : "готово"}`,
    `Профиль: ${result.profile_key || "--"}`,
    `Освобождено: ${formatBytes(result.freed_bytes)}`,
    "",
    ...actions.map((item) => {
      const suffix = item.ok === false ? `ошибка: ${item.error || "неизвестно"}` : `освобождено: ${formatBytes(item.freed_bytes || 0)}`;
      return `${item.name || "действие"}: ${item.ok === false ? "пропущено" : "готово"} · ${suffix}`;
    }),
  ];
  if (!actions.length && result.validation) {
    lines.push(`Главный скрипт: ${result.main_script_exists ? "найден" : "не найден"}`);
    lines.push(`Предварительная проверка: ${result.preflight?.ok ? "пройдена" : "нужна проверка"}`);
    lines.push(`Worker: ${result.worker_running ? `запущен, PID ${result.worker_pid}` : "остановлен"}`);
  }
  if (result.name) lines.push(`Файл: ${result.name}`);
  if (result.size_bytes !== undefined) lines.push(`Размер: ${formatBytes(result.size_bytes)}`);
  if (result.included_count !== undefined) lines.push(`Файлов: ${result.included_count}`);
  if (result.error_count) lines.push(`Предупреждений: ${result.error_count}`);
  if (result.path) lines.push(`Путь: ${result.path}`);
  if (result.error) lines.push(`Ошибка: ${result.error}`);
  if (result.exit_code !== undefined) lines.push(`Код завершения: ${result.exit_code ?? "--"}`);
  if (result.browser_probe) lines.push(`Проверка браузера: ${result.browser_probe.enabled ? "включена" : "выключена"}`);
  box.textContent = lines.join("\n").trim();
  flashChange(box.closest(".panel") || box);
}

function openAppPath(payload) {
  return postJson("/api/open-path", payload);
}

function parentPath(path) {
  const normalized = String(path || "").replaceAll("\\", "/");
  const index = normalized.lastIndexOf("/");
  return index > 0 ? normalized.slice(0, index) : normalized;
}

async function runButtonTask(button, task) {
  button.disabled = true;
  button.setAttribute("aria-busy", "true");
  try {
    await task();
  } catch (error) {
    showError(error);
  } finally {
    button.removeAttribute("aria-busy");
    button.disabled = false;
  }
}

function restoreServiceFocus(control, status) {
  // Пока шёл запрос, пользователь мог перейти к другим настройкам.
  if (!control || document.activeElement !== document.body || !control.getClientRects().length) return;
  control.focus({preventScroll: true});
  if (status.textContent) status.scrollIntoView({block: "nearest"});
}

function selectSection(target) {
  const marker = $(".nav-highlight");
  const current = marker.parentElement;
  if (!target || current === target) return;

  // Read the in-flight position before moving the same highlight to its new button.
  const motion = motionAllowed();
  const from = motion ? marker.getBoundingClientRect() : null;
  const quick = motion && $(".view.active").getAnimations().some(a => a.animationName === "view-in");
  const forward = current.compareDocumentPosition(target) & Node.DOCUMENT_POSITION_FOLLOWING;
  const workspace = $(".workspace");
  if (motion) workspace.dataset.travel = quick ? "quick" : forward ? "forward" : "back";
  else delete workspace.dataset.travel;

  current.classList.remove("active");
  current.removeAttribute("aria-current");
  target.classList.add("active");
  target.setAttribute("aria-current", "page");
  marker.getAnimations().forEach(animation => animation.cancel());
  target.prepend(marker);
  const title = document.createElement("span");
  title.textContent = target.textContent.trim();
  $("#page-title").replaceChildren(title);

  if (target.parentElement.scrollHeight > target.parentElement.clientHeight) {
    target.scrollIntoView({block: "nearest", inline: "nearest"});
  }
  if (!from?.width) return;
  const to = marker.getBoundingClientRect();
  if (!to.width) return;
  const dx = from.left - to.left;
  const dy = from.top - to.top;
  // Only slide along a row or column. A long jump should not light up unrelated items.
  const acrossRows = Math.abs(dx) > 1 && Math.abs(dy) > 1;
  const jump = acrossRows || Math.abs(dy) > 3 * to.height || Math.abs(dx) > 2.5 * Math.max(from.width, to.width);
  const start = jump
    ? {opacity: .18, transform: "scale(.96)"}
    : {transform: `translate(${dx}px, ${dy}px) scaleX(${from.width / to.width})`};
  marker.animate([start, {opacity: 1, transform: "none"}], {
    duration: quick ? 110 : jump ? 140 : 200,
    easing: "cubic-bezier(.2,.75,.25,1)",
  });
}

function activateView(view, logSource = null, shortcut = false) {
  $("#source-updates").open = false;
  const previous = state.activeView;
  const fromContent = document.activeElement?.closest(".view");
  const keyboardNav = document.activeElement?.matches(".nav-item:focus-visible");
  if (view !== "logs") {
    journal.stopWatch();
    ++state.logRequest;
    clearTimeout(state.logSearchTimer);
  }
  if (previous === "browser" && view !== "browser") resetLegacyRecovery();
  if (previous === "profiles" && view !== previous) {
    for (const effect of $("#targets-list").getAnimations()) effect.cancel();
  }
  state.activeView = view;
  selectSection($(`.nav-item[data-view="${view}"]`));
  $$(".view").forEach((node) => node.classList.toggle("active", node.id === `view-${view}`));
  if (view !== previous || shortcut) window.scrollTo({top: 0, behavior: "instant"});
  if (shortcut || keyboardNav || (fromContent && view !== previous)) {
    $(".view.active").focus({preventScroll: true});
  }
  if (["browser", "profiles", "services"].includes(view)) loadFullDiagnostics();
  const contextProfile = previous === "profiles" ? state.selectedProfileKey
    : previous === "browser" ? $("#bot-profile").value
    : previous === "messages" ? state.messageScope
    : previous === "overview" ? state.launchProfileKey : null;
  if (view === "diagnostics") refreshAppChecks(contextProfile);
  if (view === "messages") loadMessages().catch(showError);
  if (view === "overview") loadHomeProfile().catch(showError);
  if (view === "browser") {
    if (previous !== view) retryBrowserProfileOnReturn();
    loadLegacyRecovery();
  }
  if (view === "services") {
    if (!state.telegramDirty) loadTelegramSettings();
  }
  if (view === "logs") {
    if (previous !== "logs") {
      state.logProfile = previous === "diagnostics" ? state.diagnosticProfileKey : contextProfile || state.launchProfileKey;
      activity.selectTab(logSource === "runs", !logSource);
      activity.resetFilters();
      state.logSource = logSource && logSource !== "runs" ? logSource : (state.logProfile ? preferredWorkerLog() : "launcher_log");
      resetEventFilters();
      state.logQuery = "";
    }
    loadLogs().catch(showError);
  }
}

async function refreshEditor(load) {
  // Temporarily disabling a field drops keyboard focus onto the document body.
  const field = document.activeElement;
  const scope = state.messageScope;
  const selection = field.selectionStart != null ? [field.selectionStart, field.selectionEnd, field.selectionDirection] : null;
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

function onButtonClick(selector, handle) {
  document.addEventListener("click", event => {
    const button = event.target.closest(selector);
    if (button) handle(button);
  });
}

function bindActions() {
  const targetFormEmpty = () => !$("#new-target-name").value && !$("#new-target-url").value;
  const formHasFocus = form => document.activeElement === document.body || form.contains(document.activeElement);

  function markRecipientsStale(key) {
    state.staleRecipients.add(key);
    renderProfiles(state.diagnostics);
  }

  $("#targets-list").addEventListener("input", event => {
    const field = event.target.closest("[data-streak-input]");
    if (field) showStreakDraft(field);
  });
  bindHomeActions();
  const refreshMessages = bindMessageEditor();
  onButtonClick("[data-remove-target]", async button => {
    const profile = findProfile(button.dataset.profileKey);
    const index = Number(button.dataset.removeTarget);
    const target = profile?.targets?.[index];
    if (!target) return;
    const profileName = distinctProfileNames(state.diagnostics.profiles.items).get(profile.key);
    if (!await confirmAction({title: "Удалить адресата?", message: `Убрать ${target.name} из профиля ${profileName}? История сохранится.`, confirmLabel: "Удалить", danger:true})) return;
    return runButtonTask(button, async () => {
      const {confirmed, data} = await postSetup("/api/target-action", {
        action: "remove", profile_key: profile.key, index, target_name: target.name, profile_url: target.url || null,
      });
      const refreshed = await syncSetup();
      if (!refreshed) markRecipientsStale(profile.key);
      if (!confirmed) {
        const updated = findProfile(profile.key);
        const absent = refreshed && Array.isArray(updated?.targets) &&
          !updated.targets.some(item => item.name === target.name || (target.url && item.url === target.url));
        toast(absent ? "Адресата больше нет в списке. Проверьте очередь."
          : "Удаление не подтверждено. Обновите список адресатов перед повтором.");
        return;
      }
      const notice = profileEditNotice("Адресат удалён", data);
      toast(refreshed ? notice : notice + " Обновите список адресатов.");
    });
  });
  bindBrowserActions();
  bindQueueActions();
  bindTelegramSettings();
  for (const [kind, filter] of [["profile", filterProfileList], ["target", filterTargetList]]) {
    const input = $(`#${kind}-search`);
    input.addEventListener("input", () => {
      filter();
      $(`#${kind}s-list`).scrollTop = 0;
      if (kind === "profile" && !input.value) revealProfileInList();
    });
    $(`#${kind}-search-clear`).addEventListener("click", () => {
      input.value = "";
      input.dispatchEvent(new Event("input"));
      input.focus();
    });
  }
  // Стрелки перемещают только фокус. Выбор остаётся за Enter или кликом.
  $("#view-profiles").addEventListener("keydown", event => {
    const {target, key} = event;
    if (event.isComposing || event.altKey || event.shiftKey || event.ctrlKey || event.metaKey ||
        !(target.matches(".profile-top") || (target.id === "profile-search" && key === "ArrowDown")) ||
        !["ArrowDown", "ArrowUp", "Home", "End"].includes(key)) return;
    const rows = $$("#profiles-list .profile-item:not([hidden]) .profile-top");
    const index = rows.indexOf(target);
    const next = key === "Home" ? rows[0] : key === "End" ? rows.at(-1)
      : key === "ArrowDown" ? rows[index + 1] : (rows[index - 1] || $("#profile-search"));
    if (!next?.offsetWidth) return;
    event.preventDefault();
    next.focus({preventScroll: true});
    (next.closest(".profile-item") || next).scrollIntoView({block: "nearest"});
  });
  $("#back-to-profiles").onclick = () => {
    const selected = $("#profiles-list .selected:not([hidden]) .profile-top");
    const control = selected || $("#profile-search");
    control.focus({preventScroll: true});
    control.scrollIntoView({block: "center", behavior: motionPreference.matches ? "smooth" : "instant"});
  };
  $("#create-profile-form").addEventListener("submit", async event => {
    event.preventDefault();
    const form = event.currentTarget;
    const button = form.querySelector("button");
    const status = $("#profile-create-status");
    const field = $("#new-profile-key");
    const name = field.value;
    const requested = name.trim();
    const selected = state.selectedProfileKey;
    status.textContent = "";
    delete status.dataset.needsRefresh;
    button.disabled = true;
    try {
      const {confirmed, data} = await postSetup("/api/profile-action", {action: "create", profile_key: requested});
      const key = confirmed ? data.key : requested;
      const refreshed = await syncSetup();
      const listed = refreshed && Boolean(findProfile(key));
      if (!confirmed && !listed) {
        throw new Error("Нет подтверждения. Нажмите «Обновить» и проверьте список профилей перед повтором.");
      }
      const unchanged = field.value === name;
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
          formHasFocus(form) &&
          !$("#targets-list .target-item") && targetFormEmpty()) {
        const target = $("#add-target-form");
        const hint = $("#target-create-status");
        $("#targets-list").before(hint);
        hint.textContent = result + " Добавьте адресата.";
        focusSetupForm(target);
      } else toast(result + " Добавьте адресата и войдите в TikTok.");
    } catch (error) {
      if (field.value === name) status.textContent = error.message;
      else toast(`Профиль ${requested}. ${error.message}`, "error");
    }
    finally { button.disabled = false; }
  });

  $("#add-target-form").addEventListener("submit", async event => {
    event.preventDefault();
    const form = event.currentTarget;
    const profileKey = form.dataset.profile;
    const editingSameProfile = () => form.dataset.profile === profileKey;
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
      if (!refreshed) markRecipientsStale(profileKey);
      if (!confirmed) {
        const profile = findProfile(profileKey);
        const handle = url.trim().replace(/^https:\/\/(www\.)?tiktok\.com\//, "").split(/[/?#]/)[0];
        if (!refreshed || !profile?.targets?.some(item =>
          item.name === name.trim() && item.url === "https://www.tiktok.com/" + handle)) {
          throw new Error("Нет подтверждения. Нажмите «Обновить» и проверьте список адресатов перед повтором.");
        }
      }
      if (editingSameProfile() && $("#target-search").value && formHasFocus(form)) {
        $("#target-search").value = "";
        filterTargetList();
      }
      const outcome = confirmed ? "Адресат добавлен." : "Адресат уже в списке.";
      if (editingSameProfile() && name === $("#new-target-name").value && url === $("#new-target-url").value) form.reset();
      const saved = targetDrafts.get(profileKey);
      if (saved?.name === name && saved.url === url) targetDrafts.delete(profileKey);
      if (!refreshed && editingSameProfile()) {
        status.dataset.loginHint = profileKey;
        setupNotice(status, outcome);
      } else if (state.activeView === "profiles" && editingSameProfile() &&
          !$("#profile-import-shortcut").hidden && targetFormEmpty()) {
        status.dataset.loginHint = profileKey;
        status.textContent = outcome + " Следующий шаг — войти в TikTok для этого профиля.";
        if (formHasFocus(form)) {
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
      if (editingSameProfile()) status.textContent = error.message;
      else toast(`Профиль ${profileKey}. ${error.message}`, "error");
    } finally {
      pendingTargetAdds.delete(profileKey);
      if (editingSameProfile()) button.disabled = false;
    }
  });

  onButtonClick("#view-profiles [data-login-profile]", button => {
    if (!button.hidden) openBrowserProfile(button.dataset.loginProfile || null);
  });

  onButtonClick("[data-action]", async button => {
    const restoreFocus = document.activeElement === button;
    button.disabled = true;
    button.setAttribute("aria-busy", "true");
    try {
      await runAction(button.dataset.action);
    } catch (error) {
      showError(error);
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

  const recipients = $("#profile-targets");
  const targetList = $("#targets-list");
  const targetForm = $("#add-target-details");
  let listTransition;
  recipients.addEventListener("focusin", () => listTransition?.cancel());
  onButtonClick("[data-profile-select], [data-queue-profile]", button => {
    const {queueProfile, profileSelect} = button.dataset;
    const key = profileSelect || queueProfile;
    const stacked = recipients.offsetLeft === recipients.previousElementSibling.offsetLeft;
    const animate = !stacked && key !== state.selectedProfileKey && motionAllowed();
    const previousTop = animate && targetForm.offsetTop;
    if (key !== state.selectedProfileKey) listTransition?.cancel();
    if (queueProfile) $("#profile-search").value = "";
    state.selectedProfileKey = key;
    renderProfiles(state.diagnostics || {});
    if (previousTop && targetList.offsetHeight) {
      // Учитываем появление поиска. При быстром выборе продолжаем с текущего положения формы.
      const end = targetList.offsetHeight;
      const start = Math.max(0, end + previousTop - targetForm.offsetTop);
      const frame = {overflow: "clip", maxHeight: "none", alignContent: "start"};
      listTransition = targetList.animate([
        {...frame, height: start + "px", opacity: .66},
        {...frame, height: end + "px", opacity: 1},
      ], {duration: 200, easing: "cubic-bezier(.3,.4,.25,1)"});
    }
    if (stacked) {
      recipients.focus({preventScroll: true});
      recipients.scrollIntoView({block: "start", behavior: motionPreference.matches ? "smooth" : "instant"});
    } else $("#profiles-list .selected [data-profile-select]")?.focus({preventScroll: !queueProfile});
  });

  onButtonClick(".nav-item, [data-go-view]", button => activateView(button.dataset.view || button.dataset.goView));
  onButtonClick("[data-open-log-source]", button => activateView("logs", button.dataset.openLogSource));

  function onButtonTask(selector, task) {
    onButtonClick(selector, button => runButtonTask(button, () => task(button)));
  }

  onButtonTask("[data-open-kind], [data-open-path], [data-open-current-log]", async button => {
    const {openKind, openPath, openParent, openCurrentLog} = button.dataset;
    const path = openCurrentLog !== undefined ? state.currentLogPath : openPath;
    const payload = openKind ? {kind: openKind} : {path: openParent === "1" ? parentPath(path) : path};
    if (openKind === "browser_profile") {
      payload.bot_profile_key = button.closest("#view-browser") ? $("#bot-profile").value : state.diagnostics?.state?.active_profile;
    }
    const result = await openAppPath(payload);
    toast(`Открыто: ${result.path}`);
  });

  onButtonClick("[data-copy-path], [data-copy-text]", button => {
    const {copyText, copyPath, copyLabel} = button.dataset;
    const value = copyText ?? copyPath ?? "";
    const isLink = copyText !== undefined;
    const label = copyLabel || (isLink ? "Ссылка" : "Путь");
    return copyWithNotice(value, label + (isLink ? " скопирована" : " скопирован"), value || `${label} недоступна`);
  });

  onButtonTask("[data-export-diagnostics]", async button => {
    const result = await postJson("/api/export-diagnostics", {format: button.dataset.exportDiagnostics});
    toast(`Диагностика экспортирована: ${result.name}`, "ok");
    await openAppPath({path: result.path});
  });

  onButtonClick("[data-profile-action]", async button => {
    const {profileAction: op, profileKey: key, pid, startedAt, launchRevision, cancelToken} = button.dataset;
    if (profileActionPending(op, key)) return;
    const dryRun = Boolean(state.diagnostics?.state?.dry_run);
    try {
      const result = await postProfileAction({
        action: op, profile_key: key,
        pid: pid ? Number(pid) : undefined,
        started_at: startedAt ? Number(startedAt) : undefined,
        launch_revision: launchRevision,
        cancel_token: cancelToken,
      });
      toast(op === "start" ? launchMessage(result, dryRun)
        : op === "stop" ? "Отправка профиля остановлена" : op === "cancel_queue" ? "Ожидание отменено"
        : op === "set_active" ? "Профиль выбран для расписания" : "Профиль обновлён");
      await refresh({ full: true });
    } catch (error) {
      if (error instanceof UnconfirmedLaunch) return;
      showError(error);
      if (["start", "stop", "cancel_queue"].includes(op)) {
        await refresh({full: true}).catch(showError);
      }
    }
  });

  onButtonClick("[data-target-action]", async button => {
    if (button.disabled) return;
    const row = button.closest(".target-item");
    const data = button.dataset;
    const profileKey = data.profileKey;
    const displayedRecipient = () => findProfile(profileKey)?.targets?.find(
      item => recipientId(profileKey, item) === row.dataset.recipient
    );
    let value = 0;
    button.disabled = true;
    try {
      let streakInput, expectedStreak;
      const profileUrl = row.dataset.profileUrl;
      const visible = data.targetAction === "confirm_visible";
      if (data.unconfirmed === "true") {
        const confirmed = await confirmAction(visible ? {
          title: "Сообщение есть в чате?",
          message: "Для адресата «" + data.targetName + "» начнётся пауза с текущего момента. Серия останется прежней.",
          confirmLabel: "Да, включить паузу",
          danger: false,
        } : {
          title: "Разрешить новую попытку?",
          message: "Повторная попытка может создать дубликат. Вы проверили чат TikTok и убедились, что сообщения там нет?",
          confirmLabel: "Проверил, разрешить",
        });
        if (!confirmed) return;
      }
      if (data.targetAction === "set_streak") {
        streakInput = row.querySelector("[data-streak-input]");
        if (!streakInput?.reportValidity()) return;
        value = streakInput.valueAsNumber;
        const saved = streakInput.defaultValue;
        expectedStreak = saved === "" ? null : Number(saved);
        if (streakInput.hasAttribute("data-conflict")) {
          const confirmed = await confirmAction({
            title: "Серия изменилась",
            message: (saved ? "Сейчас сохранено " + saved + "." : "Сохранённое число недоступно.") +
              " Записать " + value + " для «" + data.targetName + "»?",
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
      const result = await postJson("/api/target-action", {
        action: data.targetAction,
        expected_streak: expectedStreak,
        reviewed_guard: data.unconfirmed === "true" ? data.guardRevision : "",
        profile_key: data.profileKey,
        profile_url: profileUrl,
        target_name: data.targetName,
        value,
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
        toast(prefix + `Серия сохранена: ${value}` + (fresh ? "" : ". Обновите список адресатов."), fresh ? "ok" : "warn");
        return;
      }
      toast(visible ? "Проверка сохранена. Началась пауза" :
        data.unconfirmed === "true" ? "Новая попытка разрешена" : "Пауза сброшена");
      await refresh({ full: true });
    } catch (error) {
      if (data.targetAction === "set_streak") {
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
      showError(error);
    } finally {
      button.disabled = data.targetAction === "set_streak" && pendingStreakReads.has(row);
    }
  });

  $("#verify-launch").addEventListener("click", verifyLaunches);
  $("#refresh-button").addEventListener("click", () => {
    if (state.unconfirmedLaunches.size) return verifyLaunches();
    if (state.activeView === "messages") refreshMessages().catch(showError);
    if (state.activeView === "browser") loadLegacyRecovery();
    if (state.activeView === "services" && !state.telegramDirty) refreshEditor(loadTelegramSettings);
    if (state.activeView === "diagnostics" && !state.diagnosticBusy) refreshAppChecks();
    const full = state.fullDiagnosticsLoaded || state.activeView === "logs";
    refresh({ full }).catch(showError);
  });
  $("#refresh-toggle").addEventListener("click", ({currentTarget: toggle}) => {
    state.autoRefresh = !state.autoRefresh;
    if (!state.autoRefresh) journal.stopWatch();
    else if (state.activeView === "logs" && !readingEventHistory()) loadLogs();
    updateEventMode();
    toggle.setAttribute("aria-checked", String(state.autoRefresh));
    toggle.title = state.autoRefresh ? "Автообновление данных каждые 30 секунд" : "Включить автообновление данных";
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
    if (motionAllowed()) {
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
      if (button.disabled || button.hidden) return;
      if (state.modeChange) {
        const change = state.modeChange;
        if (!change.offline) return;
        change.offline = false;
        renderModeChange();
        await refreshMode(change);
        return;
      }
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
      if (errorMessage) toast(errorMessage, "error");
      else if (refreshed && state.diagnostics?.state?.dry_run === enabled) {
        toast(enabled ? "Включена проверка без отправки." : "Отправка сообщений разрешена.", "ok");
      } else if (refreshed) toast("Режим не изменился. Проверьте данные.");
    });
  }
  $("#diagnostic-technical-summary").addEventListener("toggle", ({currentTarget}) => {
    if (currentTarget.open) loadFullDiagnostics();
  });

  bindEventViewer();

  const scheduleEnabled = $("#schedule-enabled");
  const repeat = $("#schedule-12h");
  const status = $("#schedule-result");

  function updateScheduleDraft() {
    const schedule = state.diagnostics?.worker_schedule || {};
    const summary = scheduleSummary(schedule);
    const enabled = scheduleEnabled.checked;
    if (!enabled) repeat.checked = false;
    state.scheduleDirty = summary.status === "unknown" || enabled !== (summary.status === "enabled") ||
      (enabled && repeat.checked !== Boolean(schedule.every_12_hours));
    status.textContent = "";
    renderSchedule(schedule, summary);
  }

  scheduleEnabled.addEventListener("change", updateScheduleDraft);
  repeat.addEventListener("change", updateScheduleDraft);
  $("#schedule-save").addEventListener("click", async ({currentTarget: button}) => {
    if (state.scheduleSaveInFlight) return;
    const control = document.activeElement === button ? button : null;
    const caption = button.querySelector("span");
    const oldText = caption.textContent;
    status.dataset.error = "false";
    status.textContent = "";
    state.scheduleSaveInFlight = true;
    button.disabled = true;
    caption.textContent = "Сохраняю";
    let refreshFailure;
    try {
      scheduleEnabled.disabled = repeat.disabled = true;
      const {confirmed, data} = await postSetup("/api/schedule", {
        enabled: scheduleEnabled.checked,
        every_12_hours: repeat.checked,
      });
      if (data?.busy) throw new Error("Расписание уже сохраняется. Ваши изменения не применены. Повторите позже.");
      if (confirmed && data?.save_confirmed === true) {
        state.scheduleDirty = false;
        status.textContent = "Автозапуск сохранён.";
        refreshFailure = "Автозапуск сохранён. Не удалось обновить данные. Нажмите «Обновить».";
      } else {
        status.dataset.error = "true";
        status.textContent = confirmed
          ? "Windows не подтвердила настройки. Проверьте расписание на главной."
          : "Ответ не получен. Проверьте расписание на главной. Повторный запрос не отправлялся.";
        refreshFailure = "Сохранение не подтверждено. Нажмите «Обновить» и проверьте расписание.";
      }
      await refresh({fresh: true, silent: true, waitForResult: true});
    } catch (error) {
      status.dataset.error = "true";
      status.textContent = refreshFailure || error.message;
    } finally {
      state.scheduleSaveInFlight = false;
      renderSchedule(state.diagnostics?.worker_schedule || {});
      caption.textContent = oldText;
      restoreServiceFocus(control, status);
    }
  });

  onButtonTask("#worker-self-test-button, #overview-worker-self-test-button", async () => {
    const result = await postJson("/api/worker-self-test", {no_browser: true});
    renderMaintenanceResult("Проверка worker", result);
    toast(result.ok ? "Самотест пройден" : "Самотест требует внимания", result.ok ? "ok" : "warn");
    await refresh();
  });
  onButtonTask("#project-backup-button", async () => {
    const result = await postJson("/api/project-backup", {});
    renderMaintenanceResult("Резервная копия исходников", result);
    toast(`Копия исходников создана · ${formatBytes(result.size_bytes)}`, "ok");
    if (result.path) await openAppPath({path: parentPath(result.path)});
  });
}

function startAutoRefresh() {
  const update = () => refresh({silent: true}).catch(showError);
  const interval = state.autoRefreshIntervalMs;
  setInterval(() => {
    if (state.autoRefresh && !document.hidden && Date.now() - state.lastRefreshAt >= interval - 1000) update();
  }, interval);
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) journal.stopWatch();
    else if (state.autoRefresh) update();
  });
}

function bindShortcuts() {
  const sidebar = $(".sidebar");
  const updateScrollInset = () => {
    const inset = sidebar.offsetWidth >= sidebar.parentElement.clientWidth - 1 && getComputedStyle(sidebar).position === "sticky"
      ? sidebar.offsetHeight : 0;
    document.documentElement.style.setProperty("--nav-inset", inset + "px");
  };
  new ResizeObserver(updateScrollInset).observe(sidebar);
  matchMedia("(max-height: 480px)").addEventListener("change", updateScrollInset);
  updateScrollInset();

  document.addEventListener("keydown", event => {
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
    const key = controlKey(event);
    const once = action => {
      event.preventDefault();
      if (!event.repeat) action();
    };
    if (key === "S" && !event.shiftKey && state.activeView === "messages") {
      return once(() => {
        if (!state.updateEditingLocked && !$("dialog[open]")) $("#message-save").click();
      });
    }
    if (event.key === "F5" || (key === "R" && !event.shiftKey)) return once(() => $("#refresh-button").click());
    if (!key || document.documentElement.classList.contains("settings-blocked")) return;
    if (event.shiftKey && key === "C") {
      return once(() => copyWithNotice($(".view.active")?.innerText || "", "Раздел скопирован", "Не удалось скопировать раздел"));
    }
    if (event.shiftKey ? key === "R" : key === ".") {
      return once(() => runAction(event.shiftKey ? "restart_all" : "stop_all").catch(showError));
    }
    if (event.shiftKey) return;
    if (key === "L" || key === "8") {
      return once(() => {
        if (key === "L") activity.selectTab(false);
        activateView("logs", key === "L" ? preferredWorkerLog() : null, key === "8");
        if (key === "L") $("#log-search").focus();
      });
    }
    if (/^[0-9]$/.test(key)) {
      const item = $(`.nav-item[aria-keyshortcuts="Control+${key}"]`);
      if (item) {
        event.preventDefault();
        activateView(item.dataset.view, null, true);
      }
    }
  });
}

applyTheme(state.theme);
bindSettingsRecovery();
bindActions();
profileEditor.bind();
journal.bind();
activity.bind();
$("#update-notice-open").addEventListener("click", () => {
  $("#source-updates").open = true;
  const status = $("#update-status");
  const target = !status.hidden && !status.disabled ? status : $("#update-message");
  target.focus({preventScroll: true});
  target.scrollIntoView({block: "center"});
});
updates.bind();
bindAppChecks();
bindShortcuts();
refresh({ startup: true }).catch(showError);
startAutoRefresh();
startQueueClock();
