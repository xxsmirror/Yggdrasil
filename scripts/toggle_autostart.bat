@echo off
chcp 65001 >nul
setlocal
REM Toggles Yggdrasil shortcut in the Startup folder pointing to:
REM pythonw.exe -m yggdrasil ui --no-browser (workdir = repo root).
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0ui_background.ps1" -Action toggle-autostart %*
set "RC=%errorlevel%"
pause
exit /b %RC%
