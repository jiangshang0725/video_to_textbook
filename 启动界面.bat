@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

set "PORT=8765"

echo ============================================
echo  videotb 界面
echo  http://127.0.0.1:%PORT%
echo  关闭：在本窗口按 Ctrl+C，或直接关掉窗口
echo ============================================
echo.

if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" app.py serve --port %PORT%
) else (
    where uv >nul 2>nul
    if errorlevel 1 (
        python app.py serve --port %PORT%
    ) else (
        uv run --locked --extra notebook python app.py serve --port %PORT%
    )
)
set "STATUS=%ERRORLEVEL%"

echo.
echo 服务已退出。
pause
exit /b %STATUS%
