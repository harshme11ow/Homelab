[CmdletBinding()]
param(
    [Parameter(Mandatory)] [string] $Config,
    [string] $Python = 'python',
    [switch] $Development
)

$worker = Join-Path (Split-Path -Parent $PSScriptRoot) 'mission_worker.py'
$options = @('diagnose', '--config', $Config)
if ($Development) { $options += '--development' }
& $Python -B $worker @options
exit $LASTEXITCODE
