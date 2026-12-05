#Requires -RunAsAdministrator
#Requires -Version 5.1
# Provision a native x64 Windows runner before starting its service.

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
Install-Packages visualstudio2022-workload-vctools --package-parameters '--add Microsoft.VisualStudio.Component.VC.Tools.x86.x64 --add Microsoft.VisualStudio.Component.Windows11SDK.26100'
# TitanMesh Desktop builds minimp4-sys with bindgen, which loads libclang.
Install-Packages azure-cli cmake git llvm make ninja nsis powershell-core python312 strawberryperl wixtoolset zstandard

# Use the machine environment: the CI service normally runs as Network Service.
$gitRoot = (Get-ItemProperty 'HKLM:\SOFTWARE\GitForWindows').InstallPath
$pythonRoot = (Get-Item 'HKLM:\SOFTWARE\Python\PythonCore\3.12\InstallPath').GetValue('')
$vsInstaller = "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer"
$requiredPaths = @(
    "$gitRoot\bin", "$gitRoot\cmd", "$chocoRoot\bin", $vsInstaller, $pythonRoot,
    "$env:ProgramFiles\CMake\bin", "$env:ProgramFiles\LLVM\bin",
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

$tools = @('az', 'bash', 'candle', 'cmake', 'curl.exe', 'git', 'light', 'make', 'makensis', 'ninja', 'pwsh', 'python3', 'vswhere', 'zstd')
foreach ($tool in $tools) {
    Get-Command $tool -CommandType Application -ErrorAction Stop | Select-Object Name, Source
}
& "$gitRoot\bin\bash.exe" -ec 'git --version; make --version; echo import tomllib | python3 -; cmake --version; ninja --version; zstd --version'
if ($LASTEXITCODE -ne 0) { throw 'Git Bash could not run the required build tools.' }
& 'C:\Strawberry\perl\bin\perl.exe' -MExtUtils::MakeMaker -MLocale::Maketext::Simple -e 'exit 0'
if ($LASTEXITCODE -ne 0) { throw 'Strawberry Perl module check failed.' }
$vs = & "$vsInstaller\vswhere.exe" -latest -products '*' -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
if (!$vs) { throw 'Visual Studio C++ tools were not detected.' }
# Initialize MSVC in this PowerShell process so each tool can be checked directly.
& "$vs\Common7\Tools\Launch-VsDevShell.ps1" -Arch amd64 -HostArch amd64 -SkipAutomaticLocation
if (!$env:VCToolsInstallDir) { throw "Visual Studio did not initialize VCToolsInstallDir for $vs." }
foreach ($tool in 'cl.exe', 'link.exe') {
    $executable = Join-Path $env:VCToolsInstallDir "bin\Hostx64\x64\$tool"
    if (!(Test-Path -LiteralPath $executable -PathType Leaf)) { throw "Missing x64 MSVC tool: $executable" }
    Write-Host "$tool -> $executable"
}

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

# Bun creates bunx.exe as a symbolic link while running as Network Service.
$policyDir = New-Item -ItemType Directory -Path (Join-Path $env:TEMP ([guid]::NewGuid().ToString()))
try {
    $policy = Join-Path $policyDir.FullName 'rights.inf'
    secedit.exe /export /cfg $policy /areas USER_RIGHTS /quiet
    if ($LASTEXITCODE -ne 0) { throw "Could not read local user rights (secedit exit $LASTEXITCODE)." }
    $assignment = Select-String -LiteralPath $policy -Pattern '^\s*SeCreateSymbolicLinkPrivilege\s*=\s*(.*)$'
    if (!$assignment) { throw 'Could not read the current Create symbolic links assignment.' }
    $accounts = @($assignment.Matches[0].Groups[1].Value -split ',' | ForEach-Object { $_.Trim() } | Where-Object { $_ })
    $networkService = '*S-1-5-20'
    if ($networkService -notin $accounts) {
        $accounts += $networkService
        @('[Unicode]', 'Unicode=yes', '[Version]', 'signature="$CHICAGO$"', 'Revision=1',
          '[Privilege Rights]', "SeCreateSymbolicLinkPrivilege = $($accounts -join ',')") |
            Set-Content -LiteralPath $policy -Encoding Unicode
        secedit.exe /configure /db (Join-Path $policyDir.FullName 'rights.sdb') /cfg $policy /areas USER_RIGHTS /quiet
        if ($LASTEXITCODE -ne 0) { throw "Could not grant Create symbolic links to Network Service (secedit exit $LASTEXITCODE)." }
    }
} finally {
    Remove-Item -LiteralPath $policyDir.FullName -Recurse -Force
}
Write-Host 'Host tools are ready. Restart the idle runner service to apply its PATH and symbolic-link permission.'
