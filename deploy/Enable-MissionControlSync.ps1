[CmdletBinding()]
param(
    [Parameter(Mandatory)] [string] $Monitor,
    [Parameter(Mandatory)] [ValidatePattern('^[A-Za-z0-9_][A-Za-z0-9._@-]*$')] [string] $Target,
    [Parameter(Mandatory)] [string] $Python,
    [string] $CodexHome = $(if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $env:USERPROFILE '.codex' })
)

$ErrorActionPreference = 'Stop'
$project = Split-Path -Parent $PSScriptRoot
$publisher = Join-Path $project 'publish_mission_control.py'
$monitorPath = (Resolve-Path -LiteralPath $Monitor).Path
$pythonPath = (Resolve-Path -LiteralPath $Python).Path
$codexPath = (Resolve-Path -LiteralPath $CodexHome).Path
$logPath = Join-Path $project '.homelab/mission-control-sync.log'
$taskName = 'HomeLab Mission Control Sync'
$user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$arguments = '-B "{0}" --monitor "{1}" --target "{2}" --codex-home "{3}" --log "{4}"' -f $publisher, $monitorPath, $Target, $codexPath, $logPath
$action = New-ScheduledTaskAction -Execute $pythonPath -Argument $arguments -WorkingDirectory $project
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -StartWhenAvailable -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew `
    -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Principal $principal `
    -Settings $settings -Description 'Send redacted Codex telemetry to HomeLab over SSH' -Force | Out-Null
Start-ScheduledTask -TaskName $taskName
Get-ScheduledTask -TaskName $taskName | Select-Object TaskName, State
