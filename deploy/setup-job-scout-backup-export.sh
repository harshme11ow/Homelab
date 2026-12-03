#!/bin/bash
set -euo pipefail

if [[ $# -ne 1 ]] || [[ ! $1 =~ ^[a-zA-Z0-9_-]+$ ]] || (( $(id -u "$1") < 1000 )); then
    echo 'Supply the HomeLab systemd user as the only argument.' >&2
    exit 1
fi
scout_user_dir=$(getent passwd "$1" | cut -d: -f6)
if [[ ! $scout_user_dir =~ ^/home/[a-zA-Z0-9_-]+$ ]] || [[ ! -d $scout_user_dir/backups/job-scout ]]; then
    echo 'The Job Scout daily snapshot directory is unavailable.' >&2
    exit 1
fi

group=$(id -gn "$1")
if [[ ! $group =~ ^[a-zA-Z0-9_-]+$ ]]; then
    echo 'The HomeLab user group has an unsupported name.' >&2
    exit 1
fi
directory=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
install -d -o root -g "$group" -m 0750 /var/lib/homelab-job-scout-export
install -d -o root -g root -m 0755 /usr/local/libexec
install -o root -g root -m 0644 "$directory/export_job_scout_backup.py" /usr/local/libexec/homelab-export-job-scout.py

cat > /etc/systemd/system/homelab-job-scout-export.service <<EOF
[Unit]
Description=Export verified Job Scout database for HomeLab off-device backups
After=job-scout-backup.service

[Service]
Type=oneshot
UMask=0077
PrivateTmp=true
ProtectHome=tmpfs
ProtectSystem=strict
BindReadOnlyPaths=$scout_user_dir/backups/job-scout:/var/lib/job-scout/backups
ReadWritePaths=/var/lib/homelab-job-scout-export
NoNewPrivileges=true
ExecStart=/usr/bin/python3 -B /usr/local/libexec/homelab-export-job-scout.py $group
EOF

cat > /etc/systemd/system/homelab-job-scout-export.timer <<'EOF'
[Unit]
Description=Export Job Scout database daily for HomeLab off-device backups

[Timer]
OnCalendar=*-*-* 03:45:00 America/New_York
Persistent=true

[Install]
WantedBy=timers.target
EOF

systemctl daemon-reload
systemctl start homelab-job-scout-export.service
runuser -u "$1" -- test -r /var/lib/homelab-job-scout-export/jobs.sqlite3
systemctl enable --now homelab-job-scout-export.timer
