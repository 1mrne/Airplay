@echo off
setlocal
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0update_desktop_shortcut.ps1"
if errorlevel 1 (
    echo.
    echo Failed to create the Desktop launcher. See the error above.
    pause
    exit /b 1
)
echo.
echo Desktop and Start Menu shortcuts for PC AirPlay Studio are ready!
timeout /t 3 >nul
