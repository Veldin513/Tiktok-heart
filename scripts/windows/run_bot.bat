@echo off
setlocal EnableExtensions DisableDelayedExpansion
cscript.exe //B //Nologo "%~dp0start_worker.vbs" %*
exit /b %ERRORLEVEL%
