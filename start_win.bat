@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "PYTHONUTF8=1"
py -3 --version >nul 2>&1
if not errorlevel 1 (
    py -3 "server\app.py" --open-dashboard
) else (
    python --version >nul 2>&1
    if errorlevel 1 (
        echo 请先安装 Python 3.10 或更高版本。
        pause
        exit /b 1
    )
    python "server\app.py" --open-dashboard
)
if errorlevel 1 pause
