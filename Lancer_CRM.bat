@echo off
setlocal
cd /d "%~dp0"
title Domain Portfolio CRM - Launcher

rem --- 0. Python selection: prefer the virtual env created by Install_CRM.ps1 ---
set "PYCMD=python"
if exist "%~dp0.venv\Scripts\python.exe" set "PYCMD=%~dp0.venv\Scripts\python.exe"

echo.
echo  ============================================
echo    DOMAIN PORTFOLIO CRM - LAUNCHER
echo  ============================================
echo.

rem --- 1. Python check ---
"%PYCMD%" --version >nul 2>nul
if errorlevel 1 (
    echo  [ERROR] Python not found.
    echo  Install Python 3.10+ from https://python.org
    echo  Check "Add python.exe to PATH" during installation
    echo.
    pause
    exit /b 1
)

rem --- 1b. Read the configured HTTP port from .env (default 5000) ---
set "CRM_PORT=5000"
if exist "%~dp0.env" (
    for /f "tokens=1,* delims==" %%a in ('findstr /b /c:"PORT=" "%~dp0.env"') do (
        if /i "%%a"=="PORT" set "CRM_PORT=%%b"
    )
)

rem --- 2. Dependencies check (requirements.txt) ---
"%PYCMD%" -c "import flask, dotenv, requests, apscheduler, pytz, google.genai, werkzeug" >nul 2>nul
if errorlevel 1 (
    echo  [SETUP] First run: installing dependencies...
    "%PYCMD%" -m pip install --upgrade pip >nul 2>nul
    "%PYCMD%" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo.
        echo  [ERROR] Dependency installation failed.
        echo  Check your internet connection, then re-run.
        echo.
        pause
        exit /b 1
    )
    echo  [OK] Dependencies installed.
    echo.
)

rem --- 3. Server already running? ---
netstat -ano | findstr ":%CRM_PORT% " | findstr "LISTENING" >nul 2>nul
if not errorlevel 1 (
    echo  [OK] Server already running - opening the dashboard...
    ping -n 2 127.0.0.1 >nul
    start "" "http://127.0.0.1:%CRM_PORT%"
    exit /b 0
)

rem --- 4. Start server (minimized) + wait + open browser ---
if not defined CRM_RELOADER set "CRM_RELOADER=0"
echo  [CRM] Starting the server on http://127.0.0.1:%CRM_PORT% ...
start /min "CRM Server" "%PYCMD%" -X utf8 app.py

set /a tries=0
:waitloop
"%PYCMD%" -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:%CRM_PORT%', timeout=2)" >nul 2>nul
if not errorlevel 1 goto up
set /a tries+=1
if %tries% geq 15 goto down
ping -n 2 127.0.0.1 >nul
goto waitloop

:up
start "" "http://127.0.0.1:%CRM_PORT%"
echo  [OK] Dashboard opened in the browser.
echo.
echo  The server is running in the background ("CRM Server" window).
echo  To stop it: Task Manager ^> python.exe ^> End task.
ping -n 4 127.0.0.1 >nul
endlocal
exit /b 0

:down
echo.
echo  [ERROR] The server is not responding after 15 seconds.
echo  Check the minimized "CRM Server" window to see the error.
echo.
pause
endlocal
exit /b 1
