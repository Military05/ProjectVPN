"""Mac regression tests. Real pg_dump/pg_restore, private PG17 and generated data."""

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import psycopg
import pytest

from deploy.resilience.backup import verify

pytest_plugins = ("test_finance_restart",)
ROOT = Path(__file__).resolve().parents[3]
TOOLS = ROOT / ".runtime/pgtools/bin"


def mock_sql(pg, query, database="postgres", user=verify.ADMIN, timeout=20):
    # Use the dedicated socket-only fixture. No libpq defaults or test database.
    role = "fixture" if user == verify.ADMIN else user
    if query == "SELECT pg_database_size('service_bot')":
        query = "SELECT pg_database_size('postgres')"
    with psycopg.connect(pg.dsn(role), dbname=database, autocommit=True) as conn:
        cursor = conn.execute(query)
        lines = []
        while True:
            if cursor.description:
                for row in cursor:
                    lines.append("|".join(("t" if x is True else str(x)) for x in row))
            if not cursor.nextset():
                return "\n".join(lines)


def test_real_restore_failure_guard_and_cleanup(private_pg, monkeypatch):
    pg = private_pg
    if not (TOOLS / "pg_dump").is_file():
        pytest.skip("Embedded client tools required")
    mock = lambda *args, **kwargs: mock_sql(pg, *args, **kwargs)
    monkeypatch.setattr(verify, "sql", mock)
    monkeypatch.setattr(verify, "STATE", pg.tmp)
    monkeypatch.setattr(verify, "MIGRATIONS", ROOT / "migrations")
    monkeypatch.setattr(verify, "IMAGE", pg.tmp)
    monkeypatch.setattr(verify, "BACKUPS", pg.tmp)
    (pg.tmp / "var/lib/family").mkdir(parents=True)
    (pg.data / "pg_hba.conf").write_text("local all all peer map=fixture\n")
    mock("SELECT pg_reload_conf()")
    mock(
        "INSERT INTO installation VALUES(1,99,-100); INSERT INTO users(id,first_name) VALUES (91,'test')"
    )
    path = pg.tmp / datetime.now(UTC).strftime("service-%Y%m%dT%H%M%SZ.dump")
    with path.open("wb") as handle:
        path.chmod(0o600)
        subprocess.run(
            [TOOLS / "pg_dump", "-w", "-Fc", "-d", pg.dsn()],
            env={},
            check=True,
            stdout=handle,
        )

    dropped = []

    def invoke(user, tool, *args, archive=None, timeout=20):
        if tool == "dropdb":
            dbname = args[-1]
            assert verify.STAGING.fullmatch(dbname) and user == verify.ADMIN
            dropped.append(dbname)
            return mock(f"DROP DATABASE {dbname}")
        assert tool == "pg_restore" and user == verify.OWNER
        options = list(args)
        destination = options[options.index("-d") + 1]
        assert verify.STAGING.fullmatch(destination)
        options[-1] = pg.dsn().replace("dbname=postgres", "dbname=" + destination)
        subprocess.run([TOOLS / tool, *options], check=True, env={}, stdin=archive)
        return ""

    monkeypatch.setattr(verify, "invoke", invoke)
    verify.verify()
    marker = pg.tmp / "verified.json"
    saved = marker.read_bytes()
    assert json.loads(saved)["backup"] == path.name and len(dropped) == 1
    with path.open("ab") as stream:
        stream.write(b"tampered")
    with pytest.raises(verify.Failed, match="checksum-changed"):
        verify.verify()
    assert marker.read_bytes() == saved and len(dropped) == 1
    path.write_bytes(path.read_bytes()[:-8])
    monkeypatch.setattr(
        verify, "check_restored", lambda db: verify.require(False, "bad-check")
    )
    with pytest.raises(verify.Failed, match="bad-check"):
        verify.verify()
    assert marker.read_bytes() == saved and len(dropped) == 2
    assert (
        mock("SELECT count(*) FROM pg_database WHERE datname LIKE 'family_verify_%'")
        == "0"
    )
    assert mock("SELECT count(*) FROM users") == "1"


def test_foreign_database_not_removed(monkeypatch):
    def fake_sql(query, **kwargs):
        if "SELECT oid FROM pg_database" in query:
            return "123"
        if "shobj_description" in query:
            return ""
        return None

    monkeypatch.setattr(verify, "sql", fake_sql)
    monkeypatch.setattr(verify, "invoke", lambda *a, **k: pytest.fail("must not drop"))
    with pytest.raises(verify.Failed, match="cleanup-identity"):
        verify.restore(None)


def test_rotation_protects_previous_dumps_and_recent_distinct_days(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(verify, "BACKUPS", tmp_path)
    today = int(datetime(2027, 6, 10, tzinfo=UTC).timestamp())
    original = today - 100 * verify.DAY
    for offset in [101, 99, 91, 90, 70, 50, 45, 41, 38, 31, 29, 28, 0]:
        day = datetime.fromtimestamp(today - offset * verify.DAY, UTC)
        (tmp_path / day.strftime("service-%Y%m%dT%H%M%SZ.dump")).touch(mode=0o600)
    assert verify.rotate(verify.inventory(), today - 30 * verify.DAY, original) == 5
    assert len(verify.inventory()) == 8
    assert verify.inventory()[-1][0] == original - verify.DAY
    strange = tmp_path / "service-20270611T060000Z.dump"
    strange.symlink_to(verify.inventory()[0][1])
    with pytest.raises(verify.Failed, match="archive-mode"):
        verify.inventory()
