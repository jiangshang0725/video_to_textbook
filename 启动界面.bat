@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

set "PY=python"
if exist ".pixi\envs\default\python.exe" set "PY=.pixi\envs\default\python.exe"
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"
set "PORT=8765"

echo ============================================
echo  videotb 界面
echo  http://127.0.0.1:%PORT%
echo  关闭：在本窗口按 Ctrl+C，或直接关掉窗口
echo ============================================
echo.

start "" powershell -NoProfile -WindowStyle Hidden -Command "Start-Sleep -Seconds 2; Start-Process 'http://127.0.0.1:%PORT%'"

"%PY%" app.py serve --port %PORT%

echo.
echo 服务已退出。
pause
