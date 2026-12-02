#!/bin/bash
set -euo pipefail
cp /opt/powerwatch/source/deploy/powerwatch.service /etc/systemd/system/
cat >/etc/systemd/system/powerwatch-backup.service <<'UNIT'
[Unit]
Description=Consistent PowerWatch database backup
[Service]
Type=oneshot
ExecStart=/usr/bin/python3 /opt/powerwatch/source/deploy/backup-data.py
UNIT
cat >/etc/systemd/system/powerwatch-backup.timer <<'UNIT'
[Unit]
Description=Daily PowerWatch backup
[Timer]
OnCalendar=*-*-* 19:00:00 UTC
Persistent=true
[Install]
WantedBy=timers.target
UNIT
cat >/opt/powerwatch/check-container.sh <<'CHECK'
#!/bin/sh
set -eu
status=$(docker inspect --format '{{.State.Health.Status}}' powerwatch 2>/dev/null || true)
if [ "$status" = unhealthy ]; then
    systemctl restart powerwatch
fi
CHECK
chmod 0755 /opt/powerwatch/check-container.sh
cat >/etc/systemd/system/powerwatch-watchdog.service <<'UNIT'
[Unit]
Description=Recover an unresponsive PowerWatch container
[Service]
Type=oneshot
ExecStart=/opt/powerwatch/check-container.sh
UNIT
cat >/etc/systemd/system/powerwatch-watchdog.timer <<'UNIT'
[Unit]
Description=Check PowerWatch container liveness
[Timer]
OnBootSec=3min
OnUnitActiveSec=60s
[Install]
WantedBy=timers.target
UNIT
systemctl daemon-reload
systemctl enable --now powerwatch-backup.timer powerwatch-watchdog.timer
