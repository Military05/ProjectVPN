#!/bin/bash
set -euo pipefail
umask 077
cd /opt/family/app
exec /opt/family/venv/bin/python -B maintenance.py backup "/var/backups/family/service-$(date -u +%Y%m%dT%H%M%SZ).dump"
