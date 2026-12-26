"use strict";

const changedAccessLabel = "Изменились права в Telegram";

function queuePaused(diag) {
  return Boolean(diag?.state?.paused || diag?.worker_queue?.paused);
}

function profileTargetCount(profile) {
  return Number(profile.target_count ?? profile.targets?.length ?? 0);
}

function profileLaunchBlock(profile, diag) {
  if (diag.worker_queue?.error) return "Нет данных";
  if (diag.state?.stop_requested) return "Остановка…";
  if (state.modeChange) return "Обновите режим запуска";
  if (state.unconfirmedLaunches.has(profile.key)) return "Проверьте предыдущий запуск";
  if (state.staleRecipients.has(profile.key)) return "Обновите список адресатов";
  if (!profile.enabled) return "Профиль отключён";
  if (profile.duplicate_targets) return "Адресаты повторяются";
  if (!profileTargetCount(profile)) return "Нет адресата";
  if (profile.targets?.some(target => target.state?.delivery_unconfirmed)) return "Проверьте отправку";
  if (profile.messages_ready === false) return "Проверьте сообщения";
  return queuePaused(diag) ? "На паузе" : "";
}

// Для строки и обоих счётчиков действует одно решение о возобновлении заявки.
function pendingJobs(diag, profiles) {
  const {waiting = [], awaiting_login = []} = diag.worker_queue || {};
  let waitingCount = 0, changed = 0, login = 0, ready = 0, blocked = 0;
  const jobs = [];
  function add(item, needsLogin) {
    let reason = "";
    if (item.access_changed) {
      changed++;
      reason = changedAccessLabel;
    } else if (!needsLogin) waitingCount++;
    else if (!diag.profiles?.items) reason = "Загрузка профилей…";
    else if (!profiles.has(item.profile)) {
      blocked++;
      reason = "Профиль недоступен";
    } else if (!item.can_resume) login++;
    else {
      reason = profileLaunchBlock(profiles.get(item.profile), diag);
      if (reason) blocked++;
      else ready++;
    }
    jobs.push({item, needsLogin, reason});
  }
  for (const job of waiting) add(job, false);
  for (const job of awaiting_login) add(job, true);
  const counts = [
    waitingCount && `Ожидают запуска: ${waitingCount}`,
    !diag.profiles?.items && awaiting_login.length && "Загрузка профилей…",
    changed && `${changedAccessLabel}: ${changed}`,
    login && `Ждут входа: ${login}`,
    ready && `Можно продолжить: ${ready}`,
    blocked && `Приостановлено: ${blocked}`,
  ].filter(Boolean);
  return {jobs, counts, waitingCount};
}

function canResumeAfterLogin(job) {
  return job.can_resume && !job.access_changed;
}

function profileEditNotice(message, result) {
  if (result?.queue_update_failed) return message + ". Не удалось обновить очередь. Проверьте ожидающие заявки.";
  if (result?.cancelled_jobs) return message + ". Заявка с прежними настройками удалена из очереди.";
  return message;
}

function renderWorkerQueue(diag) {
  const box = $("#worker-queue-list");
  if (!box) return;
  const queue = diag.worker_queue || {};
  const current = queue.current;
  const stopping = Boolean(diag.state?.stop_requested);
  const paused = queuePaused(diag);
  const dryRun = Boolean(diag.state?.dry_run);
  const profileItems = diag.profiles?.items;
  const profiles = indexBy(profileItems, "key");
  const names = distinctProfileNames([...profiles.values()]);
  const queueName = item => names.get(item.profile) || item.label || item.profile;
  const {jobs, counts, waitingCount} = pendingJobs(diag, profiles);
  renderQueueStatus({counts, paused, stopping, error: queue.error});
  const help = $(".queue-help");
  help.hidden = Boolean((!state.modeChange && !dryRun) || current || jobs.length || stopping || queue.error || paused);
  if (!help.hidden) setPlainText(".queue-help", state.modeChange ? "Обновите режим перед запуском очереди." : "При проверке сообщения не отправляются.");
  const summary = [];
  if (queue.error) summary.push(queue.error);
  else if (stopping) summary.push("Остановка ещё не завершена.");
  else {
    if (paused && diag.state?.settings_recovered_at) {
      summary.push("Прежние настройки не найдены. " + recoveryHint);
    } else if (paused) summary.push("Отправка на паузе. Ожидающие профили сохранены.");
    else if (current && !jobs.length) summary.push("В работе");
    for (const count of counts) summary.push(count.endsWith("…") ? count : count + ".");
    if (!summary.length) summary.push("Нет ожидающих запусков");
  }
  const statusLine = $("#worker-queue-status");
  statusLine.classList.toggle("error", Boolean(queue.error));
  updateMarkup(statusLine, summary.map(text => `<span>${escapeHtml(text)}</span>`).join(" "));
  const focusedControl = document.activeElement?.closest(".queue-actions button");
  $("#worker-queue-clear").dataset.cancelToken = queue.cancel_token || "";
  $("#worker-queue-clear").hidden = Boolean(queue.error) || !jobs.length;
  const launchBlocked = Boolean(state.modeChange || state.unconfirmedLaunches.size);
  $("#worker-queue-pause").hidden = Boolean(launchBlocked && paused) || stopping || Boolean(queue.error) || (!jobs.length && !current && !paused);
  $("#worker-queue-pause").textContent = paused
    ? (dryRun ? "Снять паузу" : "Продолжить отправку") : "Пауза отправки";
  const resume = $("#worker-queue-resume");
  resume.hidden = !waitingCount || Boolean(launchBlocked || current || paused || stopping || queue.error || !queue.resume_token);
  resume.dataset.resumeToken = queue.resume_token || "";
  // Сохраняем фокус на неизменившихся кнопках и не повторяем эффект при автообновлении.
  const focused = box.contains(document.activeElement) ? document.activeElement : null;
  const focusedJob = focused?.closest("[data-job]")?.dataset.job;
  const previous = new Map(Array.from(box.children, row => [row.dataset.job, row]));
  const rows = [];
  const profileLink = (item, text) => {
    const link = document.createElement("button");
    link.type = "button";
    link.className = "queue-profile-link";
    const name = document.createElement("span");
    name.className = "queue-profile-name";
    name.textContent = text;
    link.append(name);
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
    const name = profileLink(current, queueName(current));
    const status = document.createElement("span");
    status.className = stopping || paused ? "badge warn" : "badge ok";
    status.textContent = stopping ? "Остановка…" : paused ? "На паузе" : dryRun ? "Проверка" : "Выполняется";
    name.append(status);
    row.append(name);
    put(row, "current:" + current.profile);
  }
  for (const {item, needsLogin, reason} of jobs) {
    const row = document.createElement("div");
    row.className = "worker-queue-row";
    const label = queueName(item);
    const actions = document.createElement("div");
    actions.className = "worker-queue-actions";
    const status = reason || (item.can_resume ? "Можно продолжить" : "Нужен вход");
    const profileButton = profileLink(item, label);
    if (needsLogin || item.access_changed) {
      const stateLabel = document.createElement("span");
      stateLabel.className = "queue-job-status badge " + (item.can_resume && !reason ? "info" : "warn");
      stateLabel.textContent = status;
      profileButton.append(stateLabel);
    }
    if (!needsLogin) {
      const position = document.createElement("span");
      position.className = "queue-position";
      position.textContent = item.position;
      profileButton.prepend(position);
    }
    const created = new Date(Number(item.created_at) * 1000);
    if (created.getTime() > 0) {
      const time = document.createElement("time");
      time.dateTime = created.toISOString();
      time.textContent = "В очереди с " + created.toLocaleString("ru-RU", {
        day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit"
      });
      profileButton.append(time);
    } else if (!needsLogin && !item.access_changed) {
      const waiting = document.createElement("span");
      waiting.className = "badge info";
      waiting.textContent = "Ожидает запуска";
      profileButton.append(waiting);
    }
    if (needsLogin && !item.access_changed) {
      const action = document.createElement("button");
      action.className = "btn secondary mini";
      action.textContent = item.can_resume ? "Продолжить" : "Войти в TikTok";
      action.disabled = Boolean(queue.error || reason);
      if (item.can_resume) {
        action.dataset.profileAction = "start";
        action.dataset.profileKey = item.profile;
        action.dataset.launchRevision = profiles.get(item.profile)?.launch_revision || "";
      } else action.dataset.loginProfile = item.profile;
      actions.append(action);
    }
    const cancel = document.createElement("button");
    cancel.className = "btn secondary mini";
    cancel.textContent = item.access_changed ? "Отменить заявку" : "Отменить";
    cancel.title = `Отменить ожидание для профиля ${label}`;
    cancel.dataset.queueCancel = "";
    cancel.dataset.profileKey = item.profile;
    cancel.addEventListener("click", async () => {
      if (!cancel.isConnected || profileActionPending("cancel_queue", item.profile)) return;
      if (document.activeElement === cancel) {
        (profileButton.disabled ? statusLine : profileButton).focus({preventScroll: true});
      }
      try {
        await trackProfileAction("cancel_queue", item.profile, () => postJson("/api/worker-queue/cancel", {
          profile: item.profile, cancel_token: item.cancel_token,
        }));
      } catch (error) { showError(error); }
      await refresh().catch(showError);
    });
    actions.append(cancel);
    row.append(profileButton, actions);
    put(row, "pending:" + item.profile + ":" + item.cancel_token);
  }
  for (const old of previous.values()) old.remove();
  const animate = motionAllowed() && box.offsetWidth;
  for (const [index, row] of rows.entries()) {
    if (box.children[index] === row) continue;
    const changed = !row.isConnected;
    placeRow(box, row, index);
    if (animate && changed) {
      row.animate([{backgroundColor: "var(--blue-soft)"}, {backgroundColor: "transparent"}], {duration: 300, easing: "ease-out"});
    }
  }
  syncProfileActions();
  if (focusedControl?.hidden || (focusedJob && document.activeElement === document.body)) {
    // When the available actions change, keep the same job in view without
    // shifting keyboard focus onto a replacement action such as cancellation.
    const row = rows.find(item => item.dataset.job === focusedJob);
    const link = row?.querySelector(".queue-profile-link:enabled");
    const next = focused?.isConnected && !focused.disabled ? focused : link || statusLine;
    next.focus({preventScroll: true});
    next.scrollIntoView({block: "nearest"});
  }
}

function bindQueueActions() {
  function bindQueueCommand(selector, path, makePayload, message) {
    const button = $(selector);
    button.addEventListener("click", async () => {
      button.disabled = true;
      try {
        await postJson(path, makePayload(button.dataset));
        toast(message, "ok");
      } catch (error) {
        showError(error);
      } finally {
        if (!await syncSetup()) toast("Проверьте состояние очереди после восстановления связи.");
        button.disabled = false;
      }
    });
  }
  bindQueueCommand("#worker-queue-clear", "/api/worker-queue/cancel",
    data => ({cancel_token: data.cancelToken}), "Ожидающие запуски отменены.");
  bindQueueCommand("#worker-queue-resume", "/api/worker-queue/resume",
    data => ({resume_token: data.resumeToken}), "Очередь продолжена.");
}
