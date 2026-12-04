# Mission Control V2 user guide

## Dispatch and review a mission

1. Open **Workers** and confirm that your preferred worker shows a fresh online heartbeat. Register the repository on **Projects** and add the same project ID to the worker's local config.
2. On **Missions**, enter a title and prompt. Choose a project, execution mode, optional worker, priority, runtime, and optional run-after time. Analysis, review, and maintenance use read-only repositories. Development uses an isolated writable checkout. Save a draft or choose **Confirm dispatch**.
3. Open the mission detail. Follow the chronological events, filter or copy the sanitized view, or pause display updates. To stop execution use **Cancel**. A confirmed cancellation shows the worker's acknowledgment. An expired lease yields **Interrupted**.
4. On **Reviews**, inspect the original prompt, observed results, and diff. Approve, reject, or request a revision. A revision creates a separate draft at the original approved base. Each attempt has its own branch and local directory. Inspect the complete worker-local diff if the preview reached its limit.
5. To remove a reviewed local workspace, use its exact attempt ID. The controller permits cleanup after approval or after archival of a terminal mission. For example:

```powershell
& $python -B .\mission_worker.py cleanup --config $config --attempt <attempt-id> --confirm
```

Development ends at local review. A review decision has no effect on deployment or GitHub. **Settings** can pause dispatch or lock the console. **History** includes archived missions. **Usage** groups measured results by worker, project, or configured model. An unavailable figure is shown as a dash. Test results depend on observed events from the CLI.

## Verify the initial lifecycle

From the HomeLab root, run `python -B -m unittest discover -s tests -v` and `node --check web/mission-v2.js`. The HTTP regression fixture runs an actual mock worker, local Git fetch, work isolation, queue and durable review. It changes only a disposable repository and verifies that an unsaved edit in the reference checkout survives.

Follow the loopback [worker setup](WORKER_SETUP.md) for a manual pass. With a development fixture worker online, submit a task to create a single small file. Watch it enter the queue, be assigned, and reach review. Inspect a new file in the diff and verify the reference checkout's status is unchanged. Restart the staged HomeLab process with the same staged state directory and verify the mission and review are still present. Check an ordinary HomeLab page and the passive telemetry route separately.

## Troubleshooting

- An offline worker needs a fresh successful heartbeat. Check the private origin, the local SSH-independent Tailscale connection, and the worker credential. A revoked credential requires re-enrollment or rotation.
- A degraded worker reports authentication or resource readiness details. Run diagnostics from a regular terminal and verify Codex reports ChatGPT login. Some sandbox implementations require local preparation.
- A queued mission can wait for its scheduled time, a worker with the matching local project mapping, a cooldown, or the operator to resume dispatch.
- An interrupted mission may retain work on the worker. Inspect its attempt directory and ensure its process stopped before approving a retry. The retry uses a separate workspace.
- If test evidence is unavailable, inspect the worker-local checkout and run the project's verification yourself before approval. Terminal summaries omit raw command arguments and output.
