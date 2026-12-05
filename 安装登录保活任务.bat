@echo off
setlocal
cd /d "%~dp0"

set "TASK=Ticket12306LoginKeepalive"
set "PYTHONW=%~dp0.venv\Scripts\pythonw.exe"
set "SCRIPT=%~dp0login_keepalive.py"

if not exist "%PYTHONW%" (
    echo Missing Python runtime: %PYTHONW%
    echo Install the project virtual environment first.
    exit /b 1
)
if not exist "%SCRIPT%" (
    echo Missing keepalive script: %SCRIPT%
    exit /b 1
)

echo Registering the current user's 12306 login keepalive task...
echo Schedule: every 30 minutes. It never opens a login window or submits orders.
schtasks.exe /Create /TN "%TASK%" /SC MINUTE /MO 30 /TR "\"%PYTHONW%\" \"%SCRIPT%\" --quiet" /F
if errorlevel 1 (
    echo Failed to register the scheduled task.
    exit /b 1
)

schtasks.exe /Run /TN "%TASK%"
if errorlevel 1 (
    echo The task is registered, but the first manual run failed. It will still run on schedule.
) else (
    echo Registered and started one keepalive run.
)

echo.
schtasks.exe /Query /TN "%TASK%" /FO LIST | findstr /C:"TaskName" /C:"Next Run Time" /C:"Status"
echo.
echo To remove it later, run uninstall-login-keepalive.bat.
endlocal
