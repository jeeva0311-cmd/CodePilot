@echo off
setlocal EnableDelayedExpansion

title CodePilot Agent

echo.
echo  =========================================
echo   CodePilot Agent - AI Coding Agent
echo  =========================================
echo.

:: ── Check Python ─────────────────────────────────────────────────────────────
python --version >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python not found. Install Python 3.11+ from https://python.org
    pause & exit /b 1
)
for /f "tokens=2" %%v in ('python --version 2^>^&1') do set PY_VER=%%v
echo [OK] Python %PY_VER%

:: ── Set working directory ─────────────────────────────────────────────────────
cd /d "%~dp0"

:: ── Ensure .env exists ────────────────────────────────────────────────────────
if not exist ".env" (
    echo [INFO] Creating .env from template...
    copy ".env.example" ".env" >nul 2>&1
    echo.
    echo  !! ACTION REQUIRED: Open .env and set OPENAI_API_KEY !!
    echo.
)

:: ── Install dependencies (if needed) ─────────────────────────────────────────
python -c "import fastapi, uvicorn, sqlalchemy, openai, dotenv" >nul 2>&1
if errorlevel 1 (
    echo [INFO] Installing dependencies...
    pip install -r requirements.txt --quiet
)
echo [OK] Dependencies satisfied.

:: ── Determine the port to use ─────────────────────────────────────────────────
:: Read PORT from .env if set, otherwise default to 8000
set APP_PORT=8000
for /f "tokens=1,2 delims==" %%a in (.env) do (
    if "%%a"=="PORT" set APP_PORT=%%b
)

:: Strip whitespace from port value
set APP_PORT=!APP_PORT: =!

:: Check if the port is already listening (server already running)
netstat -ano 2>nul | findstr /C:"127.0.0.1:!APP_PORT! " | findstr "LISTENING" >nul 2>&1
if not errorlevel 1 (
    echo [INFO] Port !APP_PORT! is already in use.
    echo.
    echo  Options:
    echo    1. The server is already running -- open http://127.0.0.1:!APP_PORT! in your browser.
    echo    2. To restart, close the other instance first, then run this script again.
    echo    3. To use a different port, set PORT=XXXX in your .env file.
    echo.
    echo  Opening http://127.0.0.1:!APP_PORT! ...
    start "" "http://127.0.0.1:!APP_PORT!"
    pause
    exit /b 0
)

:: Try preferred port; if that fails (WinError 10013), scan for a free one
set FINAL_PORT=!APP_PORT!
set FOUND=0

:: Quick socket test via Python to confirm port is actually bindable
python -c "import socket; s=socket.socket(); s.bind(('127.0.0.1',%APP_PORT%)); s.close(); print('OK')" >nul 2>&1
if not errorlevel 1 (
    set FOUND=1
) else (
    echo [WARN] Port !APP_PORT! cannot be bound (WinError 10013 or already in use).
    echo [INFO] Scanning for a free port...
    
    :: Scan ports 8001-8050 for a bindable one
    for /L %%p in (8001,1,8050) do (
        if !FOUND!==0 (
            python -c "import socket; s=socket.socket(); s.bind(('127.0.0.1',%%p)); s.close(); print('OK')" >nul 2>&1
            if not errorlevel 1 (
                set FINAL_PORT=%%p
                set FOUND=1
                echo [INFO] Found available port: %%p
            )
        )
    )
)

if !FOUND!==0 (
    echo [ERROR] Could not find a bindable port in range 8000-8050.
    echo         Check your Windows port exclusions or firewall settings.
    pause & exit /b 1
)

:: ── Start the backend ─────────────────────────────────────────────────────────
echo.
echo [INFO] Starting CodePilot Agent on port !FINAL_PORT!...
echo [INFO] Open your browser at: http://127.0.0.1:!FINAL_PORT!
echo [INFO] Press Ctrl+C to stop.
echo.

cd backend
set PYTHONPATH=%~dp0backend
python -m uvicorn app.main:app --host 127.0.0.1 --port !FINAL_PORT!

pause
