@echo off
REM Start Bonsai on Windows. First run creates the virtual environment.
REM Usage: run_bonsai.bat            (uses bonsai.toml next to this file)
REM        run_bonsai.bat --port 8080
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo Creating virtual environment...
    py -3.12 -m venv .venv 2>nul || python -m venv .venv
    if errorlevel 1 (
        echo Python 3.11+ is required. Install it from python.org and re-run.
        pause
        exit /b 1
    )
    ".venv\Scripts\python.exe" -m pip install --upgrade pip
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt
)

:loop
".venv\Scripts\python.exe" -m bonsai %*
echo Bonsai exited (code %errorlevel%). Restarting in 10 seconds - close this window to stop.
timeout /t 10 /nobreak >nul
goto loop
