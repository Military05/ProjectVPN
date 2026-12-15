#!/bin/zsh
set -eu
umask 077
BASE="$(cd "$(dirname "$0")" && pwd -P)"
APP="$BASE/family-vpn/ProjectVPN"
if [[ -f "$BASE/ProjectVPN/ops/stand_family.py" && -d "$BASE/../services" ]]; then
  APP="$BASE/ProjectVPN"
  BASE="$BASE/.."
elif [[ ! -f "$APP/ops/stand_family.py" && -f "$BASE/../ProjectVPN/ops/stand_family.py" ]]; then
  APP="$BASE/../ProjectVPN"
fi
if [[ ! -f "$APP/ops/stand_family.py" ]]; then
  print -u2 "Не найдена учебная версия Family. Проверьте путь family-vpn/ProjectVPN."
  exit 1
fi
cd -P "$APP"
APP="$PWD"
if [[ ! -x "$APP/.venv/bin/python" || ! -x "$APP/service_bot/.venv/bin/python" || ! -f "$APP/service_bot/web/dist/index.html" ]]; then
  print -u2 "Подготовьте оба окружения и сборку панели по docs/family/START_RU.md."
  exit 1
fi
exec /usr/bin/env -i HOME="$HOME" LANG=en_US.UTF-8 PATH="/usr/bin:/bin:/usr/sbin:/sbin" \
  PYTHONPATH="$APP/src" PYTHONDONTWRITEBYTECODE=1 "$APP/.venv/bin/python" -u "$APP/ops/stand.py" \
  --pg-bin "$BASE/services/pgserver/pginstall/bin" --redis-server "$BASE/redis-7.4.2/src/redis-server" \
  --assets "$BASE/sub04" --family-pg-bin "$BASE/family-vpn/tools/native/bin" "$@"
