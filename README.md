# HomeLab

HomeLab is a private Tailscale portal for Job Scout, H/R Mission Control, and live Raspberry Pi telemetry. It runs on Raspberry Pi OS with Python 3.10+ and the standard library. The browser loads all assets from the Pi.

Set `JOB_SCOUT_URL` to your Job Scout instance to enable its link. Mission Control defaults to **Open locally**, which opens the Codex telemetry server on the computer you're browsing from. Set `MISSION_CONTROL_URL` to its private tailnet address when you have one.

## Install on Raspberry Pi OS

Copy `server.py`, `telemetry.py`, `web/`, and `deploy/` to the Pi. Run these commands from that directory on the Pi.

```bash
sudo install -d -m 0755 /opt/homelab/web
sudo install -m 0644 server.py telemetry.py /opt/homelab/
sudo install -m 0644 web/index.html web/app.css web/app.js web/pi-hero.webp /opt/homelab/web/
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

## Configure links and telemetry

To override the defaults, install `deploy/server.env.example` as `/etc/homelab/server.env`, edit it, and restart HomeLab.

| Setting | Purpose |
| --- | --- |
| `JOB_SCOUT_URL`, `MISSION_CONTROL_URL` | App links. Use a full HTTP(S) URL or a root-relative path. An empty value disables the link. A loopback link opens on the visitor's computer. |
| `HOMELAB_DISK_PATH` | Filesystem to measure. Defaults to `/`. |
| `HOMELAB_POWER_FILE` | Optional path to a readable power sensor file containing a numeric value in microwatts. |
| `HOMELAB_PORT` | Loopback port. Defaults to `8787`. Update the corresponding Tailscale Serve target if it changes. |

CPU usage, memory, storage, temperature, and uptime refresh every five seconds. The CPU chart holds the latest five minutes of samples in memory. Total runtime adds the current boot to previously tracked boots. Peak runtime is the longest tracked boot. Tracking starts with the first observed boot, and the service saves its runtime state under `/var/lib/homelab` every minute and on clean shutdown.

A configured power meter takes precedence. On Raspberry Pi 5, HomeLab can also estimate power from the PMIC rails. That estimate covers the measured rails and excludes USB draw and other loads powered directly by 5 V. The card displays an unavailable state when the host has no readable power source. [Raspberry Pi power telemetry documentation](https://www.raspberrypi.com/documentation/computers/os.html#pmic_read_adc-channel)

For development, run `python3 server.py` and open `http://127.0.0.1:8787/`. On Windows, `py -3 server.py` serves the dashboard with Pi readings marked unavailable.
