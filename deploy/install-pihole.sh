#!/usr/bin/env bash
set -euo pipefail
umask 077

if (( EUID != 0 )) || [[ -z ${SUDO_USER:-} || $SUDO_USER == root ]]; then
    printf '%s\n' 'Run this script through sudo from the HomeLab owner account.' >&2
    exit 1
fi

owner_home=$(getent passwd "$SUDO_USER" | cut -d: -f6)
state_dir="$owner_home/.local/state/homelab"
test -d "$state_dir"
resolver=$(tailscale ip -4)
node=$(tailscale status --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))')
[[ "$node" =~ ^[a-zA-Z0-9.-]+\.ts\.net$ ]]
python3 -c 'import ipaddress,sys; ipaddress.IPv4Address(sys.argv[1])' "$resolver"
admin_url="https://$node:10443/admin/"

if systemctl is-active --quiet systemd-resolved || systemctl is-active --quiet lighttpd; then
    printf '%s\n' 'An existing resolver or web service needs review before the Pi-hole installer can run.' >&2
    exit 1
fi
if [[ -n $(ss -H -lntu '( sport = :53 or sport = :8086 or sport = :10443 )') ]]; then
    printf '%s\n' 'An existing listener is using the DNS, Pi-hole web, or Tailscale HTTPS port.' >&2
    exit 1
fi
tailscale serve status --json | python3 -c '
import json, sys
status = json.load(sys.stdin) or {}
if "10443" in (status.get("TCP") or {}):
    raise SystemExit("An existing Tailscale route is using HTTPS port 10443.")
'
if [[ -e /etc/pihole ]] || command -v pihole >/dev/null; then
    printf '%s\n' 'Pi-hole state already exists. Review it before running a fresh install.' >&2
    exit 1
fi

installer=$(mktemp /tmp/homelab-pihole.XXXXXXXX)
trap 'rm -f -- "$installer"' EXIT
curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
    --connect-timeout 15 --max-time 120 --output "$installer" https://install.pi-hole.net
bash -n "$installer"

# Preseed Pi-hole v6 so its DNS listener is scoped before the first start.
install -d -m 0755 /etc/pihole
cat > /etc/pihole/pihole.toml <<EOF
[dns]
upstreams = ["9.9.9.9", "149.112.112.112"]
interface = "tailscale0"
listeningMode = "BIND"

[dns.blocking]
mode = "NULL"

[dhcp]
active = false

[ntp.ipv4]
active = false

[ntp.ipv6]
active = false

[ntp.sync]
active = false

[webserver]
domain = "$node"
port = "127.0.0.1:8086"
EOF
chmod 0640 /etc/pihole/pihole.toml

install -d -m 0755 /etc/systemd/system/pihole-FTL.service.d
cat > /etc/systemd/system/pihole-FTL.service.d/homelab-tailnet.conf <<'EOF'
[Unit]
Wants=tailscaled.service
After=tailscaled.service

[Service]
ExecStartPre=/usr/bin/timeout 30s /usr/bin/bash -c 'until /usr/sbin/ip -4 addr show dev tailscale0 2>/dev/null | /usr/bin/grep -q inet; do sleep 1; done'
EOF
chmod 0644 /etc/systemd/system/pihole-FTL.service.d/homelab-tailnet.conf
(umask 022; DEBIAN_FRONTEND=noninteractive bash "$installer" --unattended)

install -d -m 0700 /root/.config/homelab
password_file=/root/.config/homelab/pihole-admin-password
python3 -c 'import secrets; print(secrets.token_urlsafe(24))' > "$password_file"
{ cat "$password_file"; cat "$password_file"; } | pihole setpassword >/dev/null
systemctl restart pihole-FTL.service

# FTL opens its sockets after systemd reports the service started.
for attempt in {1..30}; do
    if [[ -n $(ss -H -ltn 'sport = :8086') ]]; then
        break
    fi
    sleep 1
done

# Confirm the installed service is listening on the intended interfaces.
if ! python3 - "$resolver" <<'PY'
import ipaddress
import json
import subprocess
import sys

resolver = ipaddress.ip_address(sys.argv[1])
device = json.loads(subprocess.check_output(['ip', '--json', 'address', 'show', 'dev', 'tailscale0']))[0]
tailnet = {ipaddress.ip_address(address['local']) for address in device['addr_info']}
listeners = subprocess.check_output(
    ['ss', '-H', '-lntu', '( sport = :53 or sport = :8086 )'], text=True
)
dns_protocols = set()
web_listeners = set()
for line in listeners.splitlines():
    protocol, _, _, _, endpoint, _ = line.split()
    host, _, port = endpoint.rpartition(':')
    address = ipaddress.ip_address(host.split('%', 1)[0].strip('[]'))
    if port == '8086':
        web_listeners.add((protocol, str(address)))
    elif address not in tailnet and not address.is_loopback:
        raise SystemExit(f'Pi-hole DNS is listening outside the tailnet: {address}')
    elif address == resolver:
        dns_protocols.add(protocol)
if dns_protocols != {'udp', 'tcp'}:
    raise SystemExit('Pi-hole DNS is missing TCP or UDP on the tailnet.')
if web_listeners != {('tcp', '127.0.0.1')}:
    raise SystemExit('Pi-hole administration must listen only on loopback.')
PY
then
    systemctl stop pihole-FTL.service
    exit 1
fi

for transport in +notcp +tcp; do
    answer=$(dig "@$resolver" example.com A +short +time=5 +tries=2 "$transport")
    if [[ -z "$answer" || "$answer" == '0.0.0.0' ]]; then
        printf '%s\n' 'Pi-hole did not resolve the test name.' >&2
        exit 1
    fi
done
if [[ $(dig "@$resolver" ad.doubleclick.net A +short +time=5 +tries=2) != '0.0.0.0' ]]; then
    printf '%s\n' 'Pi-hole did not block the default blocklist test name.' >&2
    exit 1
fi
curl --fail --silent --show-error --max-time 10 --output /dev/null \
    --header "Host: $node:10443" 'http://127.0.0.1:8086/admin/'
tailscale serve --bg --https=10443 http://127.0.0.1:8086
login_url=$(curl --noproxy '*' --resolve "$node:10443:$resolver" --location \
    --header 'Sec-Fetch-Site: same-site' \
    --fail --silent --show-error --max-time 30 --retry 2 --retry-connrefused \
    --output /dev/null --write-out '%{url_effective}' "$admin_url")
if [[ "$login_url" != "${admin_url}login" && "$login_url" != "${admin_url}login/" ]]; then
    printf '%s\n' 'The Pi-hole administrator page did not require sign-in over Tailscale HTTPS.' >&2
    exit 1
fi

# Publish the resolver and dashboard link without handing the page a password.
sudo -u "$SUDO_USER" python3 - "$state_dir" "$resolver" "$admin_url" <<'PY'
import json
import os
import sys
import tempfile
from pathlib import Path

directory, address, admin_url = sys.argv[1:]
with tempfile.NamedTemporaryFile('w', dir=directory, delete=False, encoding='utf-8') as handle:
    json.dump({'available': True, 'address': address, 'admin_url': admin_url}, handle)
os.replace(handle.name, Path(directory) / 'dns-status.json')
PY
printf '%s\n' 'Pi-hole DNS and administration are available on the tailnet.'
printf '%s\n' 'The generated admin password is stored at /root/.config/homelab/pihole-admin-password.'
