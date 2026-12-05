param([string]$RegisterSlot)
$ErrorActionPreference = 'Stop'
if ($RegisterSlot) {
    $user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
    $action = New-ScheduledTaskAction -Execute $env:OSPL_SLOT_EXE -Argument $env:OSPL_SLOT_ARGS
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
