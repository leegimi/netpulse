@echo off
setlocal
for /f "tokens=5" %%a in ('netstat -ano ^| findstr ":8765 " ^| findstr "LISTENING"') do (
    echo [NetPulse] Stopping PID %%a ...
    taskkill /F /PID %%a >nul 2>&1
)
echo [NetPulse] Background server stopped.
timeout /t 2 >nul
