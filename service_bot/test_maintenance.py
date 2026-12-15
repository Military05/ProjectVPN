import os
import sqlite3
import subprocess
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql

from maintenance import MaintenanceError, backup, import_sqlite, retry, status

ROOT = Path(__file__).parent


@pytest.fixture
def db():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL to use a temporary PostgreSQL schema")
    schema = sql.Identifier("legacy_" + uuid4().hex)
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        try:
            conn.execute(sql.SQL("SET search_path TO {}").format(schema))
            for migration in sorted((ROOT / "migrations").glob("*.sql")):
                conn.execute(migration.read_text())
            yield conn
        finally:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema))


@pytest.fixture
def legacy(tmp_path):
    path = tmp_path / "old.sqlite"
    with closing(sqlite3.connect(path)) as old:
        old.executescript((ROOT / "001.sql").read_text())
        old.executescript("""
            INSERT INTO users(id,username,first_name,created_at)
            VALUES(1,'nickname','Анна','2022-01-03 04:05:06'), (2,NULL,'Иван',CURRENT_TIMESTAMP);
            INSERT INTO tickets(id,client,agent,service) VALUES(7,1,2,'claude');
            INSERT INTO messages(ticket,sender,body) VALUES(7,1,'legacy text');
            INSERT INTO orders(id,client,service) VALUES(127,1,'claude');
            INSERT INTO outbox(id,destination,payload,sent_id) VALUES(1,1,'Delivered',10);
            INSERT INTO outbox(id,destination,payload,failed,attempts) VALUES(2,1,'Retry','BadRequest',3);
        """)
        old.executescript((ROOT / "002.sql").read_text())
        old.executescript("""
            UPDATE users SET is_premium=1 WHERE id=1;
            INSERT INTO installation VALUES(1,98,-100);
            INSERT INTO forum_topics VALUES('claude',10), ('chatgpt',20), ('vpn',30);
            INSERT INTO selection VALUES(1,'claude','support');
            INSERT INTO processed(id) VALUES(99);
        """)
    return path


def test_import_and_retry(legacy, db, capsys):
    before = legacy.read_bytes()
    db.execute("SET TIME ZONE 'America/New_York'")
    counts = import_sqlite(db, legacy)
    assert legacy.read_bytes() == before
    assert counts["users"] == 2
    assert db.execute(
        "SELECT username, first_name, is_premium, created_at FROM users WHERE id=1"
    ).fetchone() == (
        "nickname",
        "Анна",
        True,
        datetime(2022, 1, 3, 4, 5, 6, tzinfo=UTC),
    )
    assert db.execute("SELECT is_premium FROM users WHERE id=2").fetchone() == (None,)
    assert db.execute("SELECT ticket,agent,started_at FROM assignments").fetchone() == (
        7,
        2,
        None,
    )
    assert db.execute("SELECT body FROM messages").fetchone() == ("legacy text",)
    assert db.execute("SELECT count(*) FROM bills").fetchone() == (1,)
    assert db.execute(
        "INSERT INTO orders(client,service) VALUES(2,'vpn') RETURNING id"
    ).fetchone() == (128,)
    status(db)
    out = capsys.readouterr().out
    assert "Без сотрудника 0" in out and "BadRequest" in out
    assert "legacy text" not in out
    assert not retry(db, 1)
    assert retry(db, 2)
    assert not retry(db, 2)
    assert db.execute(
        "SELECT failed,attempts,due FROM outbox WHERE id=2"
    ).fetchone() == (None, 0, 0)
    with pytest.raises(MaintenanceError, match="пустую базу"):
        import_sqlite(db, legacy)
    assert db.execute("SELECT count(*) FROM users").fetchone() == (2,)


def test_failed_import_is_atomic(legacy, db):
    with closing(sqlite3.connect(legacy)) as source, source:
        source.execute("UPDATE outbox SET attempts=-1 WHERE id=2")
    with pytest.raises(psycopg.errors.CheckViolation):
        import_sqlite(db, legacy)
    assert db.execute("SELECT count(*) FROM users").fetchone() == (0,)
    assert db.execute("SELECT count(*) FROM bills").fetchone() == (0,)


def test_import_rejects_bad_source(legacy):
    with closing(sqlite3.connect(legacy)) as source, source:
        source.execute("DELETE FROM assignments")
    with pytest.raises(MaintenanceError, match="назначения"):
        import_sqlite(None, legacy)
    with closing(sqlite3.connect(legacy)) as source:
        source.execute("PRAGMA user_version=1")
    with pytest.raises(MaintenanceError, match="версии схемы"):
        import_sqlite(None, legacy)


def test_backup_private_and_no_overwrite(monkeypatch, tmp_path):
    sink = tmp_path / "backup.dump"
    seen = []

    def fake_run(args, env, stdout, **kwargs):
        assert "testSecret" not in str(args) + str(env)
        if args[0] == "pg_dump":
            assert env["PGDATABASE"] == "botdb"
            assert env["PGCHANNELBINDING"] == "require"
            credentials = Path(env["PGPASSFILE"])
            assert credentials.stat().st_mode & 0o777 == 0o600
            seen.append(credentials)
            stdout.write(b"archive")
        else:
            assert args[:2] == ["pg_restore", "--list"]
            assert Path(args[2]).read_bytes() == b"archive"

    monkeypatch.setattr(subprocess, "run", fake_run)
    dsn = "postgresql://test:testSecret@localhost/botdb?channel_binding=require"
    backup(dsn, sink)
    assert seen and not seen[0].exists()
    assert sink.stat().st_mode & 0o777 == 0o600
    with pytest.raises(MaintenanceError):
        backup(dsn, sink)
    assert sink.read_bytes() == b"archive"


def test_failed_backup_is_not_published(monkeypatch, tmp_path):
    def fail(*args, **kwargs):
        raise subprocess.CalledProcessError(1, "pg_dump")

    monkeypatch.setattr(subprocess, "run", fail)
    with pytest.raises(subprocess.CalledProcessError):
        backup("postgresql://localhost/botdb", tmp_path / "backup.dump")
    assert not any(tmp_path.iterdir())
