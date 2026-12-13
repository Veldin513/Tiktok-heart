@echo off
setlocal

for %%I in ("%~dp0..\..") do set "ROOT=%%~fI\"

cd /d "%ROOT%"
call "%~dp0python_env.bat"

if defined PYW (
  start "" "%PYW%" "%ROOT%app_shell\server.py" --open-browser
) else if defined PY (
  start "TikTok Heart" /min "%PY%" "%ROOT%app_shell\server.py" --open-browser
) else (
  echo Python executable was not found. Set YARA_PYTHON to a Python with project dependencies.
  pause
)

endlocal
exit /b 0
