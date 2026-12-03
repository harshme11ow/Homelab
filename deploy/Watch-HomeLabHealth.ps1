[CmdletBinding()]
param(
    [Parameter(Mandatory)] [ValidatePattern('^https://[A-Za-z0-9.-]+(:[0-9]+)?/?$')] [string] $Origin,
    [ValidatePattern('^[A-Za-z0-9_][A-Za-z0-9._@-]*$')] [string] $Target
)

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$folder = Join-Path (Split-Path -Parent $PSScriptRoot) '.homelab'
New-Item -ItemType Directory -Path $folder -Force | Out-Null
$statePath = Join-Path $folder 'health-alerts.json'
$reported = @()
if (Test-Path -LiteralPath $statePath) {
    try { $reported = @(Get-Content -LiteralPath $statePath -Raw | ConvertFrom-Json) } catch { }
}
$icon = [System.Windows.Forms.NotifyIcon]::new()
$icon.Icon = [System.Drawing.SystemIcons]::Warning
$icon.Text = 'HomeLab health'
$icon.Visible = $true
$previous = @()
$lastReport = [datetime]::MinValue
$lastCatchUp = [datetime]::MinValue
$folderHandle = $null
if ($Target) {
    . (Join-Path $PSScriptRoot 'Get-HomeLabTaskSnapshot.ps1')
    try {
        $scheduler = New-Object -ComObject 'Schedule.Service'
        $scheduler.Connect()
        $folderHandle = $scheduler.GetFolder('\')
    } catch {}
}
try {
    while ($true) {
        $now = [datetime]::UtcNow
        $messages = @{}
        try {
            $body = Invoke-RestMethod -Uri ($Origin.TrimEnd('/') + '/api/lab/operations') -TimeoutSec 12
            if (-not $body.checked) { Start-Sleep -Seconds 45; continue }
            $age = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds() - $body.checked
            $failures = if ($age -gt 180) { @('Service checks stopped updating') } else {
                try {
                    $notifications = Invoke-RestMethod -Uri ($Origin.TrimEnd('/') + '/api/lab/notifications?delivery=desktop') -TimeoutSec 8
                    foreach ($item in $notifications) {
                        if ($item.id) { $messages["$($item.id)/$($item.opened)"] = $item.message }
                    }
                    @($messages.Keys)
                } catch {
                    @($body.checks | Where-Object state -eq 'fail' | ForEach-Object { $_.name })
                }
            }
            if ($folderHandle -and ($now - $lastReport).TotalSeconds -ge 120) {
                $lastReport = $now
                $payload = @{ tasks = @(Get-HomeLabTaskSnapshot $folderHandle) } | ConvertTo-Json -Depth 5 -Compress
                $payload | & ssh.exe -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=8 -o ServerAliveInterval=5 -o ServerAliveCountMax=2 $Target 'python3 -B ~/projects/homelab/operations.py receive-windows' 2>$null | Out-Null
            }
            if ($folderHandle -and $body.backup.catch_up_due -and ($now - $lastCatchUp).TotalMinutes -ge 15) {
                $lastCatchUp = $now
                try {
                    $task = $folderHandle.GetTask('HomeLab Backup')
                    if ($task.Enabled -and $task.State -eq 3) { $null = $task.Run($null) }
                } catch {}
            }
        } catch {
            $failures = @('HomeLab is unreachable')
        }
        $current = @($failures | Where-Object { $_ })
        $alerts = @($current | Where-Object { $_ -in $previous -and $_ -notin $reported })
        if ($alerts.Count) {
            $labels = @($alerts | ForEach-Object { if ($messages.ContainsKey($_)) { $messages[$_] } else { $_ } })
            $icon.ShowBalloonTip(10000, 'HomeLab service check failed', ($labels -join ', '), [System.Windows.Forms.ToolTipIcon]::Warning)
        }
        $retained = @(($reported + $alerts) | Where-Object { $_ -in $current } | Sort-Object -Unique)
        if (($retained -join '|') -cne ($reported -join '|')) {
            ConvertTo-Json -InputObject $retained -Compress | Set-Content -LiteralPath $statePath -Encoding UTF8
        }
        $reported = $retained
        $previous = $current
        for ($i = 0; $i -lt 45; $i++) {
            [System.Windows.Forms.Application]::DoEvents()
            Start-Sleep -Seconds 1
        }
    }
} finally {
    $icon.Dispose()
}
