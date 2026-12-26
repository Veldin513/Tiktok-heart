"use strict";

function renderTelegramControls(diag = state.diagnostics || {}) {
  const focused = document.activeElement?.closest('.telegram-panel :is(button,input,textarea,summary)');
  const running = Boolean(diag.telegram_bot?.running);
  const configured = running || Boolean(diag.telegram_ready);
  const issue = diag.telegram_bot?.issue;
  const status = issue?.title || (running ? 'Бот включён' : configured ? 'Бот выключен' : 'Не подключён');
  const home = $('#home-telegram');
  const toggle = $('#telegram-toggle');
  const form = $('#telegram-settings-form');
  const action = running ? 'stop_telegram' : 'start_telegram';
  const {telegramLoaded: loaded, telegramDirty: dirty, telegramBusy: busy} = state;
  const pending = !running && dirty;
  const unavailable = busy || !loaded;
  const startBusy = !running && busy;
  if (configured && !pending) {
    delete home.dataset.goView;
    home.dataset.action = action;
  } else {
    delete home.dataset.action;
    home.dataset.goView = 'services';
  }
  home.disabled = startBusy || home.hasAttribute('aria-busy');
  home.textContent = running ? 'Выключить' : pending ? 'К настройкам' : configured ? 'Включить' : 'Настроить';
  home.setAttribute('aria-label', home.textContent + ' Telegram');
  setPlainText('#home-bot-status', status);
  toggle.hidden = !configured;
  toggle.disabled = pending || startBusy || toggle.hasAttribute('aria-busy');
  toggle.dataset.action = action;
  toggle.textContent = running ? 'Выключить бота' : 'Включить бота';
  toggle.className = running ? 'btn secondary' : 'btn primary';
  setPlainText('#telegram-state', status);
  $('#telegram-state').className = issue ? 'badge warn' : running ? 'badge ok' : 'badge info';
  function placeHint(selector, header, inHeader) {
    const hint = $(selector);
    const target = $(inHeader ? header : '.telegram-footer');
    if (hint.parentElement === target) return;
    if (inHeader) target.append(hint);
    else target.prepend(hint);
  }
  placeHint('#telegram-guide', '.telegram-heading', configured || issue);
  setPlainText('#telegram-guide', pending
    ? 'Сохраните изменения перед включением бота.'
    : issue ? issue.detail || '' : running
    ? 'Кнопки в чате работают. Чтобы изменить настройки, выключите бота.'
    : configured ? 'Для команд из чата включите бота. Отчёты приходят и без него.'
    : 'Для работы бота оставьте компьютер включённым.');
  form.querySelector('fieldset').disabled = running || unavailable;
  const compact = running && loaded && !dirty;
  placeHint('#telegram-access-count', '#telegram-access summary', !configured || running || pending || !loaded);
  if (form.classList.contains('tool-list') !== compact) {
    form.classList.toggle('tool-list', compact);
    $('#telegram-access summary').hidden = !compact;
    $('#telegram-access').open = !compact;
  }
  const save = form.querySelector('[type=submit]');
  save.hidden = running;
  save.className = pending || !configured ? 'btn primary' : 'btn secondary';
  save.disabled = running || unavailable;
  $('#telegram-send-test').hidden = !configured;
  $('#telegram-send-test').disabled = unavailable || dirty;
  $('#telegram-reload').disabled = busy;
  // A background status change can disable the focused field or hide the disclosure.
  if (!busy && (focused?.hidden || focused?.matches(':disabled'))) {
    $(compact ? '#telegram-access summary' : '#telegram-state').focus();
  }
}

function applyTelegramSettings(data) {
  $('#telegram-admin').value = data.admin_name;
  $('#telegram-admin-ids').value = data.admin_chat_ids.join(', ');
  const admins = new Set(data.admin_chat_ids);
  const users = data.allowed_chat_ids.filter((id) => !admins.has(id));
  $('#telegram-ids').value = users.join(', ');
  setPlainText('#telegram-access-count', 'Администраторов ' + data.admin_chat_ids.length + ' · Пользователей ' + users.length);
  const token = $('#telegram-token');
  token.value = '';
  token.placeholder = data.token_configured ? 'Новый токен для замены' : 'Вставьте токен';
  token.required = !data.token_configured;
  $('#telegram-setup-help').textContent = data.token_configured
    ? 'Токен сохранён. Поле можно оставить пустым.'
    : 'Отправьте /newbot в BotFather.';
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
  const control = document.activeElement?.closest('.telegram-panel :is(button,input)');
  const anchor = control?.closest('.telegram-column .button-grid, #telegram-discover, .telegram-heading, .telegram-column input');
  if (anchor) anchor.after(status);
  else $('.telegram-footer').prepend(status);
  state.telegramBusy = true;
  renderTelegramControls();
  status.removeAttribute('data-draft');
  status.dataset.error = 'false';
  status.textContent = 'Подождите…';
  if (anchor) status.scrollIntoView({block: 'nearest'});
  try {
    status.textContent = await action();
  } catch (error) {
    status.dataset.error = 'true';
    status.textContent = error.message;
    $('#telegram-reload').hidden = false;
  } finally {
    state.telegramBusy = false;
    renderTelegramControls();
    // Let Chromium add a Tab stop only when the result actually overflows, even after returning here.
    const lostControl = control?.hidden || control?.matches(':disabled');
    if (lostControl) status.tabIndex = -1;
    else status.removeAttribute('tabindex');
    restoreServiceFocus(lostControl ? status : control, status);
    if (control?.id === 'telegram-discover' && document.activeElement === control) {
      $('#telegram-chat-choices:not(:empty)')?.scrollIntoView({block: 'nearest'});
    }
  }
}

function loadTelegramSettings(feedback = '') {
  return telegramTask(async () => {
    applyTelegramSettings(await api('/api/telegram/settings'));
    return feedback;
  });
}

function bindTelegramSettings() {
  const form = $('#telegram-settings-form');
  const choices = $('#telegram-chat-choices');
  const status = $('#telegram-settings-status');
  const token = $('#telegram-token');
  async function post(action, data = {}) {
    const timeoutMs = action === 'test' ? Math.max(20000, 10000 + state.telegramRecipientCount * 12000) : 20000;
    try {
      return await postJson('/api/telegram/' + action, data, {timeoutMs});
    } catch (error) {
      if (error instanceof ConnectionError && action === 'settings') {
        throw new Error('Сохранение не подтверждено. Черновик остался в форме. Проверьте сохранённые настройки перед повтором.');
      }
      if (error instanceof ConnectionError && action === 'test') {
        throw new Error('Нет ответа приложения. Перед повтором проверьте итог теста в журнале.');
      }
      throw error;
    }
  }
  const changed = () => {
    state.telegramDirty = true;
    $('#telegram-reload').hidden = false;
    if (!status.closest('.telegram-footer')) $('.telegram-footer').prepend(status);
    status.toggleAttribute('data-draft', true);
    status.dataset.error = 'false';
    setPlainText('#telegram-settings-status', 'Есть несохранённые изменения.');
    renderTelegramControls();
  };
  form.addEventListener('input', changed);
  token.addEventListener('input', () => choices.replaceChildren());
  $('#telegram-reload').addEventListener('click', async () => {
    if (!state.telegramDirty || await confirmAction({title: 'Загрузить сохранённые настройки?',
        message: 'Изменения в этой форме будут потеряны.', confirmLabel: 'Загрузить'})) {
      loadTelegramSettings('Сохранённые настройки загружены.');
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
      const result = await post('test', {revision});
      if (result.interrupted) {
        const stale = result.interrupted === 'settings_changed';
        if (stale) {
          // Старый список больше не подходит для подтверждения теста или сохранения.
          state.telegramLoaded = false;
          state.telegramRevision = null;
          state.telegramRecipientCount = 0;
        }
        status.dataset.error = 'true';
        $('#telegram-reload').hidden = !stale;
        const reason = stale ? 'Настройки изменились. Загрузите сохранённые настройки и проверьте список доступа.' : 'Проверьте связь с Telegram.';
        return `Доставка подтверждена для ${result.delivered_count} из ${result.total_count} чатов. ${reason} При повторе тест снова получат все.`;
      }
      return 'Тест доставлен в чаты Telegram: ' + result.delivered_count + '.';
    });
  });
  $('#telegram-discover').addEventListener('click', () => telegramTask(async () => {
    choices.replaceChildren();
    const chats = await post('chats', {token: token.value.trim()});
    const roles = [['#telegram-admin-ids', 'Администратор'], ['#telegram-ids', 'Пользователь']];
    chats.forEach((chat) => {
      const row = document.createElement('div');
      row.className = 'telegram-choice';
      const name = document.createElement('span');
      name.textContent = ['ID ' + chat.id, chat.name, chat.username && '@' + chat.username].filter(Boolean).join(' · ');
      row.setAttribute('role', 'group');
      row.setAttribute('aria-label', name.textContent);
      row.append(name);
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
          $(field).focus();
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
      if (!await syncSetup()) return 'Сохранено. Статус бота не обновлён. Нажмите «Обновить».';
      return 'Сохранено. Нажмите «Включить бота», затем «Начать» в чате.';
    });
  });
}
