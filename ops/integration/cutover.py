"""Commit two forward-only migrations and exchange Family applications with rollback on failed startup."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from preflight import JAIL, LIVE, OPS, PARENT, UNITS, paths, require

SERVICES = ("family-bot.service", "family-panel.service")
SEAL = OPS / "offsite/seal.py"
ENTER = "/srv/family/stage/enter"
HEARTBEAT = JAIL / "var/lib/family/health/bot.json"
MIGRATE = r'''
import os,sys,json
from pathlib import Path
src=Path(sys.argv[1])
sys.path.insert(0,str(src))
import psycopg
from deploy.yandex.audit import manifest, check_migrations
from deploy.yandex.extra import extra
from migrate import migrate
with psycopg.connect("dbname=service_bot user=svc_migrate host=/var/lib/family/socket connect_timeout=3",
                     autocommit=True) as db:
    with db.transaction():
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        db.execute("SET LOCAL lock_timeout='1400ms'")
        db.execute("SET LOCAL statement_timeout='10s'")
        db.execute("SET LOCAL search_path TO public,pg_temp")
        assert db.info.server_version//10000==17 and db.execute("SHOW listen_addresses").fetchone()[0]==""
        original=Path("/opt/family/app")
        check_migrations(db,original)
        before=manifest(db)
        financial=extra(db)
        assert len(before)==44 and db.execute("SELECT COUNT(*) FROM schema_versions").fetchone()[0]==28
        assert db.execute("SELECT count(*) FROM outbox WHERE sent_id IS NULL AND failed IS NULL AND retired_sent_id IS NULL").fetchone()==(0,)
        initial=(original/"grants.sql").read_text().rstrip()
        later=(src/"grants.sql").read_text()
        assert later.startswith(initial)
        delta=later[len(initial):].strip()
        assert "vpn_intents" in delta and "vpn_ticket_orders" in delta
        migrate(db,grants=False)
        db.execute(delta)
        check_migrations(db,src)
        after=manifest(db)
        current=extra(db)
        assert all(after.get(k)==v for k,v in before.items() if k!="schema_versions")
        assert after.keys()-before.keys()=={"vpn_intents","vpn_ticket_orders"}
        assert after["vpn_intents"][0]==after["vpn_ticket_orders"][0]==0
        assert current["finance"]==financial["finance"] and current["sequences"]==financial["sequences"]
        assert db.execute("""SELECT
         (SELECT count(*) FROM schema_versions)=30 AND
         has_table_privilege('svc_panel','vpn_cases','SELECT') AND
         NOT has_table_privilege('svc_panel','vpn_intents','SELECT') AND
         has_column_privilege('svc_bot','vpn_intents','state','UPDATE') AND
         NOT has_column_privilege('svc_bot','vpn_intents','client','UPDATE') AND
         NOT has_table_privilege('svc_bot','finance_entries','INSERT')""").fetchone()==(True,)
print("schema-30")
'''


def invoke(*args, body=None, timeout=45):
    p = subprocess.run(
        args, input=body, capture_output=True, check=False, text=True, timeout=timeout
    )
    if p.returncode:
        # Never pass the migration log or database errors to the journal.
        print(
            "failed step",
            Path(args[0]).name,
            p.returncode,
            [
                k
                for k in (
                    "Timeout",
                    "could not connect",
                    "AssertionError",
                    "ValueError",
                    "Error",
                    "Permission",
                    "SQLSTATE",
                    "FileNotFound",
                    "already exists",
                    "SyntaxError",
                )
                if k in p.stderr
            ],
            flush=True,
        )
        raise RuntimeError("cutover operation")
    return p.stdout.strip()


def active(name):
    return invoke("systemctl", "show", name, "-p", "ActiveState", "--value") == "active"


def usable(port, endpoint):
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
            f"http://127.0.0.1:{port}" + endpoint, timeout=2
        ) as res:
            return res.status == 200
    except (ValueError, OSError):
        return False


def ready(start):
    until = time.monotonic() + 120
    while time.monotonic() < until:
        try:
            state = json.loads(HEARTBEAT.read_bytes())
            pid = int(invoke("systemctl", "show", SERVICES[0], "-p", "MainPID", "--value"))
            if (
                state["state"] == "running"
                and pid
                and state["pid"] == pid
                and time.time() - state["timestamp"] < 25
                and state.get("poll", 0) >= start
                and all(
                    state["workers"].get(k, 0) >= start
                    for k in ("delivery", "cleanup", "cards", "staff", "payments", "news")
                )
                and all(active(u) for u in SERVICES)
                and usable(8765, "/api/healthz")
            ):
                return True
        except (ValueError, TypeError, OSError, KeyError):
            pass
        time.sleep(1)
    return False


def put(src, dest):
    tmp = dest.parent / ("." + dest.name + ".projectvpn-new")
    with tmp.open("xb") as h:
        h.write(src.read_bytes())
        os.fchmod(h.fileno(), 0o644)
        h.flush()
        os.fsync(h.fileno())
    os.replace(tmp, dest)


def overrides(release):
    for service in SERVICES:
        name = service + ".d/60-projectvpn.conf"
        yield release / "templates" / name, UNITS / name


def undo(ref, *, automatic=False, check_only=False):
    release, candidate = paths(ref)
    previous = PARENT / ("before-" + ref)
    kept = Path("/opt/projectvpn/rollback") / ref
    if not automatic:
        # Never stop the live bot for a stale, unactivated or superseded release.
        require(
            (kept / "active").is_file()
            and (kept / "schema-30").is_file()
            and (kept / "seal.py").is_file()
            and previous.is_dir()
            and previous.resolve() == previous
            and not candidate.exists()
            and LIVE.resolve() == LIVE
            and os.path.ismount(JAIL),
            "rollback receipt",
        )
        for name in ("main.py", "admin/vpn.py", "vpn_bridge/private.py", "web/dist/index.html"):
            require(
                (LIVE / name).read_bytes() == (release / "family/app" / name).read_bytes(),
                "unexpected active release",
            )
        require(
            not any(
                active(u)
                for u in (
                    "family-offsite.service",
                    "family-backup.service",
                    "family-restore-check.service",
                )
            ),
            "wait for recovery job",
        )
    for src, dst in overrides(release):
        if dst.exists() or dst.is_symlink():
            require(
                not dst.is_symlink() and dst.read_bytes() == src.read_bytes(), "unexpected override"
            )
    if check_only:
        print("previous release, receipt and active files verified", flush=True)
        return
    invoke("systemctl", "stop", *SERVICES, timeout=30)
    for _, dst in overrides(release):
        if dst.is_file():
            dst.unlink()
    if previous.is_dir():
        if LIVE.is_dir():
            require(not candidate.exists(), "rollback collision")
            LIVE.rename(candidate)
        # Keep the migration ledger and grant scripts consistent with the forward-only DB.
        for path in (release / "family/app/migrations").glob("*.sql"):
            if path.name.startswith(("029_", "030_")):
                put(path, previous / "migrations" / path.name)
        put(release / "family/app/grants.sql", previous / "grants.sql")
        previous.rename(LIVE)
    elif (kept / "schema-30").exists():
        for path in (release / "family/app/migrations").glob("*.sql"):
            if path.name.startswith(("029_", "030_")):
                put(path, LIVE / "migrations" / path.name)
        put(release / "family/app/grants.sql", LIVE / "grants.sql")
    if (kept / "seal.py").is_file():
        put(kept / "seal.py", SEAL)
    invoke("systemctl", "daemon-reload")
    started = time.time()
    invoke("systemctl", "start", *SERVICES)
    require(ready(started), "rollback requires manual check")
    (kept / "active").unlink(missing_ok=True)
    print("previous app running, polling and panel healthy", flush=True)


def activate(ref):
    release, candidate = paths(ref)
    previous = PARENT / ("before-" + ref)
    kept = Path("/opt/projectvpn/rollback") / ref
    require(
        all(
            active(u)
            for u in (
                *SERVICES,
                "family-db.service",
                "family-api.socket",
                "projectvpn-db.service",
                "projectvpn-cache.service",
                "projectvpn-api.service",
                "projectvpn-worker.service",
                "family-vpn-api.socket",
            )
        ),
        "service status",
    )
    require(
        not any(
            active(u)
            for u in (
                "family-offsite.service",
                "family-backup.service",
                "family-restore-check.service",
            )
        ),
        "wait for recovery job",
    )
    require(usable(8765, "/api/healthz") and usable(18080, "/health/ready"), "health")
    retry = (kept / "schema-30").is_file() and not (kept / "active").exists()
    require(
        (not kept.exists() or retry)
        and not previous.exists()
        and candidate.resolve() == candidate
        and candidate.is_dir()
        and LIVE.resolve() == LIVE
        and os.path.ismount(JAIL),
        "release paths",
    )
    for p in (release / "family/app").rglob("*"):
        dest = candidate / p.relative_to(release / "family/app")
        require(
            dest.resolve() == dest
            and dest.stat().st_uid == 0
            and not dest.stat().st_mode & 0o022
            and (not p.is_file() or dest.read_bytes() == p.read_bytes()),
            "verified Family files",
        )
    for src, dst in overrides(release):
        require(
            not dst.exists()
            and not dst.is_symlink()
            and src.is_file()
            and (dst.parent / "50-family-reliability.conf").is_file(),
            "existing override",
        )
    if retry:
        require((kept / "seal.py").read_bytes() == SEAL.read_bytes(), "backup version")
        require(
            (LIVE / "grants.sql").read_bytes() == (candidate / "grants.sql").read_bytes(),
            "grants changed",
        )
        check = """import sys
from pathlib import Path
import psycopg
sys.path.insert(0,sys.argv[1])
from deploy.yandex.audit import check_migrations
with psycopg.connect('dbname=service_bot user=svc_migrate host=/var/lib/family/socket connect_timeout=3') as db:
    db.execute('SET TRANSACTION READ ONLY')
    check_migrations(db,Path(sys.argv[1]))
    assert db.execute('SELECT count(*) FROM schema_versions').fetchone()==(30,)
    assert db.execute('SELECT count(*) FROM outbox WHERE sent_id IS NULL AND failed IS NULL AND retired_sent_id IS NULL').fetchone()==(0,)
print("preserved")
"""
        require(
            invoke(
                ENTER,
                "runuser",
                "-u",
                "svc_migrate",
                "--",
                "/opt/family/venv/bin/python",
                "-IB",
                "-",
                "/opt/family/" + candidate.name,
                body=check,
                timeout=12,
            )
            == "preserved",
            "existing migration receipt",
        )
    else:
        kept.mkdir(parents=True, mode=0o700)
        shutil.copy2(SEAL, kept / "seal.py")
    print("checks passed, switching two services", flush=True)
    try:
        invoke("systemctl", "stop", *SERVICES, timeout=32)
        require(not any(active(u) for u in SERVICES), "single receiver")
        if retry:
            print("existing 30 migrations verified, no further schema changes", flush=True)
        else:
            result = invoke(
                ENTER,
                "runuser",
                "-u",
                "svc_migrate",
                "--",
                "/opt/family/venv/bin/python",
                "-IB",
                "-",
                "/opt/family/" + candidate.name,
                body=MIGRATE,
                timeout=55,
            )
            require(result == "schema-30", "commit receipt")
            (kept / "schema-30").touch(mode=0o600)
            print("029 and 030 committed. Previous rows, balances and sequences agree.", flush=True)
        LIVE.rename(previous)
        candidate.rename(LIVE)
        put(release / "family/reliability/offsite/seal.py", SEAL)
        for src, dst in overrides(release):
            put(src, dst)
        invoke("systemctl", "daemon-reload")
        started = time.time()
        invoke("systemctl", "start", *SERVICES)
        print("started Family, waiting for heartbeat and one poll", flush=True)
        require(ready(started), "production readiness")
        print("active, polling, six workers healthy, panel healthy", flush=True)
    except BaseException:
        print("restoring previous application", flush=True)
        undo(ref, automatic=True)
        raise
    (kept / "active").touch(mode=0o600)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("revision")
    parser.add_argument("action", choices=("activate", "rollback", "check-rollback"))
    args = parser.parse_args()
    require(os.getuid() == 0, "root required")
    os.umask(0o077)
    with Path("/run/lock/projectvpn-cutover.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.action == "activate":
            activate(args.revision)
        else:
            undo(args.revision, check_only=args.action == "check-rollback")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001 - suppress database statements and secrets
        sys.exit("Family switch: " + type(exc).__name__)
