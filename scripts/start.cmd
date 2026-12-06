@echo off
setlocal
if /i "%~1"=="update" goto update
if /i "%~1"=="shutdown" goto shutdown
if not "%~1"=="" goto usage
python "%~dp0install-scheduled-host.py"
if errorlevel 1 (
    echo.
    echo Setup did not finish. See the error above.
    pause
    exit /b 1
)
exit /b 0

:shutdown
if not "%~2"=="" goto usage
set "worker_args=shutdown"
goto manage

:update
if not "%~3"=="" goto usage
set "worker_args="
if "%~2"=="" goto manage
if not "%~2"=="--force" goto usage
set "worker_args=--force"

:manage
set "OSPL_UPDATE_LAUNCHER=%~f0"
if not exist "%~dp0update-worker.py" (
    powershell.exe -NoProfile -Command "$ErrorActionPreference='Stop'; $dir=Split-Path -LiteralPath $env:OSPL_UPDATE_LAUNCHER; $tmp=Join-Path $dir ([IO.Path]::GetRandomFileName()); try { Invoke-WebRequest -UseBasicParsing 'https://raw.githubusercontent.com/OpenSpeleo/ci-configuration/7b7de6b83eef615d2617bfdc7c612bba0224880b/scripts/update-worker.py' -OutFile $tmp; if ([BitConverter]::ToString([Security.Cryptography.SHA256]::Create().ComputeHash([IO.File]::ReadAllBytes($tmp))).Replace('-','') -ne '630746542b8af7d860e33439ebf6ce95d6a658324cdb03e83f76d26cd7ec3817') { throw 'Updater checksum mismatch' }; Move-Item -LiteralPath $tmp -Destination (Join-Path $dir 'update-worker.py') } finally { if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp } }"
    if errorlevel 1 exit /b 1
)
(
    python "%~dp0update-worker.py" %worker_args%
    if errorlevel 1 exit /b 1
    exit /b 0
)

:usage
echo Usage: start.cmd [update [--force] ^| shutdown]
exit /b 2
