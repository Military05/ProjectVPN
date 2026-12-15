#!/bin/bash
set -euo pipefail
cd /srv/family/reliability
test "$(hostname)" = compute-vm-2-2-10-ssd-1796394273776
(cd before;sha256sum -c SHA256SUMS)
mkdir -p before/vpn
for u in yc-relay nl-happ-edge nl-pilot-xray nl-happ-edge-cert-renew; do cp -an "/etc/systemd/system/$u.service" before/vpn/;done
install -d -m700 /var/lib/family-ops
install -d -m700 -o svc_bot -g svc_bot /srv/family/root/var/lib/family/health
for u in family-bot family-panel family-db family-backup family-check family-probe family-api@ yc-relay nl-happ-edge nl-happ-edge-cert-renew;do
 d=/etc/systemd/system/$u.service.d
 test -e "/etc/systemd/system/$u.service"
 test ! -e "$d/50-family-reliability.conf"
 install -d -m755 "$d"
 { echo '[Service]'
 case "$u" in
 family-bot|family-panel)
  echo 'TimeoutStopSec=9s'
  echo 'RestartSec=10s'
  echo 'RestartSteps=4'
  echo 'RestartMaxDelaySec=120s'
  echo 'Environment=PGCONNECT_TIMEOUT=4'
  echo 'ExecStartPre=/usr/lib/postgresql/17/bin/psql -X -q -w -h /var/lib/family/socket -d service_bot -v ON_ERROR_STOP=1 -c "SELECT 1"'
  if [ "$u" = family-bot ]; then
    echo 'Environment=FAMILY_HEARTBEAT_PATH=/var/lib/family/health/bot.json'
    echo 'ReadWritePaths=+/var/lib/family/health'
  fi;;
 family-db)
  echo 'TimeoutStopSec=11s'
  echo 'RestartSec=8s'
  echo 'RestartSteps=4'
  echo 'RestartMaxDelaySec=120s';;
 family-api@) printf 'TimeoutStopSec=3s\n[Unit]\nBefore=family-bot.service\n';;
 family-backup|family-check|family-probe) echo 'TimeoutStopSec=6s';;
 yc-relay|nl-happ-edge|nl-happ-edge-cert-renew) echo 'TimeoutStopSec=10s';;
 esac
 } > "$d/50-family-reliability.conf"
 chmod 644 "$d/50-family-reliability.conf"
done
systemctl daemon-reload
systemctl show family-{bot,panel,db} yc-relay nl-happ-edge nl-pilot-xray -p Id -p ActiveState -p TimeoutStopUSec -p MainPID -p RestartMaxDelayUSec
systemctl is-active family-db family-panel family-bot yc-relay nl-happ-edge nl-pilot-xray
