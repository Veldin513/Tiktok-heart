@echo off
setlocal EnableExtensions DisableDelayedExpansion
cd /d "%~dp0"

set "YARA_PROJECT_ROOT=%~dp0"
if not defined YARA_PYTHON if not exist ".runtime\heart-ready" if not exist ".venv\Scripts\python.exe" if exist "Install.bat" (
  call Install.bat
  exit /b
)
call "%~dp0scripts\windows\python_env.bat"
if defined PY set "YARA_PYTHON=%PY%"
if exist "%~dp0scripts\windows\activate_existing_app.ps1" (
  powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\windows\activate_existing_app.ps1" >nul 2>nul
  if not errorlevel 1 goto :done
)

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
endlocal
exit /b 0
