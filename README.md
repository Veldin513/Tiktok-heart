# TikTok Heart

Приложение для Windows 10 и 11 x64 помогает поддерживать серии в TikTok. Можно выбрать профиль, настроить адресатов и сообщения, запускать отправку вручную или по расписанию. Управление через Telegram подключается отдельно.

**[Скачать последнюю версию](https://github.com/Veldin513/Tiktok-heart/releases/latest)** · [Инструкция](INSTALL.md) · [Что изменилось](CHANGELOG.md)

## Какой архив выбрать

| ZIP | Когда выбрать |
| --- | --- |
| **Windows x64** | При установке есть интернет. Установщик сам загрузит Python и Chromium. |
| **Offline x64** | Нужна установка без интернета. Python и Chromium уже внутри. |

Для работы с TikTok и Telegram интернет нужен в обоих случаях. При переходе с 2.4.0 или более ранней версии на 2.6.0 сохраните копию рабочей папки и [обновитесь из полного архива](INSTALL.md#ручная-установка-готовой-сборки-windows).

## Что открыть

1. Распакуйте весь ZIP в отдельную папку. Откройте **Install.bat** и дождитесь появления окна приложения.
2. Добавьте адресата, войдите в TikTok и [запустите проверку без отправки](INSTALL.md#первая-проверка-без-отправки). Режим проверки действует на все профили, включая задания по расписанию.
3. Для следующих запусков открывайте **start_app.vbs**. Если окно не открылось, [проверьте причину](INSTALL.md#если-что-то-не-получилось).

Закрытие окна оставляет фоновые задачи включёнными. Чтобы прервать работу до следующего запуска по расписанию, нажмите **Остановить всё**. Итог последней попытки смотрите в **Журнале**.

Храните профили, настройки и резервные копии в закрытом доступе. [Как защитить данные](INSTALL.md#защита-данных-на-компьютере)

## Карта исходников

| Путь | Что здесь |
| --- | --- |
| `app_shell/web/` | `app.js` запускает интерфейс, `home.js` отвечает за главную. Остальные экраны названы по разделам. |
| `app_shell/server.py` и `yara_app/desktop_commands.py` | Локальный API и команды окна |
| `src-tauri/` | Окно Windows |
| `yara_app/project_adapter.py` | Запуск, остановка, восстановление и общие настройки приложения |
| `yara_app/profile_management.py` | Профили, адресаты и сообщения |
| `yara_app/chrome_storage.py` | Перенос данных Chrome и очистка кэша |
| `yara_app/processes.py` и `yara_app/worker_queue.py` | Процессы Windows и очередь заданий |
| `yara_app/run_overview.py` и `yara_app/desktop_diagnostics.py` | Готовность профиля, история запусков и диагностика |
| `scripts/` | Сборка и восстановление. Запуск и расписание находятся в `scripts/windows/`. |
| `tests/` | Восемь групп проверок и общие функции в `tests/support/` |

## Tests

Выполните [настройку Python и Chromium](INSTALL.md#ручная-установка-и-сборка-для-разработчиков) в папке исходников. Затем установите зависимости для тестов командой `.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt`.

Для проверки журнала выполните `.\.venv\Scripts\python.exe -m pytest tests/journal -rs`. Вместо `journal` можно указать `browser`, `core`, `desktop`, `profile_data`, `telegram`, `windows` или `worker`. Полная проверка через `npm.cmd run check` включает создание и удаление временного задания Windows.

## English

[Download TikTok Heart for Windows x64](https://github.com/Veldin513/Tiktok-heart/releases/latest), extract the ZIP and open **Install.bat**. Choose **Offline** to install without downloading dependencies. Use **start_app.vbs** for later launches. [Installation guide in Russian](INSTALL.md)
