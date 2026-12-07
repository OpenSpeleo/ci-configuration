@echo off
setlocal
if "%~1"=="" (
    "%~dp0ospl-worker.exe" install
) else (
    "%~dp0ospl-worker.exe" %*
)
exit /b %errorlevel%
