@echo off
setlocal EnableExtensions DisableDelayedExpansion
cd /d "%~dp0..\.." || exit /b 1
if not exist control mkdir control
call "%~dp0python_env.bat"
if defined PYW set "PY=%PYW%"
if not defined PY (
  where.exe /q pythonw.exe || (
    echo Python is missing. Run Install.bat first.
    pause
    exit /b 1
  )
  set "PY=pythonw.exe"
)
set "YARA_BASE_DIR=%CD%"
start "telegram-bot-v2" /min "%PY%" -m yara_app.telegram_control_bot
exit /b %ERRORLEVEL%
