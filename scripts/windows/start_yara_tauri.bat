@echo off
setlocal EnableExtensions DisableDelayedExpansion
cd /d "%~dp0..\.." || exit /b 1
if exist "src-tauri\target\release\yara-control.exe" (
  start "" "src-tauri\target\release\yara-control.exe"
  exit /b
)
if exist "src-tauri\target\debug\yara-control.exe" (
  start "" "src-tauri\target\debug\yara-control.exe"
  exit /b
)

if not exist "node_modules\.bin\tauri.cmd" goto browser
if not defined CARGO_HOME set "CARGO_HOME=%USERPROFILE%\.cargo"
set "PATH=%PATH%;%ProgramFiles%\Git\cmd;%CARGO_HOME%\bin;%ProgramFiles%\nodejs;%LOCALAPPDATA%\Microsoft\WinGet\Links"
where.exe /q node.exe || goto browser
where.exe /q cargo.exe || goto browser
call "node_modules\.bin\tauri.cmd" dev
exit /b %ERRORLEVEL%

:browser
call "scripts\windows\start_app_shell.bat"
exit /b %ERRORLEVEL%
