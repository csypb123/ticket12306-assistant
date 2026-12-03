@echo off
title 12306 Console Launcher
cd /d "%~dp0"

rem Check if server is already running
powershell -NoProfile -Command "try { (Invoke-WebRequest -Uri 'http://127.0.0.1:7100/api/status' -TimeoutSec 2 -UseBasicParsing) | Out-Null; exit 0 } catch { exit 1 }"
if %errorlevel%==0 (
    start "" "http://localhost:7100"
    exit
)

rem Start server minimized. Close that window to stop the server.
start "12306-server" /min cmd /c ".venv\Scripts\python.exe server.py"

rem Wait for server ready, up to 30 seconds
powershell -NoProfile -Command "for ($i=0; $i -lt 30; $i++) { try { (Invoke-WebRequest -Uri 'http://127.0.0.1:7100/api/status' -TimeoutSec 2 -UseBasicParsing) | Out-Null; exit 0 } catch { Start-Sleep -Seconds 1 } }; exit 1"
start "" "http://localhost:7100"
