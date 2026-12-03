$HomeLabTaskNames = @('HomeLab Backup','HomeLab Health Alerts','HomeLab Mission Control Sync','HomeLab Shared Projects Sync')

function ConvertTo-HomeLabTimestamp([datetime] $Time) {
    if ($Time.Year -gt 2000) {
        ([DateTimeOffset] $Time).ToUnixTimeSeconds()
    } else {
        $null
    }
}

function Get-HomeLabTaskSnapshot($Folder) {
    $events = @()
    try {
        $events = @(Get-WinEvent -FilterHashtable @{
            LogName='Microsoft-Windows-TaskScheduler/Operational'; Id=100,102
            StartTime=(Get-Date).AddDays(-7)
        } -MaxEvents 300 -ErrorAction Stop | ForEach-Object {
            $xml = [xml]$_.ToXml()
            $fields = @{}
            foreach ($entry in $xml.Event.EventData.Data) { $fields[$entry.Name] = [string]$entry.'#text' }
            if ($fields.TaskName -and $fields.TaskName.TrimStart('\') -in $HomeLabTaskNames -and $fields.InstanceId) {
                [pscustomobject]@{ Task=$fields.TaskName.TrimStart('\'); Id=$_.Id
                    Instance=$fields.InstanceId; Time=$_.TimeCreated }
            }
        })
    } catch {}
    foreach ($name in $HomeLabTaskNames) {
        try {
            $registered = $Folder.GetTask($name)
            $state = @('unknown','disabled','queued','ready','running')[[int]$registered.State]
            $last = ConvertTo-HomeLabTimestamp $registered.LastRunTime
            $duration = $null
            if ($state -eq 'running' -and $last) {
                $duration = [Math]::Max(0, [DateTimeOffset]::UtcNow.ToUnixTimeSeconds() - $last)
            } else {
                $end = $events | Where-Object { $_.Task -eq $name -and $_.Id -eq 102 } | Select-Object -First 1
                $start = $events | Where-Object { $_.Instance -eq $end.Instance -and $_.Id -eq 100 } | Select-Object -First 1
                if ($start -and $end -and $last -and [Math]::Abs((ConvertTo-HomeLabTimestamp $start.Time) - $last) -le 5) {
                    $duration = [Math]::Round(($end.Time - $start.Time).TotalSeconds, 1)
                }
            }
            @{ name=$name; state=$state; last=$last; next=(ConvertTo-HomeLabTimestamp $registered.NextRunTime)
               duration=$duration; missed=[long]$registered.NumberOfMissedRuns; code=[long]$registered.LastTaskResult }
        } catch {
            @{ name=$name; state='unavailable' }
        }
    }
}
