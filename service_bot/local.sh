#!/bin/sh
# Local Mac helper. Only the relevant process receives privileged configuration.
set -eu
umask 077
cd "$(dirname "$0")"
PY="$PWD/.runtime/venv/bin/python"
CTL="$PWD/.runtime/node_modules/@embedded-postgres/darwin-x64/native/bin/pg_ctl"
DATA="$PWD/.runtime/pgdata"
export PATH="$PWD/.runtime/pgtools/bin:$PATH"
if [ ! -x "$PY" ] || [ ! -x "$CTL" ]; then
    echo "Локальное окружение не найдено. См. README.md." >&2
    exit 1
fi
panel_running() {
    [ -s .runtime/panel.pid ] || return 1
    panel_pid=$(cat .runtime/panel.pid)
    case "$panel_pid" in ''|*[!0-9]*) return 1 ;; esac
    [ "$(ps -p "$panel_pid" -o command=)" = "$PY -m admin" ]
}
if [ "${1:-}" = stop-panel ]; then
    if panel_running; then
        kill -TERM "$panel_pid"
    else
        echo "Нет запущенной панели этого проекта."
    fi
    exit 0
fi
if [ "${1:-}" = stop-db ]; then
    exec "$CTL" -D "$DATA" stop -m fast
fi
if ! "$CTL" -D "$DATA" status >/dev/null; then
    "$CTL" -D "$DATA" -l "$PWD/.runtime/postgres.log" start
fi
unset TEST_DATABASE_URL MIGRATION_DATABASE_URL ADMIN_DATABASE_URL DATABASE_URL BOT_TOKEN
case "${1:-}" in
    db) "$CTL" -D "$DATA" status ;;
    bot) exec "$PY" main.py ;;
    panel)
        if panel_running; then
            echo "Панель уже запущена."
            exit 0
        fi
        printf '%s\n' "$$" > .runtime/panel.pid
        exec "$PY" -m admin ;;
    test) set -a; . ./.runtime/test.env; set +a; exec "$PY" -m pytest -q ;;
    migrate|accounts|maintenance|channel)
        cmd="$1"
        shift
        set -a; . ./.runtime/migrate.env; set +a
        case "$cmd" in
            migrate) exec "$PY" migrate.py --grants ;;
            accounts) exec "$PY" -m admin.accounts "$@" ;;
            maintenance) exec "$PY" maintenance.py "$@" ;;
            channel) exec "$PY" setup_channel.py "$@" ;;
        esac ;;
    *) echo "local.sh db | stop-db | bot | panel | stop-panel | test | migrate | accounts | maintenance | channel"; exit 1 ;;
esac
