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
    if %errorlevel% equ 0 (
        py -3 -c "import sys; sys.exit(0)" >nul 2>&1
        if %errorlevel% equ 0 set "PY_CMD=py -3"
    )
)

if "%PY_CMD%"=="" (
    for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do (
        if exist "%%~fD\python.exe" set "PY_CMD=\"%%~fD\python.exe\""
    )
)

if "%PY_CMD%"=="" (
    echo [ERROR] Python 3.10+ not found. Please install Python and check "Add python.exe to PATH".
    pause
    exit /b 1
)

%PY_CMD% -c "import rapidocr_onnxruntime, cv2, PIL, psutil, requests" >nul 2>&1
if %errorlevel% neq 0 (
    echo [INFO] Installing missing dependencies from requirements.txt ...
    %PY_CMD% -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple -r "%~dp0requirements.txt"
    if %errorlevel% neq 0 (
        echo [WARN] Mirror failed, retrying default PyPI ...
        %PY_CMD% -m pip install -r "%~dp0requirements.txt"
    )
    %PY_CMD% -c "import rapidocr_onnxruntime, cv2, PIL, psutil, requests" >nul 2>&1
    if %errorlevel% neq 0 (
        echo [ERROR] Failed to install dependencies. Please run: pip install -r requirements.txt
        pause
        exit /b 1
    )
)

%PY_CMD% "%~dp0afk_tft.py" --menu
if errorlevel 1 pause
