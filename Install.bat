@echo off
setlocal EnableExtensions DisableDelayedExpansion
cd /d "%~dp0"
title TikTok Heart
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\windows\install.ps1"
if errorlevel 1 (
  echo.
  echo See logs\install.log
  pause
  exit /b 1
)
endlocal
