param([string]$RegisterSlot, [switch]$VerifySlots)
$ErrorActionPreference = 'Stop'
if ($VerifySlots) {
    $slots = ConvertFrom-Json -InputObject $env:OSPL_VERIFY_SLOTS
    $since = [datetime]::UtcNow
    $deadline = $since.AddSeconds(60)
    do {
        $failed = @()
        foreach ($slot in $slots) {
            $task = Get-ScheduledTask -TaskName $slot.label
            $beat = Get-Item -LiteralPath (Join-Path $slot.root '.scheduler-heartbeat') -ErrorAction SilentlyContinue
            if ($task.State -eq 'Running' -and $beat -and $beat.LastWriteTimeUtc -ge $since) { continue }
            $info = $task | Get-ScheduledTaskInfo
            $message = '{0}: {1}, last task result 0x{2:X8}' -f $task.TaskName, $task.State, $info.LastTaskResult
            $log = Join-Path $slot.root 'agent.log'
            if (Test-Path -LiteralPath $log) {
                $message += [Environment]::NewLine + ((Get-Content -LiteralPath $log -Tail 10) -join [Environment]::NewLine)
            }
            $failed += $message
        }
        if ($failed.Count -eq 0) {
            Write-Host "Connected: all $($slots.Count) slots received a heartbeat acknowledgement from the scheduler."
            return
        }
        Start-Sleep -Seconds 2
    } while ([datetime]::UtcNow -lt $deadline)
    throw ("Worker startup was not confirmed at $env:OSPL_SCHEDULER_URL." + [Environment]::NewLine + ($failed -join [Environment]::NewLine))
}
if ($RegisterSlot) {
    $user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
    $action = New-ScheduledTaskAction -Execute $env:OSPL_SLOT_EXE -Argument $env:OSPL_SLOT_ARGS -WorkingDirectory $env:OSPL_SLOT_ROOT
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
    $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive
    $settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
    Register-ScheduledTask -TaskName $RegisterSlot -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null
    if ((Get-ScheduledTask -TaskName $RegisterSlot).State -ne 'Running') {
        Start-ScheduledTask -TaskName $RegisterSlot
    }
    return
}
& python "$PSScriptRoot/install-scheduled-host.py"
exit $LASTEXITCODE
