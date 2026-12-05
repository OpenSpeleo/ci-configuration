@echo off
python "%~dp0install-scheduled-host.py"
if errorlevel 1 (
    echo.
    echo Setup did not finish. See the error above.
    pause
    exit /b 1
)
