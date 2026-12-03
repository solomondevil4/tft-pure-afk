@echo off
chcp 65001 >nul
cd /d "%~dp0"

net session >nul 2>&1
if %errorlevel% neq 0 (
    set "BAT_SELF=%~f0"
    powershell -NoProfile -Command "Start-Process -FilePath $env:BAT_SELF -Verb RunAs"
    exit /b
)

set "PY_CMD="
where python >nul 2>&1
if %errorlevel% equ 0 (
    python -c "import sys; sys.exit(0)" >nul 2>&1
    if %errorlevel% equ 0 set "PY_CMD=python"
)

if "%PY_CMD%"=="" (
    where py >nul 2>&1
    if %errorlevel% equ 0 set "PY_CMD=py -3"
)

if "%PY_CMD%"=="" (
    echo Python 3 not found. Please install Python 3.10+ and add it to PATH.
    pause
    exit /b 1
)

%PY_CMD% "%~dp0afk_tft.py" --menu
if errorlevel 1 pause
