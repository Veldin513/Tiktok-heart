"use strict";

function renderTelegramControls(diag = state.diagnostics || {}) {
  const running = Boolean(diag.telegram_bot?.running);
  const configured = running || Boolean(diag.telegram_ready);
  const issue = diag.telegram_bot?.issue;
  const status = issue?.title || (running ? 'Бот включён' : configured ? 'Бот выключен' : 'Не подключён');
  const home = $('#home-telegram');
  const toggle = $('#telegram-toggle');
  const form = $('#telegram-settings-form');
  const action = running ? 'stop_telegram' : 'start_telegram';
  const pending = !running && state.telegramDirty;
  if (configured && !pending) {
    delete home.dataset.goView;
    home.dataset.action = action;
  } else {
    delete home.dataset.action;
    home.dataset.goView = 'services';
  }
  home.disabled = (!running && state.telegramBusy) || home.hasAttribute('aria-busy');
  home.textContent = running ? 'Выключить' : pending ? 'К настройкам' : configured ? 'Включить' : 'Настроить';
  home.setAttribute('aria-label', home.textContent + ' Telegram');
  $('#home-bot-status').textContent = status;
  toggle.hidden = !configured;
  toggle.disabled = pending || (!running && state.telegramBusy) || toggle.hasAttribute('aria-busy');
  toggle.dataset.action = action;
  toggle.textContent = running ? 'Выключить бота' : 'Включить бота';
  toggle.className = running ? 'btn secondary' : 'btn primary';
  $('#telegram-state').textContent = status;
  $('#telegram-state').className = issue ? 'badge warn' : running ? 'badge ok' : 'badge info';
  $('#telegram-guide').textContent = pending
    ? 'Сохраните изменения или загрузите сохранённые настройки перед включением бота.'
    : issue ? issue.detail : running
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
  state.telegramRecipientCount = data.allowed_chat_ids.length;
  state.telegramLoaded = true;
  state.telegramDirty = false;
}

async function telegramTask(action) {
  if (state.telegramBusy) return;
  const status = $('#telegram-settings-status');
  const control = document.activeElement?.closest('.telegram-panel button');
  const anchor = control?.closest('.telegram-column .button-grid, #telegram-discover, .telegram-heading');
  if (anchor) anchor.after(status);
  else $('.telegram-footer').prepend(status);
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
    restoreServiceFocus(control, status);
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
    method: 'POST', body: JSON.stringify(data),
    timeoutMs: action === 'test' ? Math.max(20000, 10000 + state.telegramRecipientCount * 12000) : 20000,
  });
  const changed = () => {
    state.telegramDirty = true;
    $('#telegram-reload').hidden = false;
    if (!status.closest('.telegram-footer')) $('.telegram-footer').prepend(status);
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
    const revision = state.telegramRevision;
    const confirmed = await confirmAction({title: 'Отправить проверку всем?',
      message: `Все сохранённые получатели получат тестовое сообщение в Telegram. Чатов в списке: ${state.telegramRecipientCount}. TikTok не запустится.`,
      confirmLabel: 'Отправить тест', danger: false});
    if (confirmed && !state.telegramDirty) telegramTask(async () => {
      let result;
      try {
        result = await post('test', {revision});
      } catch (error) {
        if (error instanceof ConnectionError) {
          throw new Error('Нет ответа приложения. Перед повтором проверьте итог теста в журнале.');
        }
        throw error;
      }
      if (result.interrupted) {
        const changed = result.interrupted === 'settings_changed';
        status.dataset.error = 'true';
        $('#telegram-reload').hidden = !changed;
        const reason = changed ? 'Настройки изменились. Загрузите их заново.' : 'Проверьте связь с Telegram.';
        return `Доставка подтверждена для ${result.delivered_count} из ${result.total_count} чатов. ${reason} При повторе тест снова получат все.`;
      }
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
