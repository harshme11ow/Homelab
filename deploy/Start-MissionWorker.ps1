[CmdletBinding()]
param(
    [Parameter(Mandatory)] [string] $Config,
    [string] $Python = 'python',
    [switch] $Mock,
    [switch] $Development
)

$worker = Join-Path (Split-Path -Parent $PSScriptRoot) 'mission_worker.py'
$options = @('run', '--config', $Config)
if ($Mock) { $options += '--mock' }
if ($Development) { $options += '--development' }
& $Python -B $worker @options
exit $LASTEXITCODE
