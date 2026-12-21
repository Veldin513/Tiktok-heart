@echo off
setlocal EnableExtensions DisableDelayedExpansion
cd /d "%~dp0..\.." || exit /b 1
call "%~dp0python_env.bat"
if not defined PY (
  echo Python is missing. Run Install.bat first.
  pause
  exit /b 1
)

set "YARA_BASE_DIR=%CD%"
"%PY%" -I -B "scripts\manual_tiktok_login.py" -- "%~1"
set "RESULT=%ERRORLEVEL%"
if not "%RESULT%"=="0" pause
exit /b %RESULT%
