#!/bin/zsh
set -eu
umask 077
BASE="$(cd "$(dirname "$0")" && pwd)"
APP="$BASE/../ProjectVPN"
cd "$APP"
exec "$APP/.venv/bin/python" -u "$APP/ops/stand.py" --pg-bin "$BASE/services/pgserver/pginstall/bin" --redis-server "$BASE/redis-7.4.2/src/redis-server" --assets "$BASE/sub04" "$@"
