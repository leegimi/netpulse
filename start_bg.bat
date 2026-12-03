@echo off
setlocal
set "ROOT=%~dp0"
cd /d "%ROOT%"
if not exist "%ROOT%.venv\Scripts\pythonw.exe" (
    echo [NetPulse] Missing .venv. Please run start.bat first.
    pause
    exit /b 1
)
netstat -ano | findstr ":8765 " | findstr "LISTENING" >nul
if %errorlevel%==0 (
    start "" "http://127.0.0.1:8765"
    exit /b 0
)
start "" /D "%ROOT%" "%ROOT%.venv\Scripts\pythonw.exe" "%ROOT%run.py"
exit /b 0
