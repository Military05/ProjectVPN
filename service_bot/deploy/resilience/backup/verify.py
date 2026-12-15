"""Restore a recent Family dump on the host. No application or Telegram calls."""

import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import stat
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

IMAGE = Path("/srv/family/root")
BACKUPS = IMAGE / "var/backups/family"
MIGRATIONS = IMAGE / "opt/family/app/migrations"
STATE = Path("/var/lib/family-ops")
ENTER = "/srv/family/stage/enter"
PG = "/usr/lib/postgresql/17/bin/"
HOST = "/var/lib/family/socket"
ADMIN, OWNER = "family_pg", "svc_migrate"
NAME = re.compile(r"service-(\d{8}T\d{6}Z)\.dump")
STAGING = re.compile(r"family_verify_[0-9a-f]{32}")
DAY = 86400
CHECKS = [
    "sha256",
    "pg_restore",
    "migrations",
    "constraints",
    "ledger",
    "grants",
    "cleanup",
]


class Failed(Exception):
    """Only fixed diagnostic labels may be journalled."""


def require(condition, label):
    if not condition:
        raise Failed(label)


def atomic_json(name, data):
    fd, path = tempfile.mkstemp(dir=STATE)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(data, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(path, STATE / name)
        directory = os.open(STATE, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(path).unlink(missing_ok=True)


def invoke(user, tool, *args, archive=None, timeout=20):
    command = [ENTER, "runuser", "-u", user, "--", PG + tool, "-h", HOST, "-w", *args]
    try:
        result = subprocess.run(
            command,
            check=True,
            stdin=archive if archive else subprocess.DEVNULL,
            stdout=subprocess.PIPE if tool == "psql" else subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            env={
                "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
                "LC_ALL": "C",
                "PGCONNECT_TIMEOUT": "4",
            },
        )
    except (OSError, subprocess.SubprocessError):
        raise Failed(tool) from None
    return (result.stdout or b"").decode("ascii").strip()


def sql(query, database="postgres", user=ADMIN, timeout=20):
    return invoke(
        user,
        "psql",
        "-XAtq",
        "-v",
        "ON_ERROR_STOP=1",
        "-d",
        database,
        "-c",
        query,
        timeout=timeout,
    )


def check_restored(database):
    # Compare every applied migration to the currently installed Family source.
    files = sorted(MIGRATIONS.glob("[0-9][0-9][0-9]_*.sql"))
    require(len(files) >= 28, "migration-files")
    expected = "\n".join(
        f"{f.name}|{hashlib.sha256(f.read_bytes()).hexdigest()}" for f in files
    )
    actual = sql(
        "SELECT name,checksum FROM public.schema_versions ORDER BY name",
        database,
        OWNER,
    )
    require(actual == expected, "migration-checksums")
    # No rows, personal data or counts are returned to the journal.
    result = sql(
        f"""
        BEGIN READ ONLY;
        SET LOCAL statement_timeout='60s';
        SET LOCAL search_path=pg_catalog, public;
        SELECT
          current_database() = '{database}'
          AND current_user='svc_migrate'
          AND EXISTS (SELECT FROM public.installation)
          AND EXISTS (SELECT FROM public.users)
          AND (SELECT count(*) FROM public.services)=3
          AND NOT EXISTS (SELECT FROM pg_constraint WHERE connamespace='public'::regnamespace AND NOT convalidated)
          AND NOT EXISTS (SELECT FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid
                          WHERE c.relnamespace='public'::regnamespace AND NOT i.indisvalid)
          AND NOT EXISTS (SELECT FROM public.orders o LEFT JOIN public.bills b ON o.id=b.order_id WHERE b.id IS NULL)
          AND (SELECT count(*) FROM public.bills)=(SELECT count(*) FROM public.bill_ledger)
          AND NOT EXISTS (SELECT FROM public.bill_versions GROUP BY bill_id HAVING count(*)<>max(version))
          AND NOT EXISTS (SELECT FROM public.bill_ledger WHERE payments<refunds OR
                          remaining_minor IS DISTINCT FROM expected_minor-payments+refunds)
          AND NOT EXISTS (SELECT FROM public.billing_series s LEFT JOIN public.series_bills b ON s.id=b.series_id
                          WHERE b.bill_id IS NULL)
          AND NOT EXISTS (SELECT FROM public.installment_requests i WHERE i.decision='approved' AND
                          (SELECT count(*) FROM public.installment_parts p WHERE p.bill_id=i.bill_id)<2)
          AND has_table_privilege('svc_bot','public.outbox','INSERT')
          AND has_table_privilege('svc_bot','public.monthly_statement_targets','SELECT')
          AND has_table_privilege('svc_panel','public.bill_ledger','SELECT')
          AND NOT has_table_privilege('svc_bot','public.finance_entries','INSERT');
        COMMIT;
    """,
        database,
        OWNER,
        timeout=70,
    )
    require(result == "t", "restored-invariants")


def restore(archive):
    # Never use a configured DB name, --clean, --create, --force or a wildcard.
    database = "family_verify_" + secrets.token_hex(16)
    marker = "family-restore-" + secrets.token_hex(24)
    require(STAGING.fullmatch(database), "invalid-name")
    ident = f"datname='{database}' AND datdba=(SELECT oid FROM pg_roles WHERE rolname=current_user) AND NOT datistemplate"
    # If CREATE fails (including a name collision) no cleanup is authorized.
    sql(
        f"CREATE DATABASE {database} WITH TEMPLATE template0 ENCODING 'UTF8' LC_COLLATE 'C' LC_CTYPE 'C' ALLOW_CONNECTIONS false"
    )
    oid = sql(f"SELECT oid FROM pg_database WHERE {ident}")
    require(oid.isdecimal(), "create-identity")
    sql(f"COMMENT ON DATABASE {database} IS '{marker}'")
    try:
        sql(
            f"REVOKE ALL ON DATABASE {database} FROM PUBLIC; GRANT CONNECT ON DATABASE {database} TO {OWNER}"
        )
        sql(f"ALTER DATABASE {database} ALLOW_CONNECTIONS true")
        sql(f"ALTER SCHEMA public OWNER TO {OWNER}", database)
        archive.seek(0)
        invoke(
            OWNER,
            "pg_restore",
            "--single-transaction",
            "--exit-on-error",
            "--no-owner",
            "-d",
            database,
            archive=archive,
            timeout=420,
        )
        check_restored(database)
    finally:
        # Require this exact creation's OID, owner, name and independent random
        # comment. A lost acknowledgement must never lead to speculative cleanup.
        check = f"""SELECT 1 FROM pg_database WHERE {ident} AND oid={oid}
                       AND shobj_description(oid,'pg_database')='{marker}'"""
        require(sql(check, timeout=4) == "1", "cleanup-identity")
        invoke(ADMIN, "dropdb", "--maintenance-db=postgres", database, timeout=8)


def identity(path):
    st = path.lstat()
    require(
        stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_mode & 0o077 == 0,
        "archive-mode",
    )
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def digest(archive):
    archive.seek(0)
    require(archive.read(5) == b"PGDMP", "archive-format")
    archive.seek(0)
    h = hashlib.sha256()
    for block in iter(lambda: archive.read(1024 * 1024), b""):
        h.update(block)
    return h.hexdigest()


def inventory():
    require(not BACKUPS.is_symlink() and BACKUPS.is_dir(), "backup-dir")
    found = []
    for path in BACKUPS.iterdir():
        if match := NAME.fullmatch(path.name):
            stamp = datetime.strptime(match[1], "%Y%m%dT%H%M%SZ").replace(
                tzinfo=timezone.utc  # noqa: UP017 - Ubuntu Python 3.10
            )
            found.append((int(stamp.timestamp()), path, identity(path)))
    require(found, "no-dumps")
    return sorted(found, reverse=True)


def rotate(items, cutoff, initial):
    # Protect all pre-installation backups and >=7 distinct recent backup days.
    days = sorted({stamp // DAY for stamp, _, _ in items}, reverse=True)[:7]
    removed = 0
    for stamp, path, signature in items:
        if (
            initial < stamp <= cutoff
            and stamp // DAY < days[-1]
            and path.name > "service-20261213T235959Z.dump"
        ):
            require(identity(path) == signature, "rotation-race")
            path.unlink()
            removed += 1
    return removed


def verify():
    now = int(time.time())
    items = inventory()
    stamp, latest, signature = items[0]
    require(-300 <= now - stamp <= 36 * 3600, "backup-age")
    require(signature[2] > 0, "empty-dump")
    previous = STATE / "verified.json"
    old = json.loads(previous.read_text()) if previous.exists() else {}
    initial = int(old.get("first_verified_at", now))
    require(0 < initial <= now, "state-clock")
    require(stamp >= old.get("backup_at", 0), "older-than-last-success")
    # Never drop a leftover DB. This can happen after an abrupt host shutdown.
    pending = int(
        sql(
            "SELECT count(*) FROM pg_database WHERE datname ~ '^family_verify_[0-9a-f]{32}$'"
        )
    )
    if pending:
        print("Family restore check warning (orphaned-test-database)", flush=True)
    require(pending < 3, "orphaned-test-limit")
    # Budget space for the restored database, its WAL, and 1 GiB of headroom.
    size = int(sql("SELECT pg_database_size('service_bot')"))
    free = shutil.disk_usage(IMAGE / "var/lib/family").free
    require(
        size > 0 and free >= 2 * max(size, 4 * signature[2]) + 1024**3, "disk-space"
    )
    with os.fdopen(os.open(latest, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
        require(os.fstat(stream.fileno()).st_ino == signature[1], "archive-changed")
        checksum = digest(stream)
        if old.get("backup") == latest.name:
            require(checksum == old["sha256"], "checksum-changed")
        restore(stream)
        require(
            digest(stream) == checksum and identity(latest) == signature,
            "archive-changed",
        )
    removed = rotate(items, now - 30 * DAY, initial)
    atomic_json(
        "verified.json",
        {
            "version": 1,
            "first_verified_at": initial,
            "verified_at": int(time.time()),
            "backup": latest.name,
            "backup_at": stamp,
            "size_bytes": signature[2],
            "sha256": checksum,
            "checks": CHECKS,
            "removed": removed,
            "orphan_count": pending,
        },
    )


def stop(signum, frame):
    # A graceful service stop still takes the ownership-checked cleanup path.
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    raise Failed("stopping")


def main():
    signal.signal(signal.SIGTERM, stop)
    os.umask(0o077)
    require(os.geteuid() == 0, "root-required")
    STATE.mkdir(mode=0o700, exist_ok=True)
    require(
        not STATE.is_symlink()
        and STATE.stat().st_uid == 0
        and not STATE.stat().st_mode & 0o022,
        "state-dir",
    )
    with (STATE / "verify.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        verify()
    print("Family restore check passed")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001 - never expose the command or raw PostgreSQL output
        reason = str(exc) if isinstance(exc, Failed) else type(exc).__name__
        raise SystemExit(f"Family restore check failed ({reason})") from None
