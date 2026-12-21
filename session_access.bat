@echo off
setlocal
cd /d "%~dp0" || exit /b 1
call "%~dp0scripts\windows\python_env.bat"
if not defined PY (
    echo Run Install.bat first.
    pause
    exit /b 1
)
"%PY%" -B "%~dp0scripts\session_access.py"
set "result=%errorlevel%"
pause
exit /b %result%
