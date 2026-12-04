[CmdletBinding()]
param(
    [Parameter(Mandatory)] [string] $Config,
    [string] $Python = 'python'
)

$worker = Join-Path (Split-Path -Parent $PSScriptRoot) 'mission_worker.py'
& $Python -B $worker stop --config $Config
exit $LASTEXITCODE
