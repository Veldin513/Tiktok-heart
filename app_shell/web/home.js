"use strict";

// Главная страница и отсчёт паузы выбранного профиля.

function renderHomeEnvironment(dependencies) {
  const required = (dependencies?.modules || []).filter(item => item.required);
  const missing = required.some(item => !item.installed);
  $("#open-checks").dataset.state = missing ? "warn" : required.length ? "ok" : "";
  setText("#home-environment", missing ? "Не хватает компонентов"
    : required.length ? "Компоненты найдены" : "Проверить приложение");
}

function renderHomeReadinessLabel() {
  // The overview describes its selected profile, never a percentage calculated
  // from another profile, optional services or historical log lines.
  const selected = state.homeReadiness;
  const ready = selected && selected.key === state.launchProfileKey;
  const badge = $("#home-readiness");
  badge.className = "visually-hidden";
  setPlainText("#home-readiness", ready ? selected.label : "Проверяем профиль…");
}

function renderProfileSelectors(diag) {
  $("#view-overview").classList.remove("startup-error");
  const profiles = diag.profiles?.items;
  if (!Array.isArray(profiles)) return;
  const launch = $("#launch-profile");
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
    renderMessageProfiles(profiles, names);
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
    $("#home-last-result").className = "no-runs";
    renderHomeReadinessLabel();
    renderHomeQueue();
    setPlainText("#home-schedule-profile", "Профиль не выбран");
    $("#home-schedule-profile").removeAttribute("title");
    renderHomeWorkerState(diag);
    return;
  }
  const active = profiles.find(p => p.key === diag.state?.active_profile);
  if (!profiles.some(p => p.key === state.launchProfileKey)) {
    state.launchProfileKey = active?.key || profiles[0].key;
    clearHomeProfile();
  }
  launch.value = state.launchProfileKey;
  const scheduled = active || profiles.find(p => p.active);
  launch.title = launch.selectedOptions[0]?.text || "";
  const scheduledName = scheduled ? launch.options[profiles.indexOf(scheduled)].text : "Профиль не выбран";
  setText("#home-schedule-profile", scheduledName);
  $("#home-schedule-profile").title = scheduledName;
  if (state.homeQueue) renderHomeLaunch(diag);
}

// «Остановить всё» относится к работающему процессу, даже если выбран другой профиль.
function renderHomeWorkerState(diag, runningProfile = "", dryRun = diag.state?.dry_run) {
  const queue = diag.worker_queue || {};
  const active = Boolean(runningProfile || queue.current || diag.worker?.running);
  const name = runningProfile || queue.current?.label || queue.current?.profile;
  const suffix = name ? ` · ${name}` : "";
  $("#home-current-state").title = name || "";
  $("#home-current-state").dataset.running = String(active);
  const status = workerStatus(diag, active, dryRun);
  setPlainText("#home-current-state", status ? status.label + suffix : "Сейчас отправка не выполняется.");
  return active;
}

function renderQueueStatus({counts, paused, stopping, error}) {
  const summary = paused ? ["Очередь на паузе", ...counts] : counts;
  const labels = error ? ["Проверьте очередь в диагностике"]
    : stopping ? ["Остановка ещё не завершена"]
    : summary.length ? summary : ["Нет ожидающих запусков"];
  const status = $("#home-queue-status");
  if (status.textContent === labels.join(" ")) return;
  status.innerHTML = labels.map(label => `<span>${escapeHtml(label)}</span>`).join(" ");
  if (state.homePresented) flashChange(status);
}

function clearHomeProfile(error = "") {
  activity.clearHome();
  state.homeQueue = null;
  state.homeReadiness = error ? {key: state.launchProfileKey, kind: "warn", label: "Не удалось проверить"} : null;
  setPlainText("#home-last-result", error ? "Нет данных о запуске" : "Загрузка…");
  $("#home-last-result").className = "";
  setPlainText("#home-last-meta", "");
  setPlainText("#home-notification", "");
  const launch = $("#launch-selected");
  launch.disabled = true;
  launch.removeAttribute("aria-busy");
  launch.classList.remove("is-running");
  $("#home-editors").hidden = true;
  setPlainText("#home-targets-info", "");
  setPlainText("#home-messages-info", "");
  showHomeAction(error ? "retry" : null, "Повторить");
  if (displayedWorker(state.diagnostics) || state.diagnostics?.state?.stop_requested) {
    renderHomeWorkerState(state.diagnostics);
  } else {
    setPlainText("#home-current-state", "");
    delete $("#home-current-state").dataset.running;
    $("#home-current-state").removeAttribute("title");
  }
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

function showHomeAction(action, caption, setup = action === "create") {
  const shortcut = $("#home-next-step");
  const replaceLaunch = Boolean(action && caption);
  shortcut.hidden = !replaceLaunch;
  shortcut.disabled = action === "verify-launch" && $("#verify-launch").disabled;
  shortcut.dataset.destination = replaceLaunch ? action : "";
  shortcut.textContent = replaceLaunch ? caption : "";
  $("#launch-selected").hidden = replaceLaunch;
  const current = $(".home-steps [aria-current]");
  const next = setup ? $(`.home-steps [data-step="${action}"]`) : null;
  if (current !== next) {
    current?.removeAttribute("aria-current");
    next?.setAttribute("aria-current", "step");
  }
}

function renderHomeEditors(data) {
  const queue = data.queue || {};
  const messages = data.message_summary;
  const total = Number(queue.target_count ?? data.targets?.length ?? 0);
  const targets = queue.duplicate_targets ? "Есть повторы" : !total ? "Пока нет"
    : queue.cooldown_count === total && !queue.ready_count ? `На паузе · ${total}`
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
  const setup = data.history_revision === "empty" && !data.run?.run_id && !held
    && !data.queue?.duplicate_targets && !data.queue?.unconfirmed_count
    && (action === "browser" || (action === "profiles" && addTarget)
      || (action === "messages" && !data.message_summary?.error));
  state.homeReadiness = { key, kind, label, action, dryRun, enqueue, addTarget, setup, waiting: Boolean(waiting),
    position: waiting?.position, running: data.worker_running, accessChanged: (waiting || held)?.access_changed };
  renderHomeReadinessLabel();
  setPlainText("#launch-readiness", hint);
  const caption = { browser: "Войти в TikTok", profiles: addTarget ? "Добавить адресата" : "Открыть профиль",
    messages: "К сообщениям", queue: "К очереди", diagnostics: "Диагностика" }[action];
  showHomeAction(action, caption, setup);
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
  if (destination === "browser") return openBrowserProfile(key);
  const addTarget = (destination === "targets" || destination === "profiles") && state.homeQueue?.target_count === 0;
  openProfileLists(key, addTarget ? "targets" : destination);
  if (addTarget) focusSetupForm($("#add-target-form"));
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

function renderHomeLaunch(diag, data) {
  const key = state.launchProfileKey;
  const queue = diag.worker_queue || {};
  const stopping = Boolean(diag.state?.stop_requested);
  const paused = queuePaused(diag);
  const dryRun = Boolean(data?.dry_run ?? diag.state?.dry_run);
  const waiting = (queue.waiting || []).find(p => p.profile === key);
  const held = (queue.awaiting_login || []).find(p => p.profile === key);
  const running = Boolean(data?.worker_running || queue.current?.profile === key);
  const blocked = held && !canResumeAfterLogin(held);
  const locked = Boolean(stopping || paused || queue.error || waiting || running || blocked);
  // Состояние очереди может запретить запуск сразу. Разрешить его может только ответ по профилю.
  if (!data && !locked) return;
  const button = $("#launch-selected");
  if (data) {
    if (state.activeView === "overview" && !state.modeChange) renderMode(diag, dryRun);
    button.dataset.launchRevision = data.launch_revision || "";
    button.dataset.dryRun = String(dryRun);
  }
  const activeName = running ? $("#launch-profile").title || data?.label || key : "";
  const workerActive = renderHomeWorkerState(diag, activeName, dryRun);
  const profile = data || {readiness: {}, queue: state.homeQueue, scheduled: diag.state?.active_profile === key};
  renderHomeReadiness({...profile, worker_running: running}, {queue, paused, stopping, dryRun, waiting, held});
  button.removeAttribute("aria-busy");
  button.classList.toggle("is-running", running || stopping);
  button.disabled = locked || Boolean(state.modeChange) || profile.readiness.kind !== "ok";
  button.textContent = stopping ? "Остановка…" : running ? (dryRun ? "Проверка…" : "Отправляется…")
    : (waiting || held)?.access_changed ? "Запуск недоступен" : waiting ? `В очереди · №${waiting.position}`
    : blocked ? "Нужен вход" : held ? "Продолжить" : workerActive || queue.waiting?.length ? "В очередь"
    : dryRun ? "Запустить проверку" : "Запустить";
  if (profileActionPending("start", key) && !stopping) markPendingLaunch(button);
  renderHomeQueue();
}

async function loadHomeProfile() {
  const key = state.launchProfileKey;
  if (!key) return;
  stopHomeClock();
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
    const next = data.queue?.next_send_at;
    const showDeadline = next && !data.queue.recipients?.some(item =>
      !item.unconfirmed && !item.ready && item.next_send_at === next);
    state.homeQueue = {...data.queue, showDeadline, receivedAt: Date.now()};
    renderHomeLaunch(state.diagnostics || {}, data);
    renderHomeEditors(data);
    renderLastAttempt(data.run || {});
    activity.showHome(key, data);
    // Подсвечиваем только новые данные. Отсчёт секунд и обычное обновление остаются неподвижными.
    const presented = state.homePresented;
    state.homePresented = true;
    if (presented && state.activeView === "overview" && !document.hidden) {
      if (!previous || previousResult !== $("#home-last-result").textContent) flashChange($("#home-last-result"));
      if (previous?.label !== state.homeReadiness.label || previous?.kind !== state.homeReadiness.kind ||
        !previousQueue || ["ready_count", "unconfirmed_count", "duplicate_targets"].some(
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

function renderLastAttempt(run) {
  const result = run.outcome;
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
  const count = total > 1 && accepted > 0 && accepted <= total ? `Принято ${accepted} из ${total}` : "";
  let detail = cooldownSkip || reason === "dry_run" ? "" : result?.warning || runReasons[reason] || "";
  if (result?.code === "unknown") detail = ["offline", "queue_interrupted", "run_incomplete", "run_unreadable", "inbox_unavailable"].includes(reason)
    ? runReasons[reason] + " " + runReasons.delivery_unconfirmed : runReasons.delivery_unconfirmed;
  else if (accepted > 0) detail = detail.replace(" Отправка не начиналась.", "");
  $("#home-last-meta").textContent = [count, at ? `Когда: ${formatShortTime(at, true)}` : "", detail].filter(Boolean).join(" · ");
  const resultClass = result ? `result-${activity.resultKind(run)}` : "no-runs";
  if (!$("#home-last-result").classList.contains(resultClass)) $("#home-last-result").className = resultClass;
  $("#home-notification").textContent = notificationSummary(run.notification);
}

function homeStatus(tone, value, meta = "", until = "") {
  const box = $("#home-status");
  if (box.dataset.tone !== tone) {
    box.dataset.tone = tone;
    const icon = {ready: "m8 12 3 3 5-6", warn: "M12 7v6m0 4h.01", info: "M12 11v5m0-9h.01", wait: "M12 7v5l4 2"};
    $("#home-status-icon").setAttribute("d", icon[tone]);
  }
  setPlainText("#queue-value", value);
  setPlainText("#queue-until", until);
  setPlainText("#queue-meta", meta);
}

function stopHomeClock() {
  clearTimeout(state.homeTimer);
  state.homeTimer = null;
}

function renderHomeQueue() {
  stopHomeClock();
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
  if (!key) return homeStatus("info", "Создайте первый профиль", "Затем добавьте адресата и войдите в TikTok.");
  if (!queue || !status) return homeStatus(status ? "warn" : "info", status?.label || "Проверяем профиль…");
  const deadline = Number(queue.next_send_at || 0) * 1000;
  const remaining = deadline || (queue.next_send_in_s > 0 ? queue.receivedAt + queue.next_send_in_s * 1000 : 0);
  const remainingMs = remaining - Date.now();
  const left = Math.max(0, Math.ceil(remainingMs / 1000));
  const ready = Number(queue.ready_count || 0);
  const cooling = Number(queue.cooldown_count || 0);
  const scheduledNow = deadline && !left && cooling;
  const visible = !document.hidden && state.activeView === "overview";
  if (left > 0 && visible) {
    // Выше часа отображаются минуты. Если отсчёт перекрыт предупреждением, важен лишь конец паузы.
    const countdown = !status.dryRun && !status.running && !status.waiting && status.kind !== "warn" &&
      status.kind !== "bad" && queue.target_count && (!ready || cooling) && !profileActionPending("start", key);
    const step = left >= 3600 ? 60 : 1;
    const delay = countdown ? remainingMs - (left - left % step - 1) * 1000 : remainingMs;
    state.homeTimer = window.setTimeout(renderHomeQueue, Math.min(delay, 2147483647));
  }
  // Общее обновление уже запрашивает сводку выбранного профиля.
  if (scheduledNow && visible && !state.refreshInFlight &&
      (state.homeDeadlineChecked?.key !== key || state.homeDeadlineChecked?.deadline !== deadline)) {
    // Recheck once at this deadline, including with automatic refresh disabled.
    // No launch and no repeated requests if the server still returns this date.
    state.homeDeadlineChecked = {key, deadline};
    loadHomeProfile().catch(showError);
  }
  if (profileActionPending("start", key)) return homeStatus("info", "Запрашиваем запуск…");
  if (status.addTarget && status.action === "profiles" && !queue.duplicate_targets && !queue.unconfirmed_count && status.kind === "warn") {
    return homeStatus("info", "Настройка профиля", "Укажите имя из списка чатов TikTok и ссылку или @username.");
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
    return homeStatus(status.setup ? "info" : "warn", status.label, details[status.action]);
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
  let when = "";
  if (deadline && queue.showDeadline) {
    const at = new Date(remaining);
    const day = at.toDateString() === new Date().toDateString() ? "Сегодня" : shortDay(at);
    when = day + " в " + at.toLocaleTimeString("ru-RU", {hour: "2-digit", minute: "2-digit"});
  }
  homeStatus("wait", "Через " + formatDuration(left), status.enqueue
    ? "При запуске из очереди время проверится заново." : "Если запустить сейчас, отправка будет пропущена.", when);
}

function bindHomeActions() {
  // При смене доступного действия повторный Enter не должен запускать отправку.
  $(".home-control").addEventListener("focusout", ({target, relatedTarget}) => {
    if (!relatedTarget && state.activeView === "overview" && (target.disabled || target.hidden) &&
        target.matches("#launch-selected, #home-next-step")) $("#launch-profile").focus({preventScroll: true});
  });
  for (const [id, destination] of [["home-next-step", null], ["home-open-queue", "queue"],
    ["home-messages", "messages"], ["home-targets", "targets"]]) {
    $("#" + id).addEventListener("click", event => {
      openHomeDestination(destination || event.currentTarget.dataset.destination).catch(showError);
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
    loadHomeProfile().catch(showError);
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
      showError(error);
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
}
