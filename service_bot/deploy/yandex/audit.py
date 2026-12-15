"""Private integrity manifest. Never prints row values, hashes or connection strings."""

import hashlib
import json
import os
import sys
from pathlib import Path

import psycopg
from psycopg import sql


def check_migrations(db, root):
    files = sorted((root / "migrations").glob("[0-9][0-9][0-9]_*.sql"))
    local = [(p.name, hashlib.sha256(p.read_bytes()).hexdigest()) for p in files]
    installed = db.execute(
        "SELECT name,checksum FROM schema_versions ORDER BY name"
    ).fetchall()
    if not local or installed != local:
        raise SystemExit(
            "Состав или контрольные суммы миграций отличаются. Обновите комплект до переноса."
        )


def manifest(db):
    db.execute("SET LOCAL TIME ZONE 'UTC'")
    db.execute("SET LOCAL DateStyle TO ISO, YMD")
    db.execute("SET LOCAL extra_float_digits=3")
    result = {}
    tables = db.execute("""SELECT tablename FROM pg_tables
                            WHERE schemaname='public' ORDER BY tablename""").fetchall()
    for (name,) in tables:
        # Sort hashes instead of plaintext. Counts and contents include all
        # rows, even tables without an integer primary key.
        query = sql.SQL("""SELECT sha256(convert_to(row_to_json(t)::text,'UTF8')) AS h
            FROM public.{} t ORDER BY h""").format(sql.Identifier(name))
        digest = hashlib.sha256()
        count = 0
        with db.cursor(name="family_check") as cur:
            cur.execute(query)
            for (value,) in cur:
                digest.update(value)
                count += 1
        result[name] = [count, digest.hexdigest()]
    return result


if __name__ == "__main__":
    try:
        meta = json.load(sys.stdin)
        with psycopg.connect(os.environ["MIGRATION_DATABASE_URL"]) as db:
            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            check_migrations(db, Path.cwd())
            if meta["mode"] == "final":
                actual = manifest(db)
                if actual != meta["tables"]:
                    raise SystemExit(
                        "Данные после восстановления не совпали. Не запускайте сервисы."
                    )
            print("Миграции сверены. Режим", meta["mode"])
    except (OSError, ValueError, psycopg.Error, KeyError) as error:
        raise SystemExit(
            "Не удалось сверить перенос (" + type(error).__name__ + ")"
        ) from None
