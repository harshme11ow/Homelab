[CmdletBinding()]
param(
    [Parameter(Mandatory)] [ValidatePattern('^https://[A-Za-z0-9.-]+(:[0-9]+)?/?$')] [string] $Origin,
    [ValidatePattern('^[A-Za-z0-9_][A-Za-z0-9._@-]*$')] [string] $Target
)

$ErrorActionPreference = 'Stop'
$watcher = Join-Path $PSScriptRoot 'Watch-HomeLabHealth.ps1'
$principalName = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$arguments = '-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "{0}" -Origin "{1}"' -f $watcher, $Origin
if ($Target) { $arguments += ' -Target "' + $Target + '"' }
$action = New-ScheduledTaskAction -Execute (Join-Path $env:SystemRoot 'System32/WindowsPowerShell/v1.0/powershell.exe') -Argument $arguments
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $principalName
$principal = New-ScheduledTaskPrincipal -UserId $principalName -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
$task = 'HomeLab Health Alerts'
Register-ScheduledTask -TaskName $task -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null
Start-ScheduledTask -TaskName $task
Get-ScheduledTask -TaskName $task | Select-Object TaskName, State
