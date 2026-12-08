#Requires -RunAsAdministrator
#Requires -Version 5.1
# Provision a native x64 Windows runner before starting its service.
param([string]$ScheduledUser)

$ErrorActionPreference = 'Stop'
if (-not [Environment]::Is64BitProcess -or $env:PROCESSOR_ARCHITECTURE -ne 'AMD64') {
    throw 'Run this script from x64 Administrator PowerShell on the Windows runner.'
}

$chocoRoot = [Environment]::GetEnvironmentVariable('ChocolateyInstall', 'Machine')
if (!$chocoRoot) { $chocoRoot = Join-Path $env:ProgramData 'chocolatey' }
$choco = Join-Path $chocoRoot 'bin\choco.exe'
if (!(Test-Path -LiteralPath $choco)) {
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
    $bootstrap = Join-Path $env:TEMP 'install-chocolatey.ps1'
    Invoke-WebRequest https://community.chocolatey.org/install.ps1 -UseBasicParsing -OutFile $bootstrap
    & $bootstrap
}

function Install-Packages {
    & $choco install --yes --no-progress @args
    if ($LASTEXITCODE -in 1641, 3010) {
        throw 'An installer requested a reboot. Restart Windows and run this command again to finish setup.'
    }
    if ($LASTEXITCODE -ne 0) { throw "Chocolatey failed for $args (exit $LASTEXITCODE)." }
}

Install-Packages visualstudio2022buildtools
$atlComponent = 'Microsoft.VisualStudio.Component.VC.ATL'
Install-Packages visualstudio2022-workload-vctools --package-parameters "--add Microsoft.VisualStudio.Component.VC.Tools.x86.x64 --add Microsoft.VisualStudio.Component.Windows11SDK.26100 --add $atlComponent"
# TitanMesh Desktop builds minimp4-sys with bindgen, which loads libclang.
Install-Packages 7zip azure-cli cmake dotnet-8.0-runtime dotnet-8.0-sdk gh git jq llvm make nasm ninja nsis powershell-core python312 strawberryperl webview2-runtime wixtoolset zstandard
Install-Packages pkgconfiglite --version=0.28 --download-checksum=2038c49d23b5ca19e2218ca89f06df18fe6d870b4c6b54c0498548ef88771f6f --download-checksum-type=sha256

# Publish verified tools only after download and extraction finish. Program
# Files keeps these bootstrap inputs read-only for limited scheduled users.
$nativeTools = Join-Path $env:ProgramFiles 'OpenSpeleo\BuildTools'
New-Item -Type Directory -Force -Path $nativeTools | Out-Null
function Get-VerifiedTool([string]$Url, [string]$Sha256, [string]$Destination) {
    if (Test-Path -LiteralPath $Destination -PathType Leaf) {
        if ((Get-FileHash $Destination -Algorithm SHA256).Hash -ne $Sha256) {
            throw "Installed file failed SHA-256 verification: $Destination"
        }
        return
    }
    $pending = Join-Path $nativeTools ([guid]::NewGuid().ToString())
    try {
        Invoke-WebRequest -UseBasicParsing -Uri $Url -OutFile $pending
        if ((Get-FileHash $pending -Algorithm SHA256).Hash -ne $Sha256) {
            throw "Download failed SHA-256 verification: $Url"
        }
        Move-Item -LiteralPath $pending -Destination $Destination
    } finally {
        if (Test-Path -LiteralPath $pending) { Remove-Item -LiteralPath $pending }
    }
}
$rustup = Join-Path $nativeTools 'rustup-1.29.3'
New-Item -Type Directory -Force -Path $rustup | Out-Null
Get-VerifiedTool 'https://static.rust-lang.org/rustup/archive/1.29.3/x86_64-pc-windows-msvc/rustup-init.exe' '38027d51d69a5d05493627a0634dbea52d6cd793c8f072d2373d3f4163eec7db' (Join-Path $rustup 'rustup-init.exe')
$winFlex = Join-Path $nativeTools 'winflexbison-2.5.25'
if (!(Test-Path -LiteralPath $winFlex -PathType Container)) {
    $archive = "$winFlex.zip"
    Get-VerifiedTool 'https://github.com/lexxmark/winflexbison/releases/download/v2.5.25/win_flex_bison-2.5.25.zip' '8d324b62be33604b2c45ad1dd34ab93d722534448f55a16ca7292de32b6ac135' $archive
    $staging = Join-Path $nativeTools ([guid]::NewGuid().ToString())
    try {
        Expand-Archive -LiteralPath $archive -DestinationPath $staging
        Move-Item -LiteralPath $staging -Destination $winFlex
    } finally {
        if (Test-Path -LiteralPath $staging) { Remove-Item -LiteralPath $staging -Recurse -Force }
    }
}

# Publish tool paths for worker startup tasks.
$gitRoot = (Get-ItemProperty 'HKLM:\SOFTWARE\GitForWindows').InstallPath
$pythonRoot = (Get-Item 'HKLM:\SOFTWARE\Python\PythonCore\3.12\InstallPath').GetValue('')
$vsInstaller = "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer"
$requiredPaths = @(
    "$gitRoot\bin", "$gitRoot\cmd", "$chocoRoot\bin", $vsInstaller, $pythonRoot,
    $winFlex, $rustup, "$env:ProgramFiles\7-Zip", "$env:ProgramFiles\NASM",
    "$env:ProgramFiles\CMake\bin", "$env:ProgramFiles\dotnet", "$env:ProgramFiles\LLVM\bin",
    "$env:ProgramFiles\PowerShell\7", "${env:ProgramFiles(x86)}\NSIS"
)
$wixRoot = [Environment]::GetEnvironmentVariable('WIX', 'Machine')
if ($wixRoot) { $requiredPaths += Join-Path $wixRoot 'bin' }
$machinePath = [Environment]::GetEnvironmentVariable('Path', 'Machine')
$paths = $requiredPaths + @($machinePath -split ';' | Where-Object { $_ -and $_ -notin $requiredPaths })
[Environment]::SetEnvironmentVariable('Path', ($paths -join ';'), 'Machine')
$env:Path = [Environment]::ExpandEnvironmentVariables(($paths -join ';'))

# The Makefile and Bash actions call python3 by name on every platform.
if (!(Get-Command python3.exe -ErrorAction SilentlyContinue)) {
    Import-Module "$chocoRoot\helpers\chocolateyInstaller.psm1"
    Install-BinFile -Name python3 -Path (Join-Path $pythonRoot 'python.exe')
}

$tools = @('7z', 'az', 'bash', 'candle', 'clang-cl', 'cmake', 'curl.exe', 'dotnet', 'gh', 'git', 'jq', 'light', 'make', 'makensis', 'msiexec', 'nasm', 'ninja', 'pkg-config', 'pwsh', 'python', 'python3', 'rustup-init', 'vswhere', 'win_bison', 'win_flex', 'zstd')
foreach ($tool in $tools) {
    Get-Command $tool -CommandType Application -ErrorAction Stop | Select-Object Name, Source
}
# The pinned ArtifactSigning module checks the .NET 8 runtime specifically.
$runtimes = & dotnet --list-runtimes
if ($LASTEXITCODE -ne 0 -or !($runtimes -match '^Microsoft\.NETCore\.App 8\.')) {
    throw 'Artifact Signing requires the x64 Microsoft.NETCore.App 8 runtime.'
}
# ArtifactSigning installs its sign CLI with dotnet tool, which requires an SDK.
$sdks = & dotnet --list-sdks
if ($LASTEXITCODE -ne 0 -or !($sdks -match '^8\.')) {
    throw 'Artifact Signing requires the x64 .NET 8 SDK to install its signing tool.'
}
& "$gitRoot\bin\bash.exe" -ec 'git --version; make --version; echo import tomllib | python3 -; cmake --version; ninja --version; zstd --version'
if ($LASTEXITCODE -ne 0) { throw 'Git Bash could not run the required build tools.' }
& 'C:\Strawberry\perl\bin\perl.exe' -MExtUtils::MakeMaker -MLocale::Maketext::Simple -e 'exit 0'
if ($LASTEXITCODE -ne 0) { throw 'Strawberry Perl module check failed.' }
$vs = & "$vsInstaller\vswhere.exe" -latest -products '*' -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
if (!$vs) { throw 'Visual Studio C++ tools were not detected.' }
# Chocolatey skips an installed workload even when its package parameters change.
$withAtl = & "$vsInstaller\vswhere.exe" -products '*' -requires $atlComponent -property installationPath
if ($LASTEXITCODE -ne 0) { throw 'Could not query the installed Visual Studio ATL component.' }
if ($vs -notin @($withAtl)) {
    $install = Start-Process -FilePath "$vsInstaller\setup.exe" -WorkingDirectory $env:TEMP -Wait -PassThru -ArgumentList @(
        'modify', '--installPath', "`"$vs`"", '--add', $atlComponent, '--quiet', '--norestart'
    )
    if ($install.ExitCode -in 1641, 3010) { throw 'Restart Windows and rerun provisioning to finish installing ATL.' }
    if ($install.ExitCode -ne 0) { throw "Visual Studio ATL installation failed (exit $($install.ExitCode))." }
}
# Initialize MSVC in this PowerShell process so each tool can be checked directly.
& "$vs\Common7\Tools\Launch-VsDevShell.ps1" -Arch amd64 -HostArch amd64 -SkipAutomaticLocation
if (!$env:VCToolsInstallDir) { throw "Visual Studio did not initialize VCToolsInstallDir for $vs." }
foreach ($tool in 'cl.exe', 'link.exe', 'dumpbin.exe') {
    $executable = Join-Path $env:VCToolsInstallDir "bin\Hostx64\x64\$tool"
    if (!(Test-Path -LiteralPath $executable -PathType Leaf)) { throw "Missing x64 MSVC tool: $executable" }
    Write-Host "$tool -> $executable"
}
$atlLib = $env:LIB -split ';' | Where-Object { $_ -and (Test-Path -LiteralPath (Join-Path $_ 'atls.lib') -PathType Leaf) }
if (!$atlLib) { throw 'The x64 MSVC developer shell cannot find atls.lib on its LIB search path.' }

if (!(Get-Command rc.exe -CommandType Application -ErrorAction SilentlyContinue)) {
    throw "Windows SDK resource compiler (rc.exe) missing from the developer shell. WindowsSdkDir=$env:WindowsSdkDir"
}
# The release verifier also searches versioned SDK folders when SignTool is off PATH.
$signTool = Get-Command signtool.exe -CommandType Application -ErrorAction SilentlyContinue
if (!$signTool) {
    $sdkBin = "${env:ProgramFiles(x86)}\Windows Kits\10\bin"
    $signTool = Get-ChildItem "$sdkBin\*\x64\signtool.exe" -File -ErrorAction SilentlyContinue | Select-Object -First 1
    if (!$signTool) { throw "Windows SDK signing tool (signtool.exe) missing from PATH and $sdkBin." }
}
# Allow applications on this runner to initiate connections to the private CI LAN.
$lanRule = @{
    Name = 'OpenSpeleo-Runner-Outbound-192.168'
    PolicyStore = 'PersistentStore'
    Direction = 'Outbound'
    RemoteAddress = '192.168.0.0/16'
    Protocol = 'Any'
    Profile = 'Any'
    Action = 'Allow'
    Enabled = 'True'
}
if (Get-NetFirewallRule -Name $lanRule.Name -PolicyStore PersistentStore -ErrorAction SilentlyContinue) {
    Set-NetFirewallRule @lanRule
} else {
    New-NetFirewallRule @lanRule -DisplayName 'OpenSpeleo runner outbound to 192.168.0.0/16' | Out-Null
}

# Preserve existing assignments. The startup task uses the CI user's limited
# S4U token.
$sidType = [System.Security.Principal.SecurityIdentifier]
if (!$ScheduledUser) {
    $users = @(Get-ScheduledTask -TaskName 'org.openspeleo.scheduler.*' -ErrorAction SilentlyContinue |
        Where-Object { $_.Principal.LogonType -eq 'S4U' } |
        ForEach-Object { $_.Principal.UserId } | Sort-Object -Unique)
    if ($users.Count -gt 1) { throw 'Specify -ScheduledUser for this worker installation.' }
    if ($users.Count -eq 1) { $ScheduledUser = $users[0] }
    else { $ScheduledUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name }
}
$workerSid = if ($ScheduledUser -match '^S-\d-') {
    ($ScheduledUser -as [System.Security.Principal.SecurityIdentifier]).Value
} else {
    ([System.Security.Principal.NTAccount]$ScheduledUser).Translate($sidType).Value
}
if (!$workerSid) { throw "Unable to resolve scheduled account $ScheduledUser." }
$policyDir = New-Item -ItemType Directory -Path (Join-Path $env:TEMP ([guid]::NewGuid().ToString()))
try {
    $policy = Join-Path $policyDir.FullName 'rights.inf'
    secedit.exe /export /cfg $policy /areas USER_RIGHTS /quiet
    if ($LASTEXITCODE -ne 0) { throw "Could not read local user rights (secedit exit $LASTEXITCODE)." }
    $assignment = Select-String -LiteralPath $policy -Pattern '^\s*SeCreateSymbolicLinkPrivilege\s*=\s*(.*)$'
    if (!$assignment) { throw 'Could not read the current Create symbolic links assignment.' }
    $accounts = @($assignment.Matches[0].Groups[1].Value -split ',' | ForEach-Object { $_.Trim() } | Where-Object { $_ })
    if ("*$workerSid" -notin $accounts) {
        $accounts += "*$workerSid"
        @('[Unicode]', 'Unicode=yes', '[Version]', 'signature="$CHICAGO$"', 'Revision=1',
          '[Privilege Rights]', "SeCreateSymbolicLinkPrivilege = $($accounts -join ',')") |
            Set-Content -LiteralPath $policy -Encoding Unicode
        secedit.exe /configure /db (Join-Path $policyDir.FullName 'rights.sdb') /cfg $policy /areas USER_RIGHTS /quiet
        if ($LASTEXITCODE -ne 0) { throw "Could not grant Create symbolic links (secedit exit $LASTEXITCODE)." }
    }
} finally {
    Remove-Item -LiteralPath $policyDir.FullName -Recurse -Force
}
Write-Host 'Host tools are ready. Restart idle worker tasks to apply the new PATH and user right.'
