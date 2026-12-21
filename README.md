# TikTok Heart

**[Скачать TikTok Heart для Windows 10/11 x64](https://github.com/Veldin513/Tiktok-heart/releases/latest)**

Выберите **Windows**, если на компьютере есть интернет для установки. В **Offline** уже входят Python и Chromium. При переходе с 2.3.0 или 2.3.1 используйте [обновление из полного архива](INSTALL.md#ручная-установка-готовой-сборки-windows).

Распакуйте ZIP и откройте **Install.bat**. При следующем запуске используйте **start_app.vbs**. [Подробная инструкция](INSTALL.md).

**Setup guide: [INSTALL.md](INSTALL.md).**

TikTok Heart is a Windows desktop control app for a local TikTok worker. It keeps a Chromium session, runs scheduled message checks, shows diagnostics, manages profiles/messages, and can be controlled through an optional Telegram bot.

> This repository contains application code only. Real cookies, browser sessions, Telegram tokens, local state, logs, backups, and release binaries are intentionally ignored by Git.

## English

### Features

- Local Tauri desktop shell with a clean web UI.
- Chromium profile management for the worker session.
- Import TikTok authorization from an existing Google Chrome profile.
- Per-profile targets, message pool, cooldowns, and streak state.
- Personal message lists in desktop and Telegram, with an explicit shared-list fallback. A one-off profile selection leaves the scheduled profile unchanged.
- Delivery results distinguish TikTok confirmation, failure, and uncertainty; Telegram notification delivery is recorded separately.
- Worker controls: start, stop, restart, pause, reset flags, self-test.
- Windows Task Scheduler integration for startup and 12-hour runs.
- Optional Telegram control bot.
- Persistent queue for profile runs: one profile at a time, duplicate requests combined, scoped cancellation in Telegram and desktop controls. No periodic queue polling.
- Automatic machine-bound encryption of session data and managed login backups. Older user-scoped installations retain a recovery path. See [SECURITY.md](SECURITY.md).
- Authorization backups for the selected profile.
- Public-safe source backups that exclude private runtime data.
- Diagnostics, logs, launch readiness checks, and maintenance tools.

### 2.2 Highlights

- The home screen separates a one-off run from the scheduled profile. A quick skip releases the run controls even with automatic refresh disabled.
- Diagnostics lists blockers first and shows the selected profile's history. Ctrl+8 opens the journal in advanced mode. Ctrl+L focuses journal search. Ctrl+R and F5 refresh the current view without starting a worker.

- Scheduled runs verify the worker script and process creation time; reused Windows PIDs no longer block a run.
- Worker locks recover after reboot, and completed workers clear their saved PID.
- The silent Windows launcher correctly passes startup and self-test switches to PowerShell.
- Authorization backup restore, worker lifecycle history, and lightweight live status are included.
- Existing local profiles, authorization, and schedule settings are preserved during an update.

See [CHANGELOG.md](CHANGELOG.md) for release details.

### Project Layout

```text
Source and tests
app_shell/          Local web UI and HTTP API used by the desktop shell
docs/               Readiness plan and verification notes
scripts/            Build, recovery and verification tools
scripts/windows/    Windows helper scripts for startup, scheduling, Chrome import
src-tauri/          Tauri desktop wrapper
tests/              Python test suite
yara_app/           Python runtime, worker adapter, diagnostics, Telegram control

Local data and builds
backups/            Local private backups, ignored
control/            Local runtime config, ignored except example files
logs/               Runtime logs, ignored
profiles/           Local browser/session data, ignored
release/            Local build output, ignored
```

### Requirements

Windows 10/11, Python 3.12+, Playwright Chromium, and Google Chrome for session transfer. Building the Tauri shell also requires Node.js LTS, Rust MSVC, C++ Build Tools, Windows SDK, and WebView2.

Extract the entire ZIP and double-click **Install.bat**. The first run downloads a local Python runtime, pinned packages and Chromium. The Windows package opens the native window. A source checkout opens the same interface in a browser. Building the native shell is optional. See [INSTALL.md](INSTALL.md).

### First Run

Start the desktop app:

```powershell
.\start_app.bat
```

Silent launcher:

```powershell
wscript.exe .\start_app.vbs
```

Fallback web shell:

```powershell
scripts\windows\start_app_shell.bat
```

The Tauri window uses a local backend, usually `http://127.0.0.1:5874/`. For daily use, double-click `start_app.vbs` to open the app without a console.

Closing the desktop window leaves the current run, queue and manually enabled Telegram bot running. Reopening the window does not send anything. **Stop all** cancels pending requests and stops the current run and bot. It keeps the Windows schedule and any existing pause.

When upgrading an older checkout, rebuild the desktop executable as described in [INSTALL.md](INSTALL.md#73-выполните-сборку). An old executable can still stop background work when you close the window.

### Configuration

`.env.example` lists supported environment variables. Set them in the process environment; the app does not automatically load a `.env` file.

Important variables:

- `TG_TOKEN` - Telegram bot token.
- `TG_CHAT_IDS` - chat IDs for notifications.
- `TIKTOK_DEFAULT_PROFILE` - default local profile name.
- `TIKTOK_BOT_PROFILE` - profile used by helper scripts.

The app can also read Telegram settings from `control/telegram_bot_v2.json`. That file is local-only and must never be committed.

Telegram setup is available in **Advanced mode → Management**: open BotFather, check a token, find your chat ID after `/start`, select allowed users, and save or edit settings. Stop the bot before editing, then start it again. See [the step-by-step setup](INSTALL.md#14-создайте-telegram-бота--по-желанию).

Administrators can manage all profiles. Approved users get personal profiles with their Telegram nickname and ID, and can configure their own recipient, streak, login and worker. Worker reports use a one-shot Telegram connection; the interactive bot only needs to stay running while you use its buttons.

Telegram has button-based user and role management with confirmation, profile setup instructions, Cancel and Home buttons. Enable interactive controls in the desktop app, then send `/start` to open the current menu. For manual login, choose the separate Chrome window on the computer running the app. Automatic reports still arrive when interactive controls are off.

### Browser Authorization

Use the Browser tab to:

- choose the active worker profile;
- import a TikTok session from Google Chrome;
- open the Chromium profile folder;
- compact profile storage;
- create or delete authorization backups for the selected profile.

Use **Browser → QR code** or **Username and password**. Scan the QR in TikTok on your phone, or enter your username/email and password. If TikTok requests a confirmation code, enter it in the next field. The same steps are available in your Telegram profile. Passwords and codes are kept only in memory. A visible Chrome login remains available for checks that require your direct interaction.

Authorization backup archives may contain cookies, browser session files, Telegram config, targets, and local state. Keep them private.

### Scheduler

Use the app scheduler controls or the scripts in `scripts/windows/`:

```powershell
scripts\windows\register_worker_schedule.bat
scripts\windows\unregister_worker_schedule.bat
```

The intended schedule is Windows sign-in plus every 12 hours. The sign-in task waits two minutes for the desktop session to become available.

The next repeat is aligned once with the actual send cooldown, including manual runs. There is no frequent background queue polling. If an older task cannot be saved because of access permissions, register it once as administrator as described in [INSTALL.md](INSTALL.md#11-включите-расписание--по-желанию).

After updating an existing installation, the scheduled tasks continue using the scripts in this project folder. Replace the source files in place; keep your local `control/` and `profiles/` folders. If you move the project, register the schedule again so its paths are updated.

### Tests

Run development checks from the source checkout. The Windows ZIP includes the runtime and recovery scripts. Build, test and source-scanning tools stay in the repository.

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest
.\.venv\Scripts\python.exe -m ruff check .
npm.cmd run check:js
```

### Build

```powershell
$env:YARA_PYTHON = (Resolve-Path ".\.venv\Scripts\python.exe").Path
npm.cmd ci
npm.cmd run build -- --no-bundle
```

Build output is created under `src-tauri/target/release/`. Local release copies can be stored under `release/`; that folder is ignored by Git.

### Privacy And Security

Never commit:

- `control/*.json`
- `.env` or `.env.*`
- `profiles/`
- `logs/`
- `backups/`
- `release/`
- `node_modules/`
- `src-tauri/target/`
- browser files such as `Cookies`, `Login Data`, `Local Storage`, `IndexedDB`

Before publishing from a Git checkout:

```powershell
.\.venv\Scripts\python.exe scripts\security_scan.py
git status --ignored
```

If a token was ever pushed to GitHub, rotate it and rewrite Git history or recreate the repository.

### Troubleshooting

- App does not open: check [INSTALL.md](INSTALL.md#13-если-что-то-не-получилось), then try `.\start_app.bat` and the fallback web shell.
- Browser authorization is missing: open Browser, sign in through the separate Chrome window, close it, and verify login.
- Telegram control is not ready: verify local `control/telegram_bot_v2.json`.
- Worker opens too often: check scheduler status and worker logs.
- UI data looks stale: use Refresh or check whether auto-refresh is enabled.
- Profile folder is too large: compact the browser profile and prune old backups.
- Short freezes in the UI: check `logs/app_shell_perf.log` for slow local API calls.

## Русский

TikTok Heart помогает поддерживать серии в TikTok. Приложение для Windows хранит профили на компьютере, показывает результаты отправок и запускает задания по расписанию. Управление через Telegram можно включить отдельно.

### С чего начать

1. Распакуйте архив и откройте `Install.bat`. При следующем запуске используйте `start_app.vbs`.
2. В разделе **«Профили и очередь»** выберите профиль. Добавьте адресата по имени из списка чатов и ссылке на профиль TikTok или по @username.
3. Нажмите **«Войти в TikTok»**. Убедитесь, что выбран нужный профиль. При необходимости откройте отдельное окно Chrome и после входа подтвердите его в приложении.
4. В **«Сообщениях»** выберите общий набор или свой профиль. Для пробного запуска включите **«Проверка без отправки»** на главной. Этот режим действует для всех профилей, включая запуски по расписанию.
5. Нажмите **«Запустить проверку»**. В разделе **«Журнал» → «Запуски»** проверьте результат и время. [Подробная инструкция](INSTALL.md).

### Возможности

- Локальное desktop-приложение на Tauri.
- Управление Chromium-профилем worker.
- Импорт авторизации TikTok из Google Chrome.
- Профили, адресаты, пул сообщений, cooldown и streak-состояние.
- Очередь запусков профилей с сохранением и отменой ожидания в приложении и Telegram. Если перед запуском нужен вход, заявка сохраняется отдельно и не задерживает другие профили. После входа её можно продолжить кнопкой запуска. Следующий профиль запускается после завершения предыдущего, без частых фоновых проверок.
- Автоматическое шифрование данных входа на этом ПК. Перед переносом на другой компьютер прочитайте [об ограничениях и восстановлении](SECURITY.md).
- Управление worker: запуск, остановка, перезапуск, пауза, сброс флагов, self-test.
- Автозапуск Windows и запуск каждые 12 часов через Task Scheduler.
- Опциональный Telegram-бот для управления.
- Backup авторизации выбранного профиля.
- Backup исходников без приватных runtime-данных.
- Диагностика, логи, готовность к запуску и обслуживание.

### Что нового в 2.3

- На главной видны последние запуски выбранного профиля и паузы у адресатов. Время окончания паузы может отличаться от времени автозапуска.
- «Журнал» открывается на ленте последних событий. Раскройте запуск, чтобы увидеть получателей и этапы. «Запуски» позволяют искать по дате, адресату и результату. В «Событиях» доступны сводка, технические строки и другие источники.
- В «Профилях и очереди» появились поиск по профилям, состояние входа и переход из очереди к адресатам. Диагностика сравнивает проверки одного профиля и подсказывает, что делать.
- В разделе «Управление» можно вручную [проверить обновления и вернуться к предыдущей версии](INSTALL.md#12-как-обновить-приложение).

### Что нового в 2.2

- На главной разовый запуск отделён от расписания. После быстрого пропуска кнопка запуска снова доступна даже при выключенном автообновлении.
- Диагностика показывает препятствия для запуска и историю выбранного профиля. Ctrl+8 открывает журнал в расширенном режиме, Ctrl+L переводит курсор в поиск по журналу. Ctrl+R и F5 обновляют данные без запуска отправки. [Как найти записи о запуске](INSTALL.md#как-найти-записи-о-запуске).

- Запуск по расписанию проверяет скрипт и время создания процесса: повторно выданный Windows номер процесса больше не блокирует работу.
- Блокировки worker восстанавливаются после перезагрузки, а завершённый worker очищает свой сохранённый PID.
- Тихий Windows-запуск правильно передаёт параметры автозапуска и самопроверки в PowerShell.
- Добавлены восстановление backup авторизации, история этапов worker и облегчённое обновление статуса.
- При обновлении сохраняются локальные профили, авторизация и параметры расписания.

Подробности версии: [CHANGELOG.md](CHANGELOG.md).

### Структура проекта

```text
Исходники и тесты
app_shell/          Локальный web UI и HTTP API
docs/               План готовности и результаты проверок
scripts/            Сборка, восстановление и проверки
scripts/windows/    Windows-скрипты запуска, расписания и импорта Chrome
src-tauri/          Desktop-обертка Tauri
tests/              Тесты
yara_app/           Python runtime, worker, диагностика, Telegram control

Локальные данные и сборки
backups/            Приватные backup, игнорируются
control/            Локальные настройки, в Git только example-файлы
logs/               Логи, игнорируются
profiles/           Локальные browser/session данные, игнорируются
release/            Локальные сборки, игнорируются
```

### Установка зависимостей

Для работы нужны Windows 10/11, Python 3.12+ и отдельный Chromium от Playwright. Google Chrome используется для переноса входа. Для сборки окна Tauri нужны Node.js LTS, Rust MSVC, C++ Build Tools, Windows SDK и WebView2.

**[Установка с нуля](INSTALL.md)**. Install.bat скачивает компоненты в папку приложения. В готовом архиве Windows уже есть отдельное окно. В исходниках с GitHub доступен запуск в браузере без сборки.

### Запуск

Обычный запуск:

```powershell
.\start_app.bat
```

Запуск без окна консоли:

```powershell
wscript.exe .\start_app.vbs
```

Fallback web-оболочка:

```powershell
scripts\windows\start_app_shell.bat
```

Окно Tauri работает через локальный backend, обычно `http://127.0.0.1:5874/`. Для ежедневного запуска без cmd дважды щёлкните `start_app.vbs`. Команды в содержимое этого файла вставлять не нужно.

**Крестик** закрывает окно управления. Текущая отправка, очередь и включённый бот Telegram продолжат работу. Открытие ярлыка само по себе ничего не отправляет.

**Остановить всё** отменяет ожидание, останавливает текущую отправку и выключает бота. Расписание и установленная ранее пауза сохраняются. Если что-то не остановилось, на главной появится предупреждение.

При обновлении старой копии [пересоберите окно по инструкции](INSTALL.md#73-выполните-сборку). Старый файл `yara-control.exe` может останавливать фоновую работу при закрытии окна.

### Настройка

Файл `.env.example` перечисляет поддерживаемые переменные окружения. Автоматической загрузки `.env` нет: задайте переменные в окружении процесса или используйте локальные настройки приложения.

Основные переменные:

- `TG_TOKEN` - токен Telegram-бота.
- `TG_CHAT_IDS` - chat ID для уведомлений.
- `TIKTOK_DEFAULT_PROFILE` - профиль по умолчанию.
- `TIKTOK_BOT_PROFILE` - профиль для helper-скриптов.

Telegram можно также настроить через `control/telegram_bot_v2.json`. Это локальный файл, его нельзя коммитить.

Откройте **Настроить Telegram** на главной или **Управление → Telegram** в любом режиме. Подключите бота, выберите, кому дать доступ, и нажмите **Сохранить Telegram**. [Пошаговая инструкция](INSTALL.md#14-создайте-telegram-бота--по-желанию).

Для управления из чата нажмите **Включить бота** и отправьте ему `/start`. Если у пользователя один профиль, он сразу увидит адресатов, текст, историю и доступные действия. Администратор видит все профили и раздел **Пользователи и права**. Для получения отчётов держать бота управления включённым не нужно.

### Авторизация браузера

Во вкладке "Браузер" можно:

- выбрать профиль worker;
- импортировать TikTok-авторизацию из Google Chrome;
- открыть папку Chromium-профиля;
- сжать профиль;
- создать или удалить backup авторизации выбранного профиля.

Откройте **Браузер** → **По QR-коду** или **По логину и паролю**. Отсканируйте QR в TikTok на телефоне либо введите логин/почту и пароль. Если понадобится код подтверждения, появится поле для него. Эти же способы доступны в Telegram: **Мой профиль → Войти**. Пароль и код в файлы не записываются. Для ручной проверки в блоке **В отдельном окне Chrome** нажмите **Открыть TikTok**. После входа закройте это окно и нажмите **Я вошёл — проверить**. [Пошаговая инструкция](INSTALL.md).

Backup авторизации может содержать cookies, browser session, Telegram config, адресатов и локальное состояние. Его нельзя публиковать.

### Расписание

Расписание можно включать из приложения или через скрипты:

```powershell
scripts\windows\register_worker_schedule.bat
scripts\windows\unregister_worker_schedule.bat
```

Основной режим: запуск после входа в Windows и далее каждые 12 часов. Задача входа ждёт две минуты, чтобы рабочий стол успел загрузиться.

Время следующего повтора один раз согласуется с фактической отправкой, включая ручные запуски. Частых фоновых проверок очереди нет. Если старые задачи не сохраняются из-за прав доступа, один раз перерегистрируй их от имени администратора по [инструкции установки](INSTALL.md#11-включите-расписание--по-желанию).

При обновлении на месте задачи продолжают использовать скрипты из этой папки. Замени исходники, сохранив локальные папки `control/` и `profiles/`. Если переносишь проект в другую папку, зарегистрируй расписание заново для обновления путей.

### Проверки

Проверки выполняйте из папки с исходниками. ZIP для Windows содержит скрипты запуска и восстановления. Инструменты сборки, тестирования и проверки исходников остаются в репозитории.

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest
.\.venv\Scripts\python.exe -m ruff check .
npm.cmd run check:js
```

### Сборка

```powershell
$env:YARA_PYTHON = (Resolve-Path ".\.venv\Scripts\python.exe").Path
npm.cmd ci
npm.cmd run build -- --no-bundle
```

Результат сборки появляется в `src-tauri/target/release/`. Локальную папку `release/` можно использовать для копий артефактов, она игнорируется Git.

### Приватность и безопасность

Нельзя коммитить:

- `control/*.json`
- `.env` и `.env.*`
- `profiles/`
- `logs/`
- `backups/`
- `release/`
- `node_modules/`
- `src-tauri/target/`
- browser-файлы `Cookies`, `Login Data`, `Local Storage`, `IndexedDB`

Перед публикацией из локального репозитория Git выполните проверки.

```powershell
.\.venv\Scripts\python.exe scripts\security_scan.py
git status --ignored
```

Если токен уже попадал в GitHub, его нужно перевыпустить и переписать историю Git или пересоздать репозиторий.

### Частые проблемы

Если на главной написано «Настройки запуска сброшены», приложение приостановило работу после потери настроек. [Проверьте профиль расписания и режим перед снятием паузы](INSTALL.md#13-если-что-то-не-получилось).

- Приложение не открывается: проверь [раздел решения проблем](INSTALL.md#13-если-что-то-не-получилось), затем попробуй `.\start_app.bat` и диагностическую web-оболочку.
- Слетела авторизация: во вкладке «Браузер» открой отдельный Chrome, войди вручную, закрой окно и проверь вход.
- Telegram не готов: проверь локальный `control/telegram_bot_v2.json`.
- Worker запускается лишний раз: проверь расписание и worker logs.
- Информация в UI не обновляется: нажми Refresh или проверь автообновление.
- Профиль слишком большой: сожми Chromium-профиль и удали старые backup.
- Короткие фризы в интерфейсе: проверь `logs/app_shell_perf.log`, там пишутся медленные локальные API-запросы.
