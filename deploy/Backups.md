# HomeLab backups

The Windows **HomeLab Backup** task copies a private archive from the Pi over SSH every day at 4:15 a.m. The task runs under the signed-in Windows account. Each successful run reads its new snapshot back from the encrypted Restic repository and compares the restored bytes to the source. If it includes Job Scout, it also checks the restored database with SQLite. Task Scheduler runs missed starts when available. The HomeLab Windows health task also starts the same backup task on reconnect when the Pi reports an overdue verification. The backup task rejects overlapping starts.

The archive includes HomeLab source, configuration, runtime totals, installed downloads, and Mission Control web assets. Live Codex telemetry, File Drop contents, and telemetry samples can be backed up separately according to their retention needs. The encrypted Windows repository is under `%LOCALAPPDATA%\HomeLab\Backups`, with the password file beside the repository. Keep that password file private and include it in your recovery plan.

## Finish enabling Job Scout backups

From an administrator-capable SSH session on the Pi, run this once as the user that runs HomeLab.

```bash
sudo bash ~/projects/homelab/deploy/setup-job-scout-backup-export.sh "$USER"
```

The installer copies and checks the latest existing daily Job Scout snapshot, then publishes a read-only SQLite export at `/var/lib/homelab-job-scout-export/jobs.sqlite3`. Its timer refreshes the export daily at 3:45 a.m. Eastern. On Windows, `Start-ScheduledTask -TaskName 'HomeLab Backup'` takes a new backup on demand. A successful full backup shows a verified restore and confirms that Job Scout is included.

## Restore a snapshot to a separate folder

From the Windows HomeLab checkout, run the following to inspect snapshots and verify a restore. Use the desired snapshot ID in place of `latest` to restore an older version.

```powershell
$BackupRoot = Join-Path $env:LOCALAPPDATA 'HomeLab\Backups'
$Restic = Join-Path (Get-Location) '.homelab\backup\bin\restic.exe'
$RestoreFolder = Join-Path (Get-Location) '.homelab\restore-review'
& $Restic -r (Join-Path $BackupRoot 'repository') --password-file (Join-Path $BackupRoot 'repository-password') snapshots
& $Restic -r (Join-Path $BackupRoot 'repository') --password-file (Join-Path $BackupRoot 'repository-password') restore latest --target $RestoreFolder --verify
```

The restored `homelab.tar` contains the files under their original relative paths and the Job Scout SQLite export if one was available. Extract into a separate folder for inspection. Restoring database data to production requires stopping the Job Scout web and scheduled services first.

## Restore the server on a replacement Pi

1. Retain the encrypted Restic repository, its password file, the last usable Pi image or hardware, and the Job Scout source. Run the verified restore above on Windows. In the review folder check the archive entries with `tar -tf homelab.tar`. Extract it into a fresh directory. Check the Job Scout SQLite export with `sqlite3 jobs.sqlite3 "PRAGMA integrity_check;"` and select a snapshot returning `ok`.
2. Install 64-bit Raspberry Pi OS and Tailscale. Enroll the replacement in your tailnet and confirm SSH access and the new host key from a trusted local console. Keep the old node registered until the new portal can be reached. If the Pi gets a new tailnet name or IP, update the Windows SSH alias and the PC-specific Pi-hole resolver only after verifying each endpoint.
3. Restore `projects/homelab` under the Pi owner account. Restore its saved configuration to `~/.config/homelab` and the runtime totals, Mission Control web assets, and downloads to `~/.local/state/homelab`. Ensure the private configuration and state directories are owned by that account with mode `0700`. Use the README to install and start the user service, enable lingering, and configure the tailnet HTTPS route. Recreate the Operations admin key on the replacement.
4. Deploy Job Scout using its Pi recovery guide. Stop its web service and scheduling timers before replacing its new database. Save a copy of that database, install the verified SQLite export with the Job Scout service account as owner, and keep any stale WAL or SHM files from the replacement database apart from the restored copy. Start the web service and restore the previously recorded timer settings and automatic scan preference. Confirm access to saved jobs and application tracking. Reinstall the HomeLab Job Scout export timer.
5. Reinstall Syncthing and Pi-hole from the HomeLab deployment files. Re-pair Windows with Syncthing if its device identity changed and use the Windows Shared Projects folder as the known-good copy. Restore independently exported Pi-hole settings or reapply the blocklists, groups and DNS settings used by the lab. Confirm DNS and the HTTPS sign-in before pointing Windows back at the resolver.
6. Repoint and verify the existing Windows backup, health, Mission Control publisher, and Syncthing schedules. Test the portal, extension ZIP, Mission Control feed, Job Scout, file transfer, DNS, and Syncthing. Start a fresh Restic backup and check that Operations shows a verified restore with Job Scout included.

The Restic archive covers the files listed above. Retain separate copies of File Drop data and historical telemetry if those need to survive a rebuild. Full Pi-hole and Syncthing configuration, the Job Scout deployment configuration, operating-system settings, SSH host keys, and Tailscale credentials require their own recovery copies. Save service configuration and credentials in a private location.
