"""Transactional, forward-only PostgreSQL migrations with checksum verification."""

import argparse
import hashlib
import os
from pathlib import Path

import psycopg

ROOT = Path(__file__).resolve().parent


def migrate(conn, *, grants=False):
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(-812401)")
        conn.execute("""CREATE TABLE IF NOT EXISTS schema_versions (
            name text PRIMARY KEY, checksum text NOT NULL,
            applied_at timestamptz NOT NULL DEFAULT now())""")
        installed = dict(
            conn.execute(
                "SELECT name,checksum FROM schema_versions ORDER BY name"
            ).fetchall()
        )
        files = sorted((ROOT / "migrations").glob("[0-9][0-9][0-9]_*.sql"))
        if list(installed) != [p.name for p in files[: len(installed)]]:
            raise RuntimeError("Нарушен порядок миграций")
        for file in files:
            script = file.read_text(encoding="utf-8")
            digest = hashlib.sha256(script.encode()).hexdigest()
            if file.name in installed:
                if installed[file.name] != digest:
                    raise RuntimeError(f"Изменилась применённая миграция {file.name}")
                continue
            conn.execute(script)
            conn.execute(
                "INSERT INTO schema_versions(name,checksum) VALUES (%s,%s)",
                (file.name, digest),
            )
        if grants:
            conn.execute((ROOT / "grants.sql").read_text(encoding="utf-8"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--grants", action="store_true", help="Назначить права svc_panel и svc_bot"
    )
    args = parser.parse_args()
    with psycopg.connect(os.environ["MIGRATION_DATABASE_URL"], autocommit=True) as db:
        db.execute("SET search_path TO public, pg_temp")
        migrate(db, grants=args.grants)
    print("Схема PostgreSQL актуальна")
