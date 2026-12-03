# HomeLab Operations

The Operations page reads the Pi's system and user systemd service and timer state, Pi-hole's existing cron jobs, and the four existing HomeLab Windows tasks. The existing Windows health task reports bookkeeping over the existing SSH connection. A stale report retains the last observed state with a stale flag. No Windows scheduling state is inferred while the PC is unavailable.

Systemd provides execution times, runtime, CPU counters and automatic restart counts. CPU is the change in cumulative CPU time divided by elapsed time, in percent of a single core. Memory uses cgroup accounting where the kernel exposes it and summed resident process memory otherwise. RSS may count shared pages in multiple processes and across nested systemd units. Observed CPU and memory peaks are checkpointed every 15 minutes. VS Code Server is discovered by its executable or entrypoint and measured as a process tree when present.

Completed Windows durations use matching Scheduler start and completion events when that log is available. Running task durations use their reported start times. The backup worker records its own duration. Scheduler miss counts and observed overdue Pi timers are displayed separately. A Pi timer managed outside the monitoring window may have no observable missed execution. A missing value appears as a dash.

The activity timeline combines the existing reboot, firmware and health records with observed executions, failures from the system journal, recoveries, backup status, scraper refreshes, administrative actions, and recorded deployments. It retains 30 days and caps new operation events at 5,000 entries. Journal entries use fixed summaries for recognized warnings, without copying command output or raw service logs. The deployment command records a verified installation:

```bash
python3 -B ~/projects/homelab/operations.py record-deployment
```

## Controlled actions

Set `HOMELAB_ORIGIN` to the exact private Tailscale HTTPS URL and `HOMELAB_ADMIN_LOGIN` to the authorized Tailscale Serve login in the HomeLab environment file. Create an administrator key as the Pi service owner from a private terminal:

```bash
umask 077
python3 -c 'import secrets; print(secrets.token_urlsafe(32))' > ~/.local/state/homelab/operations-admin.key
```

Enter the key on the Operations page. Restart requests and alert acknowledgments require the exact origin, the configured Serve login, and the key. The browser keeps the key in its password field for the current page. Only HomeLab and HomeLab Syncthing user units accept restart requests, with a one-minute cooldown. Requested and rejected administrative actions and File Drop removals appear in the bounded timeline. HomeLab runs under its existing user account without a new sudo or shell endpoint.

## Notifications

Place optional settings in `~/.local/state/homelab/operations-settings.json`. Defaults include a 45-minute verification grace period after the daily backup slot, a 10-minute Windows report timeout, and a 45-minute notification delivery cooldown. The resource thresholds are 90% of one CPU core or 160 MiB for three consecutive observations on the monitored applications.

```json
{
  "backup_grace_minutes": 45,
  "windows_stale_minutes": 10,
  "cooldown_minutes": 45,
  "cpu_warning_percent": 90,
  "rss_warning_mib": 160,
  "consecutive_checks": 3,
  "desktop_minimum": "warning",
  "severity": {"backup:overdue": "critical"}
}
```

Conditions have stable IDs. One active occurrence is kept until the condition recovers, and acknowledging it suppresses delivery for that occurrence. A recurrence gets a new opening timestamp after recovery. The Windows listener polls `/api/lab/notifications?delivery=desktop`, deduplicates on alert ID plus opening timestamp, and retains its HomeLab reachability checks. Its original task and schedule remain in use. If a previous install lacked its SSH target, re-register this task with the existing origin and `-Target harshypi`. Its catch-up logic invokes the registered backup task when the verification window has passed and the task is ready.

A future mobile adapter can poll the same authenticated model, apply a severity threshold and cooldown, and use the alert ID and opening timestamp as the delivery ID. Keep any subscriptions and delivery credentials outside the public source tree. This release delivers in-app and Windows desktop alerts locally.

## Installable portal

On supported browsers, install HomeLab from the browser menu while connected over Tailscale. The worker caches the branded offline page and static assets. APIs, uploads, downloads, administrative responses and live pages continue to be fetched from HarshyPi.
