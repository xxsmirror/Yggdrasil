@echo off
chcp 65001 >nul
setlocal
REM One-click stop: prefers POST http://127.0.0.1:8765/api/system/shutdown,
REM falls back to .ygg_data/ui.pid (verified Yggdrasil pythonw process only).
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0ui_background.ps1" -Action stop %*
set "RC=%errorlevel%"
if %RC% neq 0 pause
exit /b %RC%
