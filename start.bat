@echo off
setlocal
set "ROOT=%~dp0"
cd /d "%ROOT%"
if not exist "%ROOT%.venv\Scripts\python.exe" (
    echo [NetPulse] Initializing .venv ...
    python -m venv .venv
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt
)
echo [NetPulse] Starting NetPulse on http://127.0.0.1:8765 ...
"%ROOT%.venv\Scripts\python.exe" "%ROOT%run.py"
pause
