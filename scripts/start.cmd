@echo off
setlocal
if /i "%~1"=="update" goto update
if not "%~1"=="" goto usage
python "%~dp0install-scheduled-host.py"
if errorlevel 1 (
    echo.
    echo Setup did not finish. See the error above.
    pause
    exit /b 1
)
exit /b 0

:update
if not "%~2"=="" goto usage
set "OSPL_UPDATE_LAUNCHER=%~f0"
if not exist "%~dp0update-worker.py" (
    powershell.exe -NoProfile -Command "$ErrorActionPreference='Stop'; $dir=Split-Path -LiteralPath $env:OSPL_UPDATE_LAUNCHER; $tmp=Join-Path $dir ([IO.Path]::GetRandomFileName()); try { Invoke-WebRequest -UseBasicParsing 'https://raw.githubusercontent.com/OpenSpeleo/ci-configuration/03cb0a63a9758dacd0cf19eefc441290d27a69fe/scripts/update-worker.py' -OutFile $tmp; if ([BitConverter]::ToString([Security.Cryptography.SHA256]::Create().ComputeHash([IO.File]::ReadAllBytes($tmp))).Replace('-','') -ne '24924e3722c7b5d4ba0bc73892ac765842b3d78e476f691c60a26731027be00a') { throw 'Updater checksum mismatch' }; Move-Item -LiteralPath $tmp -Destination (Join-Path $dir 'update-worker.py') } finally { if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp } }"
    if errorlevel 1 exit /b 1
)
(
    python "%~dp0update-worker.py"
    if errorlevel 1 exit /b 1
    exit /b 0
)

:usage
echo Usage: start.cmd [update]
exit /b 2
