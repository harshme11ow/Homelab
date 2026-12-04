# Set up the first Windows worker

Use a regular PowerShell terminal. Install or locate Python 3.10+, Git, and a supported Codex CLI on the worker. The worker supports the existing ChatGPT login. Enter secrets only into the local worker prompt or the private HomeLab console.

1. Open Mission Control V2 through the configured private origin. Unlock it with the HomeLab administrator key. In **Workers**, enroll an ID such as `desktop` and retain the credential for immediate use. Rotation is available in the same view.
2. In **Projects**, enter a logical project ID, HTTPS remote, chosen base commit, and the authorized worker ID. From the approved local repository, use `git remote get-url origin` and `git rev-parse HEAD` to get the exact values. Each worker can point the logical ID at a different local path.
3. Copy `deploy/mission-worker.example.json` to a private local file. Set the controller origin, paths to the installed Codex executable and its local home, and the exact Git paths and remote URLs. Create the separate empty workspace directory. Leave MXC selected on supporting Windows machines.
4. Run diagnostics, then start the worker in the foreground. Enter the worker credential at the prompt.

```powershell
$python = Join-Path $env:LOCALAPPDATA 'Programs/Python/Python313/python.exe'
$config = 'C:\path\to\mission-worker.json'
& $python -B .\mission_worker.py diagnose --config $config
& $python -B .\mission_worker.py run --config $config
```

The equivalent wrappers are `deploy/Test-MissionWorker.ps1`, `deploy/Start-MissionWorker.ps1`, and `deploy/Stop-MissionWorker.ps1`. Pass `-Python` with the verified interpreter path and `-Config` with the private file. Use the existing periodic telemetry collector independently.

To stop, use `python -B mission_worker.py stop --config <file>` from another terminal. This writes a stop marker in the worker's own workspace root. The running worker stops assigning new tasks and cancels its owned active process. To unregister, stop the worker and revoke its credential in **Workers**. As an optional startup configuration, create a Windows Startup shortcut that opens the foreground worker command at sign-in and prompts for its credential. Automatic startup is not installed by these scripts.

## Loopback staging on Windows

Use a fresh staging directory. The existing HomeLab operations tests use an IANA time-zone database. If the Windows Python install lacks one, set `PYTHONTZPATH` to a test data directory containing `America/New_York`, or use an existing Python environment with `tzdata`.

```powershell
$python = Join-Path $env:LOCALAPPDATA 'Programs/Python/Python313/python.exe'
$stage = Join-Path $env:TEMP ('homelab-mission-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $stage | Out-Null
$bytes = [byte[]]::new(32)
$random = [Security.Cryptography.RandomNumberGenerator]::Create()
try { $random.GetBytes($bytes) } finally { $random.Dispose() }
$key = [Convert]::ToBase64String($bytes)
Set-Content -LiteralPath (Join-Path $stage 'operations-admin.key') -Encoding Ascii -Value $key
$env:HOMELAB_STATE_DIR = $stage
$env:HOMELAB_ORIGIN = 'http://127.0.0.1:8789'
$env:HOMELAB_MISSIONS_ENABLED = '1'
$env:HOMELAB_MISSIONS_DEV = '1'
Write-Host 'Use $key from this terminal as the staging administrator key.'
& $python -B .\server.py --port 8789
```

Open `http://127.0.0.1:8789/mission-control/orchestration/` from the same PC. Use a separate disposable repository and non-production URL. Add a dummy HTTPS origin such as `https://example.test/mission/fixture.git`; the worker fetches the pinned commit from the local checkout. In the worker config set the controller to `http://127.0.0.1:8789` and map the disposable repo. Start the worker with `--mock` to exercise the lifecycle without a model request. The console labels that worker and its result as development mock. For a deliberate small real test, use `--development --once` with an authenticated CLI and queue one small disposable mission.

```powershell
$fixture = Join-Path $env:TEMP ('mission-fixture-' + [guid]::NewGuid().ToString('N'))
git init -b main $fixture
Set-Content -LiteralPath (Join-Path $fixture 'README.txt') -Value 'Disposable fixture' -Encoding Ascii
git -C $fixture remote add origin https://example.test/mission/fixture.git
git -C $fixture add README.txt
git -C $fixture -c user.name='Mission Fixture' -c user.email='fixture@example.test' commit -m 'Initial fixture'
git -C $fixture rev-parse HEAD
```

Register that commit and repository URL under a staging project ID. Give the worker an independent workspace directory outside `$fixture`. From the HomeLab root, run `& $python -B .\mission_worker.py run --config $config --mock` in a separate terminal. After the mock pass, stop it and run `& $python -B .\mission_worker.py diagnose --config $config --development` before a real test. Use the development mode prompt `Create acceptance.txt containing one line, Mission Control verification.` Start `& $python -B .\mission_worker.py run --config $config --development --once` after the mission is queued.
