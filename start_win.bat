@echo off
chcp 65001 >nul
cd /d "%~dp0"
if exist "python_win\pythonw.exe" (
    start "" "python_win\pythonw.exe" -X utf8 "server\app.py" --open-dashboard
    exit /b 0
)
where pythonw >nul 2>&1
if not errorlevel 1 (
    start "" pythonw -X utf8 "server\app.py" --open-dashboard
    exit /b 0
)
pyw -3 --version >nul 2>&1
if not errorlevel 1 (
    start "" pyw -3 -X utf8 "server\app.py" --open-dashboard
    exit /b 0
)
echo 未检测到 Python 环境，请确认 python_win 文件夹完整，或安装 Python 3.10 或更高版本。
pause
exit /b 1
