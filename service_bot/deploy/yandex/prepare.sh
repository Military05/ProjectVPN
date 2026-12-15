#!/bin/bash
# New, dedicated Debian 13 amd64 VM only. This stage never starts the application.
set -euo pipefail
umask 022
cd "$(dirname "$0")/../.."
. /etc/os-release
[[ $EUID = 0 && $ID = debian && $VERSION_ID = 13 && $(dpkg --print-architecture) = amd64 ]] || {
    echo 'Нужна новая Debian 13 amd64 и sudo.'; exit 1; }
for dir in /opt/family /etc/family /var/backups/family /etc/postgresql /var/lib/postgresql; do
    if [[ -e "$dir" ]]; then echo "Занятый путь $dir. Существующую установку не меняю."; exit 1; fi
done
for account in svc_bot svc_panel svc_migrate; do
    if getent passwd "$account" >/dev/null || getent group "$account" >/dev/null; then
        echo "Имя $account уже занято."; exit 1
    fi
done
[[ -f web/dist/index.html && -s deploy/yandex/linux.lock.txt && -d wheels ]]
[[ ! -e .env && ! -e .env.admin && ! -e .runtime && -z $(find . -type l -print -quit) ]]
sha256sum --quiet -c SHA256SUMS
apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    ca-certificates tzdata python3.13 python3.13-venv postgresql-17 postgresql-client-17 curl
systemctl enable --now postgresql.service
systemctl start postgresql@17-main.service
# No database port is needed. Debian uses peer authentication for local sockets.
runuser -u postgres -- psql -X -v ON_ERROR_STOP=1 -d postgres -c "ALTER SYSTEM SET listen_addresses = ''"
systemctl restart postgresql@17-main.service
for account in svc_bot svc_panel svc_migrate; do
    useradd --system --user-group --home-dir /nonexistent --shell /usr/sbin/nologin "$account"
done
runuser -u postgres -- psql -X -v ON_ERROR_STOP=1 -d postgres <<'SQL'
BEGIN;
CREATE ROLE svc_migrate LOGIN;
CREATE ROLE svc_bot LOGIN;
CREATE ROLE svc_panel LOGIN;
COMMIT;
SQL
install -d -m 755 /opt/family/app
install -d -m 700 /etc/family
install -d -m 700 -o svc_migrate -g svc_migrate /var/backups/family
cp -R admin assets migrations deploy *.py grants.sql requirements.txt /opt/family/app/
install -d /opt/family/app/web
cp -R web/dist /opt/family/app/web/
chown -R root:root /opt/family/app
chmod -R u=rwX,go=rX /opt/family/app
python3.13 -m venv /opt/family/venv
/opt/family/venv/bin/python -m pip --isolated install --disable-pip-version-check --no-index \
   --no-cache-dir --find-links="$PWD/wheels" --only-binary=:all: --require-hashes -r deploy/yandex/linux.lock.txt
/opt/family/venv/bin/python -m pip check
cd /opt/family/app
/opt/family/venv/bin/python -B -c "import main, admin.app, cycle_model, monthly_statements"
for unit in deploy/yandex/family-*.service deploy/yandex/family-*.timer; do
    install -m 644 "$unit" /etc/systemd/system/
done
systemctl daemon-reload
echo 'Среда подготовлена. Бот и панель ещё не запущены.'
