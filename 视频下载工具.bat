@echo off
cd /d "%~dp0"

where pythonw >nul 2>nul
if not errorlevel 1 (
    start "" pythonw video_dl_gui.py
    exit /b
)

where python >nul 2>nul
if not errorlevel 1 (
    python video_dl_gui.py
    exit /b
)

echo [Error] Python not found. Please install Python 3 first.
pause
