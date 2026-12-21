@echo off
setlocal EnableExtensions DisableDelayedExpansion
cd /d "%~dp0..\.." || exit /b 1
call "%~dp0python_env.bat"
if defined PYW set "PY=%PYW%"
if not defined PY (
  echo Python is missing. Run Install.bat first.
  pause
  exit /b 1
)
start "TikTok Heart" /min "%PY%" "%CD%\app_shell\server.py" --open-browser
exit /b %ERRORLEVEL%
