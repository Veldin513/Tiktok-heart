@echo off
setlocal EnableExtensions DisableDelayedExpansion
cd /d "%~dp0" || exit /b 1

set "YARA_PROJECT_ROOT=%CD%"
set "YARA_BASE_DIR=%CD%"
if defined YARA_PYTHON if not exist "%YARA_PYTHON%" set "YARA_PYTHON="
if defined YARA_PYTHON if exist "%YARA_PYTHON%\" set "YARA_PYTHON="
if exist ".runtime\" (
  if not exist ".runtime\python.exe" goto :install
  ".runtime\python.exe" -I -B "scripts\check_runtime.py" >nul 2>nul
  if errorlevel 1 goto :install
  if not errorlevel 0 goto :install
  set "YARA_PYTHON=%CD%\.runtime\python.exe"
  set "PYTHONNOUSERSITE=1"
  set "PLAYWRIGHT_BROWSERS_PATH=%CD%\.playwright-browsers"
)
if not defined YARA_PYTHON if not exist ".venv\Scripts\python.exe" if exist ".\Install.bat" goto :install
call "%~dp0scripts\windows\python_env.bat"
if defined PY set "YARA_PYTHON=%PY%"
if exist "%~dp0TikTok Heart.exe" (
  start "" "%~dp0TikTok Heart.exe"
  goto :done
)

if exist "%~dp0src-tauri\target\release\yara-control.exe" (
  start "" "%~dp0src-tauri\target\release\yara-control.exe"
  goto :done
)

if exist "%~dp0src-tauri\target\debug\yara-control.exe" (
  start "" "%~dp0src-tauri\target\debug\yara-control.exe"
  goto :done
)

if exist "%~dp0release\yara-control.exe" (
  start "" "%~dp0release\yara-control.exe"
  goto :done
)

if exist "%~dp0node_modules\.bin\tauri.cmd" (
  call "%~dp0scripts\windows\start_yara_tauri.bat"
  goto :done
)

call "%~dp0scripts\windows\start_app_shell.bat"

:done
exit /b %errorlevel%

:install
if not exist ".\Install.bat" (
  echo Install.bat is missing. Extract the full TikTok Heart archive. 1>&2
  exit /b 1
)
call ".\Install.bat"
exit /b %errorlevel%
