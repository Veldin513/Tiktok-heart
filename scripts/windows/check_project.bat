@echo off
setlocal EnableExtensions DisableDelayedExpansion
cd /d "%~dp0..\.." || exit /b 1

set "MODE=%~1"
if /i "%MODE%"=="js" goto :js
if exist ".venv\Scripts\python.exe" (
  set "PY=%CD%\.venv\Scripts\python.exe"
) else (
  call "%~dp0python_env.bat"
)
if not defined PY (
  echo Python executable was not found. Set YARA_PYTHON to a Python with project dependencies.
  exit /b 1
)

if /i "%MODE%"=="lint" goto :lint
if /i "%MODE%"=="test" goto :test
if defined MODE (
  echo Supported checks: lint, test, js.
  exit /b 2
)

call :lint || exit /b 1
call :test || exit /b 1
call :js || exit /b 1
exit /b 0

:lint
"%PY%" -m ruff check .
exit /b %ERRORLEVEL%

:test
"%PY%" -m pytest
exit /b %ERRORLEVEL%

:js
for %%F in (app_shell\web\*.js) do (
  node --check "%%F" || exit /b 1
)
exit /b 0
