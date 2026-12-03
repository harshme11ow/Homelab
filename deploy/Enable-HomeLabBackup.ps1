[CmdletBinding()]
param(
    [Parameter(Mandatory)] [ValidatePattern('^[A-Za-z0-9_][A-Za-z0-9._@-]*$')] [string] $Target,
    [Parameter(Mandatory)] [string] $Python,
    [Parameter(Mandatory)] [string] $Restic,
    [string] $Repository = (Join-Path $env:LOCALAPPDATA 'HomeLab/Backups')
)

$ErrorActionPreference = 'Stop'
$worker = Join-Path $PSScriptRoot 'homelab_backup.py'
$pythonPath = (Resolve-Path -LiteralPath $Python).Path
$resticPath = (Resolve-Path -LiteralPath $Restic).Path
$repositoryPath = (New-Item -Type Directory -Path $Repository -Force).FullName
$arguments = '-B "{0}" pull --target "{1}" --repository-dir "{2}" --restic "{3}"' -f $worker, $Target, $repositoryPath, $resticPath
$action = New-ScheduledTaskAction -Execute $pythonPath -Argument $arguments -WorkingDirectory $PSScriptRoot
$user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$trigger = New-ScheduledTaskTrigger -Daily -At 4:15am
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 15) -MultipleInstances IgnoreNew `
    -RestartCount 2 -RestartInterval (New-TimeSpan -Minutes 5)

Register-ScheduledTask -TaskName 'HomeLab Backup' -Action $action -Trigger $trigger -Principal $principal `
    -Settings $settings -Description 'Back up HomeLab to this computer and verify an encrypted Restic restore' -Force | Out-Null
Get-ScheduledTask -TaskName 'HomeLab Backup' | Select-Object TaskName, State
