#!/bin/bash
# Restore only to a newly created database. Never clean or overwrite a database.
set -euo pipefail
umask 077
[[ $EUID = 0 && $# = 2 ]] || { echo 'sudo bash restore.sh rehearsal|final /путь/к/набору'; exit 1; }
case "$1" in
    rehearsal) db=family_rehearsal ;;
    final) db=service_bot ;;
    *) exit 2 ;;
esac
files=$(realpath "$2")
cd "$files"
for f in SHA256SUMS audit.json service.dump staff.env; do [[ -f $f && ! -L $f ]]; done
sha256sum --quiet -c SHA256SUMS
python3 - "$1" <<'PY'
import json,sys
if json.load(open("audit.json"))["mode"]!=sys.argv[1]:
    sys.exit("Пробная и финальная копии различаются. Проверьте каталог.")
PY
cd /opt/family/app
for unit in family-bot family-panel; do
    if systemctl is-active --quiet "$unit"; then echo "Активен $unit"; exit 1; fi
done
# CREATE DATABASE fails if the name exists. No --clean or DROP.
runuser -u postgres -- createdb -T template0 -E UTF8 --locale=C -O svc_migrate "$db"
runuser -u postgres -- psql -X -v ON_ERROR_STOP=1 -d postgres \
    -c "REVOKE ALL ON DATABASE $db FROM PUBLIC; GRANT CONNECT ON DATABASE $db TO svc_bot, svc_panel;"
runuser -u svc_migrate -- pg_restore -w --exit-on-error --single-transaction \
    --no-owner -d "$db" < "$files/service.dump"
owner=(runuser -u svc_migrate -- env PYTHONDONTWRITEBYTECODE=1 "MIGRATION_DATABASE_URL=postgresql:///$db?host=/var/run/postgresql" /opt/family/venv/bin/python)
"${owner[@]}" deploy/yandex/audit.py < "$files/audit.json"
"${owner[@]}" migrate.py --grants
runuser -u svc_bot -- psql -X -v ON_ERROR_STOP=1 -d "$db" -c 'SELECT count(*) FROM monthly_statement_targets;'
runuser -u svc_panel -- psql -X -v ON_ERROR_STOP=1 -d "$db" -c 'SELECT count(*) FROM billing_series;'
runuser -u svc_migrate -- psql -X -v ON_ERROR_STOP=1 -d "$db" -c "SELECT count(*) FILTER (WHERE failed IS NOT NULL) AS failed, count(*) FILTER (WHERE failed IS NULL AND sent_id IS NULL AND retired_sent_id IS NULL) AS pending FROM outbox"
if [[ $1 = final ]]; then
    # Invalidate browser sessions after checking the exact data copy.
    runuser -u svc_migrate -- psql -X -v ON_ERROR_STOP=1 -d "$db" -c 'DELETE FROM admin_sessions'
    install -m 600 -o root -g root "$files/staff.env" /etc/family/staff.env
    grep '^BILLING_TIMEZONE=' "$files/staff.env" > /etc/family/timezone.env
fi
echo "Готово: $db. Приложения не запущены."
