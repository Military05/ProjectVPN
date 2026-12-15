#!/bin/bash
set -euo pipefail
cd /srv/family/reliability
test "$(hostname)" = compute-vm-2-2-10-ssd-1796394273776
test "${1:-}" = --restore-previous-app || exit 2
(cd before;sha256sum -c SHA256SUMS)
mountpoint -q /srv/family/root
for unit in family-monitor.timer family-monitor.service; do
 if systemctl is-active --quiet "$unit"; then systemctl stop "$unit";fi
done
if test -e /etc/systemd/system/family-monitor.timer;then systemctl disable family-monitor.timer;fi
systemctl stop family-bot family-panel
for unit in family-bot family-panel family-db family-backup family-check family-probe family-api@ yc-relay nl-happ-edge nl-happ-edge-cert-renew; do
 rm -f "/etc/systemd/system/$unit.service.d/50-family-reliability.conf"
done
rm -f /etc/systemd/system/srv-family-root.mount.d/50-family-reliability.conf
tar -xf before/app.tar -C /srv/family/root/opt/family app/main.py app/telegram_input.py app/admin/app.py app/admin/__main__.py app/broadcast.py app/staff_cleanup.py app/staff_card_edits.py app/staff_reminders.py app/payment_reminders.py app/monthly_statements.py app/delivery.py
systemctl daemon-reload
systemctl start family-panel family-bot
systemctl is-active family-panel family-bot family-db
