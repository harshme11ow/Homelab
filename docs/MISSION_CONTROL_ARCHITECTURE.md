# Mission Control V2 architecture

[Implementation plan](../MISSION_CONTROL_V2_PLAN.md) · [Security](MISSION_CONTROL_SECURITY.md) · [Worker setup](WORKER_SETUP.md) · [User guide](MISSION_CONTROL_USER_GUIDE.md)

HomeLab's standard-library HTTP process remains the only application controller on HarshyPi. It binds to loopback behind the existing private port 8443 Tailscale Serve route. V2 is off unless enabled with `HOMELAB_MISSIONS_ENABLED=1`. Its console is at `/mission-control/orchestration/`. The existing Codex collector, SSH publisher, telemetry JSON, and `/mission-control/api/telemetry` are used as before. The execution worker is a separate foreground application.

## Storage and timing

The additive schema starts at SQLite `user_version=1` in `mission-control-v2.sqlite3` inside HomeLab's private state directory. WAL supports the mix of polling and writes. Foreign keys connect projects, missions, and attempts. Indexed tables store mission state, per-attempt leases, worker credentials as hashes, idempotent event IDs, queue settings, and a bounded audit trail.

The schema records an immutable base commit, repository identity and task options on submission. Dispatch orders eligible work by priority, scheduled time, and creation time. One active attempt is permitted per worker. A `BEGIN IMMEDIATE` claim assigns the lease and updates the mission in one transaction. Retrying the same claim nonce can retrieve an outstanding assignment. Finish receipts and event IDs protect against duplicate reports. Heartbeats determine availability and mostly remain in memory. The worker's report timestamp is checkpointed at most once every five minutes.

The worker renews a 45-second lease and tracks a local deadline. Missed leases become interrupted. A retry needs operator confirmation and creates a new attempt and directory. A late report cannot replace that attempt. Events are capped per attempt and retained for 30 days up to 30,000 entries. Set `HOMELAB_MISSIONS_EVENT_RETENTION_DAYS` to choose 1 to 90 days. Result previews are bounded to 96 KiB plus metadata. The review digest identifies the sanitized preview and includes the worker's hash of the original Git diff.

## HTTP API

Routes below are relative to `/api/mission-control/v2/`. All operations are bounded JSON requests. On HarshyPi, operator requests use the configured Tailscale owner and HomeLab administrator key. Worker requests use a separately enrolled bearer credential.

| Caller | Method and route | Purpose |
|---|---|---|
| Operator | GET `overview?before=<time>` | Worker and project inventory, queue state, usage summary, paged missions |
| Operator | GET `mission/<id>?after=<event>&result=0` | Mission, attempt metadata and incremental execution events |
| Operator | GET `usage?by=worker\|project\|model` | Observed 30-day usage aggregates |
| Operator | POST `workers`, `projects` | Enroll or administer a worker, or set an approved project and base |
| Operator | POST `missions`, `mission/<id>`, `queue` | Create a draft or mission, review or control the lifecycle, or pause dispatch |
| Worker | POST `worker/heartbeat`, `worker/claim` | Report readiness and acquire an eligible assignment |
| Worker | POST `worker/renew`, `worker/progress`, `worker/events`, `worker/finish` | Renew an attempt and report its state or result |
| Worker | POST `worker/cleanup` | Check eligibility for explicit local removal of one reviewed attempt |

The HTTP console polls while the tab is visible. Mission details use a sequence cursor, and result previews are fetched when a new review digest appears. The worker limits output in memory and sends normalized events. The CLI uses its ephemeral execution mode so V2 usage and the passive rollout collector do not both count the same task.

## Migration and deployment

Stage a copy using the loopback instructions in the worker guide. Run Python regression tests on the candidate and verify the original telemetry route alongside it. Keep the existing Pi service, Serve route, scan preference, and backup repository active. Activating this feature on HarshyPi requires explicit approval.

For an approved install, make a verified copy of the current source and HomeLab state before replacing files. Copy the tested source and web assets, including all `mission_*.py` modules. Keep the current Python service account and environment file. Set `HOMELAB_MISSIONS_ENABLED=1`, the exact private `HOMELAB_ORIGIN`, the existing `HOMELAB_ADMIN_LOGIN`, and optionally `HOMELAB_MISSIONS_DAILY_LIMIT`. Omit `HOMELAB_MISSIONS_DEV` on HarshyPi. Restart HomeLab and verify that the console, passive telemetry, Job Scout link and Operations page are available. Check a new SQLite database with `PRAGMA quick_check` and verify a first enrollment before dispatch.

On the current HarshyPi user-service installation, update `~/.config/homelab/server.env` and use `systemctl --user restart homelab.service` followed by `systemctl --user is-active homelab.service`. The first enabled start creates the database in `~/.local/state/homelab/` unless the state directory is configured elsewhere. The same restart command applies after rolling back the flags or files. Use an isolated stage to verify a V2 state backup before relying on it during recovery.

Pause dispatch and cancel or reconcile active tasks before rolling back. Clear the V2 enablement flag or restore the previous source, then restart HomeLab. Preserve the new database and worker directories. Use SQLite's backup API for a consistent snapshot of V2 data. Copying only a live main SQLite file can omit committed changes still in WAL. Worker credentials can be revoked or rotated after restoring an old controller snapshot.
