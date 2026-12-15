"""Offline PostgreSQL operations. Only the import command opens a SQLite file."""

import argparse
import os
import sqlite3
import subprocess
import tempfile
from contextlib import closing
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict

# Parent tables precede their dependents. Never interpolate source schema metadata.
TABLES = {
    "users": "id username first_name last_name created_at updated_at language_code is_premium",
    "selection": "user_id service mode",
    "tickets": "id client service created_at closed_at closed_by",
    "assignments": "id ticket agent started_at ended_at",
    "messages": "id ticket sender body created_at",
    "orders": "id client service state created_at resolved_by resolved_at",
    "processed": "id received_at",
    "outbox": "id destination topic ticket payload keyboard attempts due sent_id failed order_id prompt_service",
    "installation": "id bot_id group_id",
    "forum_topics": "service topic",
}
IDENTITIES = ("tickets", "assignments", "messages", "orders", "outbox")


class MaintenanceError(Exception):
    """Safe diagnostic without connection details or customer data."""


def check_source(source):
    source.execute("PRAGMA query_only=ON")
    source.execute("PRAGMA trusted_schema=OFF")
    source.execute("BEGIN")
    if source.execute("PRAGMA user_version").fetchone() != (2,):
        raise MaintenanceError("Поддерживается только SQLite версии схемы 2")
    if (
        source.execute("PRAGMA integrity_check").fetchone() != ("ok",)
        or source.execute("PRAGMA foreign_key_check").fetchone()
    ):
        raise MaintenanceError("Не пройдена проверка целостности SQLite")
    if source.execute(
        """SELECT 1 FROM tickets t
           LEFT JOIN assignments a ON a.ticket=t.id AND a.ended_at IS NULL
           WHERE a.agent IS NOT (CASE WHEN t.closed_at IS NULL THEN t.agent END)
           LIMIT 1"""
    ).fetchone():
        raise MaintenanceError("Проверьте активные назначения в SQLite")


def copy_table(source, db, table, columns):
    fields = columns.split()
    query = sql.SQL("COPY {} ({}) FROM STDIN").format(
        sql.Identifier(table), sql.SQL(", ").join(map(sql.Identifier, fields))
    )
    rows = source.execute(f"SELECT {', '.join(fields)} FROM {table} ORDER BY 1")
    count = 0
    with db.cursor() as cursor, cursor.copy(query) as stream:
        for record in rows:
            if table == "users" and record[-1] is not None:
                record = (*record[:-1], bool(record[-1]))
            stream.write_row(record)
            count += 1
    return count


def import_sqlite(db, path):
    with closing(
        sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    ) as source:
        check_source(source)
        with db.transaction():
            db.execute("SET LOCAL TIME ZONE 'UTC'")
            if not db.execute(
                """SELECT pg_try_advisory_xact_lock(
                    hashtextextended('service_bot:poller:' || current_schema(), 0)
                )"""
            ).fetchone()[0]:
                raise MaintenanceError("Остановите Telegram-бота перед переносом")
            # Refuse concurrent use rather than mixing two live databases.
            targets = (*TABLES, "bills", "bill_versions")
            db.execute(
                sql.SQL("LOCK TABLE {} IN ACCESS EXCLUSIVE MODE NOWAIT").format(
                    sql.SQL(", ").join(map(sql.Identifier, targets))
                )
            )
            for table in targets:
                if db.execute(
                    sql.SQL("SELECT 1 FROM {} LIMIT 1").format(sql.Identifier(table))
                ).fetchone():
                    raise MaintenanceError("Импорт возможен только в пустую базу")
            services = set(db.execute("SELECT id, title FROM services"))
            if services != set(source.execute("SELECT id, title FROM services")):
                raise MaintenanceError("Справочники услуг различаются")
            totals = {
                name: copy_table(source, db, name, columns)
                for name, columns in TABLES.items()
            }
            db.execute("""UPDATE messages m SET from_staff=true FROM tickets t
                WHERE m.ticket=t.id AND m.sender<>t.client""")
            if (
                db.execute("SELECT count(*) FROM bills").fetchone()[0]
                != totals["orders"]
            ):
                raise MaintenanceError("Проверьте создание счетов при переносе заказов")
            # RESTART is transactional. setval() would survive a rollback.
            for table in IDENTITIES:
                name = sql.Identifier(table)
                next_id = db.execute(
                    sql.SQL("SELECT coalesce(max(id), 0) + 1 FROM {}").format(name)
                ).fetchone()[0]
                db.execute(
                    sql.SQL("ALTER TABLE {} ALTER COLUMN id RESTART WITH {}").format(
                        name, sql.Literal(next_id)
                    )
                )
            return totals


def backup(dsn, target):
    """Write a private custom-format dump and publish it only after checking its TOC."""
    if target.exists():
        raise MaintenanceError("Файл уже существует")
    params = conninfo_to_dict(dsn)
    password = params.pop("password", None)
    supported = {
        "host",
        "hostaddr",
        "port",
        "dbname",
        "user",
        "connect_timeout",
        "sslmode",
        "sslcert",
        "sslkey",
        "sslrootcert",
        "sslcrl",
        "options",
        "channel_binding",
        "target_session_attrs",
        "passfile",
    }
    if set(params) - supported:
        raise MaintenanceError(
            "Параметры подключения не поддерживаются командой backup"
        )
    env = {"PATH": os.environ.get("PATH", os.defpath)}
    special = {
        "dbname": "PGDATABASE",
        "channel_binding": "PGCHANNELBINDING",
        "target_session_attrs": "PGTARGETSESSIONATTRS",
    }
    env.update(
        {special.get(key, "PG" + key.upper()): value for key, value in params.items()}
    )
    with (
        tempfile.TemporaryDirectory(dir=target.parent) as temp,
        tempfile.TemporaryDirectory() as secure,
    ):
        if password is not None:
            if "\n" in password or "\r" in password:
                raise MaintenanceError("Пароль с переносом строки несовместим с pgpass")
            credentials = Path(secure) / "pgpass"
            credentials.touch(mode=0o600)
            escaped = password.replace("\\", "\\\\").replace(":", "\\:")
            credentials.write_text(f"*:*:*:*:{escaped}\n", encoding="utf-8")
            env["PGPASSFILE"] = str(credentials.resolve())
        dump = Path(temp) / "archive"
        dump.touch(mode=0o600)
        with dump.open("wb") as output:
            subprocess.run(
                ["pg_dump", "--no-password", "--format=custom"],
                stdout=output,
                stderr=subprocess.DEVNULL,
                env=env,
                check=True,
            )
            output.flush()
            os.fsync(output.fileno())
        subprocess.run(
            ["pg_restore", "--list", str(dump.resolve())],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env={"PATH": env["PATH"]},
            check=True,
        )
        os.link(dump, target)


def retry(db, identifier):
    return (
        db.execute(
            """UPDATE outbox SET failed=NULL, attempts=0, due=0
           WHERE id=%s AND failed IS NOT NULL AND sent_id IS NULL""",
            (identifier,),
        ).rowcount
        == 1
    )


def status(db):
    queries = {
        "Открытые обращения": "SELECT count(*) FROM tickets WHERE closed_at IS NULL",
        "Без сотрудника": """SELECT count(*) FROM tickets t WHERE closed_at IS NULL
                             AND NOT EXISTS (SELECT 1 FROM assignments a
                                 WHERE a.ticket=t.id AND a.ended_at IS NULL)""",
        "Заказы в ожидании": "SELECT count(*) FROM order_access WHERE state='requested'",
        "Ожидают отправки": """SELECT count(*) FROM outbox WHERE sent_id IS NULL AND failed IS NULL AND retired_sent_id IS NULL
                              AND NOT EXISTS (SELECT 1 FROM staff_cleanup c WHERE c.entry=outbox.id)""",
        "Очистка группы": """SELECT count(*) FROM staff_cleanup c JOIN outbox o ON o.id=c.entry
                              WHERE c.result IS NULL AND o.sent_id IS NOT NULL""",
        "Не удалось удалить из группы": """SELECT count(*) FROM staff_cleanup
                                           WHERE result IN ('edited','disabled','failed')""",
    }
    for label, query in queries.items():
        print(label, db.execute(query).fetchone()[0])
    print("Ошибки доставки (id, тема, заявка, заказ, попытки, причина)")
    for record in db.execute(
        """SELECT id,topic,ticket,order_id,attempts,failed FROM outbox
           WHERE failed IS NOT NULL ORDER BY id"""
    ):
        print(*record)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("backup").add_argument("target", type=Path)
    commands.add_parser("import-sqlite").add_argument("source", type=Path)
    commands.add_parser("retry").add_argument("identifier", type=int)
    commands.add_parser("status")
    args = parser.parse_args()
    dsn = os.environ.get("MIGRATION_DATABASE_URL")
    if not dsn:
        raise MaintenanceError("Задайте MIGRATION_DATABASE_URL в окружении")
    if args.action == "backup":
        backup(dsn, args.target)
        print("Копия создана, оглавление прочитано", args.target)
        return
    with psycopg.connect(dsn) as db:
        db.execute("SET LOCAL search_path TO public, pg_temp")
        if args.action == "import-sqlite":
            result = import_sqlite(db, args.source)
        elif args.action == "retry":
            if not retry(db, args.identifier):
                raise MaintenanceError("Нет такой записи с ошибкой")
        else:
            status(db)
    if args.action == "import-sqlite":
        print("Перенесено строк", result)
    elif args.action == "retry":
        print("Возвращено в очередь", args.identifier)


if __name__ == "__main__":
    os.umask(0o077)
    try:
        main()
    except MaintenanceError as exc:
        raise SystemExit(str(exc)) from None
    except (OSError, sqlite3.Error, psycopg.Error, subprocess.SubprocessError) as exc:
        # Diagnostics from PostgreSQL can include the entire failing row.
        raise SystemExit(f"Операция не выполнена ({type(exc).__name__})") from None
