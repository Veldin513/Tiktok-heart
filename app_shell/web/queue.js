"use strict";

const changedAccessLabel = "Изменились права в Telegram";

function queueCounts(queue) {
  const waiting = queue.waiting || [];
  const held = queue.awaiting_login || [];
  const waitingCount = waiting.filter(job => !job.access_changed).length;
  const heldChanged = held.filter(job => job.access_changed).length;
  const needsLogin = held.filter(job => !job.access_changed && !job.can_resume).length;
  return {waitingCount, changed: waiting.length - waitingCount + heldChanged, heldChanged, needsLogin};
}

function canResumeAfterLogin(job) {
  return job.can_resume && !job.access_changed;
}

function profileEditNotice(message, result) {
  if (result?.queue_update_failed) return message + ". Не удалось обновить очередь. Проверьте ожидающие заявки.";
  if (result?.cancelled_jobs) return message + ". Заявка с прежними настройками удалена из очереди.";
  return message;
}

function renderWorkerQueue(queue, stopping = false) {
  const box = $("#worker-queue-list");
  if (!box) return;
  box.classList.add("worker-queue-list");
  const current = queue.current;
  const entries = queue.waiting || [];
  const {waitingCount, changed, heldChanged} = queueCounts(queue);
  const held = queue.awaiting_login || [];
  const profileItems = state.diagnostics?.profiles?.items;
  const profiles = new Map((profileItems || []).filter(Boolean).map(profile => [profile.key, profile]));
  const names = distinctProfileNames([...profiles.values()]);
  const queueName = item => {
    const name = names.get(item.profile);
    return name && name !== (profiles.get(item.profile)?.label || item.profile) ? name : item.label || item.profile;
  };
  const heldReason = (item) => {
    if (item.access_changed) return changedAccessLabel;
    if (!profileItems) return "Загрузка профилей…";
    const profile = profiles.get(item.profile);
    if (!profile) return "Профиль недоступен";
    if (!item.can_resume) return "";
    if (state.modeChange) return "Обновите режим запуска";
    if (state.unconfirmedLaunches.has(item.profile)) return "Проверьте предыдущий запуск";
    if (!profile.enabled) return "Профиль отключён";
    if (profile.duplicate_targets) return "Адресаты повторяются";
    return stopping ? "Остановка…" : queue.paused ? "На паузе" : "";
  };
  const dryRun = Boolean(state.diagnostics?.state?.dry_run);
  $(".queue-help").textContent = state.modeChange ? "Перед запуском очереди обновите данные о режиме." : dryRun
    ? "Профили проверяются по очереди. Сообщения в TikTok не отправляются."
    : "Запуски нескольких профилей выполняются по очереди.";
  $(".queue-help").hidden = Boolean(current || entries.length || held.length || stopping || queue.error || queue.paused);
  const summary = [];
  if (queue.error) summary.push(queue.error);
  else if (stopping) summary.push("Остановка ещё не завершена.");
  else {
    if (queue.paused && state.diagnostics?.state?.settings_recovered_at) {
      summary.push("Прежние настройки не найдены. " + recoveryHint);
    } else if (queue.paused) summary.push("Отправка на паузе. Ожидающие профили сохранены.");
    else if (current) summary.push(`Сейчас: ${queueName(current)}.`);
    if (waitingCount) summary.push(`Ожидают запуска: ${waitingCount}.`);
    const loginCount = held.filter(item => !item.access_changed && !item.can_resume && profiles.has(item.profile)).length;
    const readyCount = held.filter(item => canResumeAfterLogin(item) && !heldReason(item)).length;
    const blockedCount = held.length - heldChanged - loginCount - readyCount;
    if (!profileItems && held.length) summary.push("Загрузка профилей…");
    if (changed) summary.push(`${changedAccessLabel}: ${changed}.`);
    if (loginCount) summary.push(`Ждут входа: ${loginCount}.`);
    if (readyCount) summary.push(`Можно продолжить: ${readyCount}.`);
    if (profileItems && blockedCount) summary.push(`Приостановлено: ${blockedCount}.`);
    if (!summary.length) summary.push("Нет ожидающих запусков");
  }
  const statusLine = $("#worker-queue-status");
  statusLine.classList.add("worker-queue-summary");
  statusLine.classList.toggle("error", Boolean(queue.error));
  setPlainText("#worker-queue-status", summary.join(" "));
  const focusedControl = document.activeElement?.closest(".queue-actions button");
  $("#worker-queue-clear").dataset.cancelToken = queue.cancel_token || "";
  $("#worker-queue-clear").hidden = Boolean(queue.error) || (!entries.length && !held.length);
  const launchBlocked = Boolean(state.modeChange || state.unconfirmedLaunches.size);
  $("#worker-queue-pause").hidden = Boolean(launchBlocked && queue.paused) || stopping || Boolean(queue.error) || (!entries.length && !held.length && !current && !queue.paused);
  $("#worker-queue-pause").textContent = queue.paused
    ? (state.diagnostics?.state?.dry_run ? "Снять паузу" : "Продолжить отправку") : "Пауза отправки";
  const resume = $("#worker-queue-resume");
  resume.hidden = !waitingCount || Boolean(launchBlocked || current || queue.paused || stopping || queue.error || !queue.resume_token);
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
    const reason = needsLogin || item.access_changed ? heldReason(item) : "";
    const status = reason || (item.can_resume ? "Можно продолжить" : "Нужен вход");
    const profileButton = profileLink(item, label);
    if (needsLogin || item.access_changed) {
      const stateLabel = document.createElement("span");
      stateLabel.className = "queue-job-status";
      stateLabel.classList.toggle("warn", Boolean(item.access_changed));
      stateLabel.textContent = status;
      profileButton.append(stateLabel);
    }
    if (!needsLogin) {
      const position = document.createElement("span");
      position.textContent = item.position + ". ";
      profileButton.prepend(position);
    }
    title.append(profileButton);
    const created = new Date(Number(item.created_at) * 1000);
    if (created.getTime() > 0) {
      const time = document.createElement("time");
      time.dateTime = created.toISOString();
      time.textContent = "В очереди с " + created.toLocaleString("ru-RU", {
        day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit"
      });
      title.append(time);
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
      } else {
        action.addEventListener("click", () => {
          if (!action.isConnected) return;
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
        await trackProfileAction("cancel_queue", item.profile, () => api("/api/worker-queue/cancel", {
          method: "POST", body: JSON.stringify({profile: item.profile, cancel_token: item.cancel_token})
        }));
      } catch (error) { toast(error.message); }
      await refresh().catch(error => toast(error.message));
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
        await api(path, {method: "POST", body: JSON.stringify(makePayload(button.dataset))});
        toast(message);
      } catch (error) {
        toast(error.message);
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
