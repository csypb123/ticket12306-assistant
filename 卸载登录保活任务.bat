@echo off
setlocal
set "TASK=Ticket12306LoginKeepalive"

schtasks.exe /Query /TN "%TASK%" >nul 2>&1
if errorlevel 1 (
    echo Scheduled task %TASK% was not found.
    exit /b 0
)

schtasks.exe /End /TN "%TASK%" >nul 2>&1
schtasks.exe /Delete /TN "%TASK%" /F
if errorlevel 1 (
    echo Failed to remove the scheduled task.
    exit /b 1
)

echo Removed %TASK%. The local login state file was not deleted.
endlocal
