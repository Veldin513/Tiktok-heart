@echo off
setlocal EnableExtensions DisableDelayedExpansion
start "" wscript.exe //B //Nologo "%~dp0start_worker.vbs" %*
