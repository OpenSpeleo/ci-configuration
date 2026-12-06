# Remove OpenSpeleo scheduler workers for the current Windows runner account.
$ErrorActionPreference = 'Stop'
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = [Security.Principal.WindowsPrincipal]::new($identity)
if (!$principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Run PowerShell as administrator under the Windows runner account.'
}
$base = Join-Path $env:LOCALAPPDATA 'OpenSpeleo\scheduler'
$jobs = Join-Path $env:USERPROFILE '.ospl-jobs'
$tasks = @(Get-ScheduledTask | Where-Object {
    $_.TaskName -match '^org\.openspeleo\.scheduler\.[a-z0-9-]+\.\d+$' -and
    @($_.Actions | Where-Object { $_.WorkingDirectory -and $_.WorkingDirectory.StartsWith(($base + '\'), [StringComparison]::OrdinalIgnoreCase) }).Count -gt 0
})
foreach ($task in $tasks) {
    Disable-ScheduledTask -InputObject $task | Out-Null
    Stop-ScheduledTask -InputObject $task
    Unregister-ScheduledTask -InputObject $task -Confirm:$false
    Write-Host "Removed $($task.TaskName)"
}
# Remove surviving listeners and their build processes before deleting the workspace.
Get-CimInstance Win32_Process | Where-Object {
    ($_.ExecutablePath -and ($_.ExecutablePath.StartsWith(($base + '\'), [StringComparison]::OrdinalIgnoreCase) -or $_.ExecutablePath.StartsWith(($jobs + '\'), [StringComparison]::OrdinalIgnoreCase))) -or
    ($_.Name -match '^pythonw?\.exe$' -and $_.CommandLine -and $_.CommandLine.IndexOf(($base + '\'), [StringComparison]::OrdinalIgnoreCase) -ge 0 -and $_.CommandLine -match 'run-scheduled-slot\.py')
} | ForEach-Object { & taskkill.exe /PID $_.ProcessId /T /F 2>&1 | Out-Host }
foreach ($dir in @($base, $jobs)) {
    for ($attempt = 0; (Test-Path -LiteralPath $dir) -and $attempt -lt 10; $attempt++) {
        $item = Get-Item -Force -LiteralPath $dir
        if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "Refusing redirected worker directory: $dir" }
        try { Remove-Item -LiteralPath $dir -Recurse -Force }
        catch { if ($attempt -eq 9) { throw }; Start-Sleep -Seconds 1 }
    }
}
Write-Host "Removed this account's OpenSpeleo scheduler workers, startup entries, credentials and job data."
