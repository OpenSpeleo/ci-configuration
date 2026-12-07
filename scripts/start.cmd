@echo off
setlocal
if /i "%~1"=="update" goto update
if /i "%~1"=="cleanup" goto cleanup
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

:cleanup
if not "%~3"=="" goto usage
if not "%~2"=="" if not "%~2"=="--force" goto usage
if not exist "%~dp0install-scheduled-host.py" (
    echo Cleanup needs the extracted Windows Runner folder containing worker.json.
    exit /b 1
)
set "OSPL_UPDATE_LAUNCHER=%~f0"
python "%~dp0install-scheduled-host.py" --cleanup %~2
exit /b %errorlevel%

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
if exist "%~dp0update-worker.py" (
    python "%~dp0update-worker.py" --help | findstr /L /C:"--force" >nul
    if not errorlevel 1 goto launch
)
(
    powershell.exe -NoProfile -Command "$ErrorActionPreference='Stop'; $dir=Split-Path -LiteralPath $env:OSPL_UPDATE_LAUNCHER; $tmp=Join-Path $dir ([IO.Path]::GetRandomFileName()); try { Invoke-WebRequest -UseBasicParsing 'https://raw.githubusercontent.com/OpenSpeleo/ci-configuration/a1405e776eb10f6fc95545cb35bdba9296519c67/scripts/update-worker.py' -OutFile $tmp; if ([BitConverter]::ToString([Security.Cryptography.SHA256]::Create().ComputeHash([IO.File]::ReadAllBytes($tmp))).Replace('-','') -ne '77541fd50bed0238a30e74aab2e1801127d40879990a29d58a390a9884ced3ad') { throw 'Updater checksum mismatch' }; Move-Item -Force -LiteralPath $tmp -Destination (Join-Path $dir 'update-worker.py') } finally { if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp } }"
    if errorlevel 1 exit /b 1
)
:launch
(
    python "%~dp0update-worker.py" %worker_args%
    if errorlevel 1 exit /b 1
    exit /b 0
)

:usage
echo Usage: start.cmd [update [--force] ^| cleanup [--force] ^| shutdown]
exit /b 2
