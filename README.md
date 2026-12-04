# HomeLab

HomeLab is a private Tailscale portal for Job Scout, H/R Mission Control, and live Raspberry Pi telemetry. Both app links are on the homepage and at `/apps/`. The full dashboard lives at `/telemetry/`. HomeLab runs on Raspberry Pi OS with Python 3.10+ and the standard library.

The Apps page also links to Operations, Telemetry History, Private File Drop, Shared Project Folder, and DNS Filtering. The file drop stores files under the service state directory and limits uploads to 64 MiB each and 1 GiB total. The history collects one sample per minute and shows 24 hours or 7 days of data gathered since installation. See [Operations](docs/operations.md), [backups and restore](deploy/Backups.md), and [Syncthing and DNS setup](docs/syncthing-and-dns.md).

Local Downloads lives at `/downloads/`. To offer JobScout Fill, place a ZIP of the extension in the service state directory as `downloads/JobScout-Fill.zip` and restart HomeLab. Put `manifest.json` at the root of the archive along with the extension's popup, options, scripts, and icons. The Pi user service reads `~/.local/state/homelab/downloads/`.

Set `JOB_SCOUT_URL` to your Job Scout instance to enable its link. HomeLab links to `/mission-control/` when the Mission Control assets are installed. `MISSION_CONTROL_URL` can point to a different private instance.

## Install on Raspberry Pi OS

Copy the project to the Pi. Run these commands from that directory on the Pi.

```bash
sudo install -d -m 0755 /opt/homelab/web
sudo install -m 0644 server.py telemetry.py pi_details.py mission_*.py lab_tools.py operations.py service_inventory.py /opt/homelab/
sudo install -m 0644 web/*.html web/*.css web/*.js web/*.woff2 web/*.png web/*.webmanifest /opt/homelab/web/
sudo install -m 0644 deploy/homelab.service /etc/systemd/system/homelab.service
sudo systemctl daemon-reload
sudo systemctl enable --now homelab.service
curl -fsS http://127.0.0.1:8787/api/telemetry
```

Check the existing Serve and Funnel routes, then choose an unused HTTPS port for HomeLab. The example uses `8443` so an existing app on port `443` can keep its URL.

```bash
sudo tailscale serve status
sudo tailscale funnel status
sudo tailscale serve --bg --https=8443 8787
```

Use the tailnet-only URL printed by Serve. The Python service listens on loopback, and Tailscale terminates HTTPS and applies your tailnet access rules. To remove the HomeLab route, run `sudo tailscale serve --https=8443 off`. [Tailscale Serve command reference](https://tailscale.com/docs/reference/tailscale-cli/serve)

After updating the installed files, run `sudo systemctl restart homelab`. Check `sudo journalctl -u homelab -n 40 --no-pager` if the service fails to start.

## Run under the Pi user account

As an alternative to the system service, copy the project to `~/projects/homelab`, then run these commands as the Pi user. This variant keeps runtime data under `~/.local/state/homelab` and reads optional settings from `~/.config/homelab/server.env`.

```bash
mkdir -p ~/.config/systemd/user
install -m 0644 ~/projects/homelab/deploy/homelab-user.service ~/.config/systemd/user/homelab.service
systemctl --user daemon-reload
systemctl --user enable --now homelab.service
```

Enable lingering to let the user service start at boot and continue after sign-out. Adding the Tailscale route may also require sudo.

```bash
sudo loginctl enable-linger "$USER"
sudo tailscale serve --bg --https=8443 8787
```

## Mission Control on the tailnet

With the Pi user service, copy `index.html`, `styles.css`, `app.js`, and `favicon.png` from the existing H/R Mission Control `web/` directory to `~/.local/state/homelab/mission-control-web/` on the Pi. Restart HomeLab with `systemctl --user restart homelab`. The dashboard and its read-only API use HomeLab's existing Tailscale HTTPS route.

Run the publisher on the computer that writes the Codex session logs. From the HomeLab checkout, use the existing Mission Control `monitor.py` and a verified SSH target for the Pi.

```powershell
py -3 .\publish_mission_control.py --monitor 'C:\path\to\HR-Codex-Telemetry\monitor.py' --target your-pi-ssh-alias --once
```

Omit `--once` to sync every 15 seconds. To start the publisher at Windows sign-in, run `deploy/Enable-MissionControlSync.ps1` with `-Monitor`, `-Target`, and `-Python` pointing to your existing collector, verified SSH target, and installed `pythonw.exe`. The publisher sends the dashboard's redacted metrics over SSH. The Pi keeps the latest snapshot and marks it stale if sync stops.

Mission Control V2 adds a separately enabled execution console at `/mission-control/orchestration/`. See the [architecture](docs/MISSION_CONTROL_ARCHITECTURE.md), [security model](docs/MISSION_CONTROL_SECURITY.md), [worker setup](docs/WORKER_SETUP.md), and [user guide](docs/MISSION_CONTROL_USER_GUIDE.md). Starting a worker is independent of the read-only publisher.

## Configure links and telemetry

To override the defaults, install `deploy/server.env.example` as `/etc/homelab/server.env`, edit it, and restart HomeLab.

| Setting | Purpose |
| --- | --- |
| `JOB_SCOUT_URL`, `MISSION_CONTROL_URL` | App links. Use a full HTTP(S) URL or a root-relative path. An empty value disables the link. A loopback link opens on the visitor's computer. |
| `HOMELAB_DISK_PATH` | Filesystem to measure. Defaults to `/`. |
| `HOMELAB_POWER_FILE` | Optional path to a readable power sensor file containing a numeric value in microwatts. |
| `HOMELAB_PORT` | Loopback port. Defaults to `8787`. Update the corresponding Tailscale Serve target if it changes. |

Host readings refresh every five seconds. CPU usage, temperature, and per-device disk and network throughput charts hold the latest five minutes of samples in memory. Device byte, packet, and operation counters accumulate since boot or device initialization. The service checks systemd status every 30 seconds. The dashboard reports unavailable readings when the kernel, firmware, or service permissions don't expose them.

Total runtime adds the current boot to previously tracked boots. Peak runtime is the longest tracked boot. Tracking starts with the first observed boot, and the service saves its runtime state under `/var/lib/homelab` every minute and on clean shutdown.

The telemetry API can report power from a configured meter or a Raspberry Pi 5 PMIC rail estimate. The estimate covers the measured rails and excludes USB draw and other loads powered directly by 5 V. The API reports `null` when the host has no readable power source. [Raspberry Pi power telemetry documentation](https://www.raspberrypi.com/documentation/computers/os.html#pmic_read_adc-channel)

For development, run `python3 server.py` and open `http://127.0.0.1:8787/`. On Windows, `py -3 server.py` serves the dashboard with Pi readings marked unavailable.
