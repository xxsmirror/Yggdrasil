@echo off
chcp 65001 >nul
setlocal
REM Double-click launcher: checks http://127.0.0.1:8765/api/health first.
REM If not running, starts Conda pythonw.exe -m yggdrasil ui --no-browser silently
REM (logs -> .ygg_data/logs/ui.log), waits for readiness and opens the browser.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0ui_background.ps1" -Action start %*
set "RC=%errorlevel%"
if %RC% neq 0 pause
exit /b %RC%
