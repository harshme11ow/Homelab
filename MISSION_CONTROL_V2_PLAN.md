# H/R Mission Control V2.0

## Existing architecture

HomeLab serves Python standard-library HTTP on HarshyPi loopback port 8787. Persistent Tailscale Serve exposes it privately on port 8443. The owner-authorized Operations endpoints combine an exact origin, Tailscale Serve identity, and a private local key. The Pi already runs an internal operations collector and SQLite telemetry history.

Mission Control serves the existing H/R assets below `/mission-control/`. Windows reads Codex rollout files with the separate collector and publishes redacted snapshots over SSH. The receiver validates and atomically replaces a JSON snapshot. This passive telemetry route and publisher are independent of execution. Job Scout has its own service, database, and scheduler.

The HomeLab checkout was clean at the start. There is no applicable `AGENTS.md` in HomeLab or its parent directories. The adjacent Codex-Telemetry checkout has its own instructions governing passive collection and is read-only for this upgrade. Initial Pi observation recorded an ARM64 host, 904 MiB visible RAM, and 394 MiB available while existing services were active.

The installed Windows Codex CLI reported `0.173.0-alpha.4.1` and ChatGPT authentication. Its help exposes JSONL, stdin prompts, read-only and workspace-write sandboxes, config overrides, approval policy, and ignored user config. Hooks are a supported feature and can be disabled explicitly. The release adapter checks support and local login before claiming work. [Codex non-interactive mode](https://learn.chatgpt.com/docs/non-interactive-mode) · [Codex CLI reference](https://learn.chatgpt.com/docs/developer-commands?surface=cli)

## Implementation

1. Add a guarded orchestration view and API to the existing HomeLab listener. Create a separate, versioned SQLite database for projects, workers, missions, execution attempts, events, and the audit trail. WAL, bounded operations, incremental event reads, sparse metadata writes, and expiring in-memory heartbeat timestamps limit Pi load.
2. Add a Windows-compatible outbound worker. Both controller and worker allowlist projects. Submission pins a commit from the project registration. A detached, independent repository under the worker's task directory holds each unique attempt. Protect the user's original checkout, block repository hooks and untrusted execution configuration, and keep worker credentials in supervisor memory.
3. Dispatch one lease per worker by default, in priority order after the scheduled time. Fence writes with attempt and worker identity. A missed lease becomes interrupted and cannot be claimed again without a new explicit decision. Cancellation stops the owned process tree. Tests start with a deterministic worker and a disposable repository.
4. Add an H/R overview, worker and project controls, mission creation and detail, and a review view. Use the current colors, typography, page layout, and navigation. Show measured session events and usage without double-counting the independent telemetry collector.
5. Collect bounded, sanitized changes and final result data for human review. Approval binds the attempt to the reviewed result digest. GitHub publication, recurring automations, and multi-stage workflows are future work.

## Verification and rollout

Run the existing HomeLab regression suite plus tests for authenticated task and worker endpoints, idempotency, lease contention and expiry, cancellation, sanitized event delivery, isolated checkout, and review binding. Exercise HTTP through a loopback staging configuration and a disposable Git repository. Check desktop and phone browser layouts. Run one small real worker task only with an authenticated CLI, supported sandbox, and a disposable repository.

Production rollout requires explicit approval. Enable V2 in a separate HomeLab configuration after staging passes and keep a consistent copy of its new database. Roll back by disabling V2 and restoring the previous application source. The original passive telemetry files and database are outside the V2 migration. Workspaces already created on workers remain available for inspection.

## Known boundaries

The first release runs a single agent per mission and keeps results local for review. Native CLI approvals, account credit estimates, attachments, external delivery, and GitHub publication require later work. Initial workers run interactively with a worker token entered locally. Use a separate low-privilege Windows account or VM for repositories or code you do not trust. The application's repository isolation and the Codex sandbox complement OS isolation.

## Verification checkpoint

- The 22-test HomeLab suite passed on Windows and on Pi staging. The HTTP fixture covered a lost completion response, worker restart and idempotent receipt replay, approval, and cleanup. Headless Chromium unlocked the staged console and tested all eight main views and a populated review at 320, 390, and 1280 CSS pixels.
- A real ChatGPT-authenticated Windows Codex worker passed its MXC write probe and created one file in a disposable Git checkout. Twelve execution events and a one-file diff reached review. The reference checkout retained its uncommitted edit. Approving the reviewed attempt and reopening SQLite preserved the decision.
- A 35-second idle sample on HarshyPi measured 33.7 MiB RSS and 1.28% of one core with V2 enabled. A separate staging process with V2 disabled used 31.9 MiB and 2.16%. The production process measured 34.9 MiB and 4.29% in that window. These are spot measurements with existing background collectors active.
- Staging used private loopback. The production source, Tailscale routes, Job Scout automatic scanning, and passive Windows telemetry were outside the rollout. The next deployment milestone is an explicitly authorized private canary with one worker, followed by verification of the production Tailscale identity path and a restore drill for the new SQLite database.
