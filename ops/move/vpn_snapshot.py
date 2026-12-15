"""Read-only PG16 logical checkpoint for the small private release, separate from Family.

Pipe capture directly into seal on the owner's Mac. Never write plaintext to a file.
This complements, but cannot provide, continuous WAL recovery.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import pwd
import re
import resource
import secrets
import stat
import subprocess
import sys
import time
from pathlib import Path

import asyncpg

MAX = 96 * 1024**2
PG = Path("/opt/projectvpn/runtime/usr")
SOCKET = "/run/projectvpn-db"
OWNER = "pvnmigrate"
REVISION = "20261215_0023"
DB = "projectvpn"
MARKER = b"PVN16-CHECKPOINT-1\n"


def require(ok, label):
    if not ok:
        raise ValueError(label)


def run(*args, body=None, env=None, cwd="/", timeout=40):
    return subprocess.run(
        list(args),
        env=env or {"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
        cwd=cwd,
        input=body,
        capture_output=True,
        check=True,
        timeout=timeout,
        stdin=None if body is not None else subprocess.DEVNULL,
    ).stdout


async def connect(path, port=5432, *, user=OWNER, database=DB):
    return await asyncpg.connect(
        host=str(path),
        port=port,
        user=user,
        database=database,
        timeout=5,
        command_timeout=12,
        ssl=False,
        server_settings={
            "TimeZone": "UTC",
            "DateStyle": "ISO, YMD",
            "IntervalStyle": "postgres",
            "extra_float_digits": "3",
            "bytea_output": "hex",
            "lock_timeout": "1500ms",
            "idle_in_transaction_session_timeout": "55s",
        },
    )


async def sequences(db):
    result = {}
    for rec in await db.fetch("""SELECT sequencename FROM pg_sequences
                      WHERE schemaname='public' ORDER BY sequencename"""):
        name = rec[0]
        require(re.fullmatch(r"[a-z_][a-z0-9_]*", name), "sequence")
        result[name] = list(
            await db.fetchrow(
                f"""SELECT last_value,is_called,has_sequence_privilege('pvnapi',$1,'USAGE'),
            has_sequence_privilege('pvnapi',$1,'SELECT') FROM public."{name}" """,
                "public." + name,
            )
        )
    return result


async def manifest(db):
    require(
        await db.fetchval("""SELECT current_user='pvnmigrate' AND current_database()='projectvpn'
           AND current_setting('server_version_num')::int/10000=16
           AND current_setting('listen_addresses')=''
           AND current_setting('transaction_read_only')='on'
           AND (SELECT count(*) FROM alembic_version)=1
           AND NOT EXISTS (SELECT FROM pg_roles WHERE rolname IN ('pvnapi','pvnmigrate')
                           AND (rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication))
           AND NOT has_schema_privilege('pvnapi','public','CREATE')
           AND NOT EXISTS (SELECT FROM pg_constraint WHERE connamespace='public'::regnamespace
                           AND NOT convalidated)
           AND NOT EXISTS (SELECT FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid
                           WHERE c.relnamespace='public'::regnamespace AND NOT i.indisvalid)
           AND has_table_privilege('pvnapi','payment_orders','SELECT')
           AND has_table_privilege('pvnapi','payment_orders','INSERT')"""),
        "invalid cluster",
    )
    require(await db.fetchval("SELECT version_num FROM alembic_version") == REVISION, "schema")
    tables = {}
    for record in await db.fetch("""SELECT tablename,tableowner FROM pg_tables
                             WHERE schemaname='public' ORDER BY tablename"""):
        name, owner = record
        require(owner == OWNER and re.fullmatch(r"[a-z_][a-z0-9_]*", name), "unexpected table")
        digest = hashlib.sha256()
        count = 0
        query = f"""SELECT sha256(convert_to(row_to_json(t)::text,'UTF8')) AS h
                 FROM public."{name}" t ORDER BY h"""
        async for row in db.cursor(query, prefetch=128):
            count += 1
            digest.update(row[0])
        tables[name] = [count, digest.hexdigest()]
    grants = [
        list(r)
        for r in await db.fetch("""SELECT table_name,privilege_type,is_grantable
             FROM information_schema.role_table_grants WHERE grantee='pvnapi'
             AND table_schema='public' ORDER BY 1,2,3""")
    ]
    require(len(tables) == 47 and len(grants) == 188, "unexpected table or grant count")
    return {"revision": REVISION, "tables": tables, "acl": grants, "sequences": await sequences(db)}


async def capture():
    require(
        sys.platform == "linux"
        and pwd.getpwuid(os.getuid()).pw_name == OWNER
        and not sys.stdout.isatty(),
        "capture environment",
    )
    connection = await connect(SOCKET)
    try:
        async with connection.transaction(isolation="repeatable_read", readonly=True):
            require(
                await connection.fetchval("SELECT pg_database_size(current_database())") < MAX,
                "database exceeds private beta budget",
            )
            snapshot = await connection.fetchval("SELECT pg_export_snapshot()")
            info = await manifest(connection)
            data = run(
                PG / "lib/postgresql/16/bin/pg_dump",
                "-w",
                "-Fc",
                "-h",
                SOCKET,
                "-U",
                OWNER,
                "--snapshot",
                snapshot,
                "--lock-wait-timeout=1500",
                "-d",
                DB,
                timeout=30,
                env={
                    "LC_ALL": "C",
                    "PATH": "/usr/bin:/bin",
                    "LD_LIBRARY_PATH": str(PG / "lib/x86_64-linux-gnu"),
                    "PGOPTIONS": "-c default_transaction_read_only=on -c statement_timeout=25000",
                },
            )
            require(data.startswith(b"PGDMP") and len(data) < MAX, "dump")
            require(info["sequences"] == await sequences(connection), "concurrent changes")
            info["sha256"] = hashlib.sha256(data).hexdigest()
    finally:
        await connection.close()
    sys.stdout.buffer.write(
        MARKER + json.dumps(info, separators=(",", ":")).encode() + b"\n" + data
    )


def unpack(blob):
    require(blob.startswith(MARKER) and len(blob) <= MAX, "header")
    raw, split, data = blob[len(MARKER) :].partition(b"\n")
    require(split and len(raw) < 1024**2 and data.startswith(b"PGDMP"), "dump header")
    info = json.loads(raw)
    require(
        info["revision"] == REVISION and info["sha256"] == hashlib.sha256(data).hexdigest(),
        "dump authentication",
    )
    return info, data


def seal(blob, tool, dest):
    info, _ = unpack(blob)
    parent = dest.parent
    require(
        parent.resolve() == parent
        and parent.stat().st_uid == os.getuid()
        and not parent.stat().st_mode & 0o077
        and not dest.exists()
        and re.fullmatch(r"[0-9]{8}T[0-9]{6}Z\.vpn16\.gcm", dest.name),
        "destination",
    )
    encrypted = run(tool, "seal", body=blob, timeout=90)
    require(
        len(encrypted) > len(blob) and run(tool, "open", body=encrypted, timeout=90) == blob,
        "encrypted verification",
    )
    with dest.open("xb") as out:
        out.write(encrypted)
        out.flush()
        os.fsync(out.fileno())
    require(dest.read_bytes() == encrypted, "write check")
    return {"sealed": True, "tables": len(info["tables"]), "sequences": len(info["sequences"])}


async def restore(folder, pg, blob):
    info, data = unpack(blob)
    expected = info.copy()
    expected.pop("sha256")
    folder = folder.resolve(strict=True)
    require(
        folder.parent.is_mount()
        and folder.stat().st_dev != Path("/").stat().st_dev
        and folder.stat().st_uid == os.getuid()
        and stat.S_IMODE(folder.stat().st_mode) == 0o700
        and not any(folder.iterdir())
        and re.fullmatch(r"/[a-zA-Z0-9._/-]{1,78}", str(folder)),
        "private empty encrypted workspace required",
    )
    login = pwd.getpwuid(os.getuid()).pw_name
    require(re.fullmatch(r"[a-zA-Z0-9._-]+", login), "local identity")
    port = 20000 + secrets.randbelow(40000)
    env = {"HOME": str(folder), "TMPDIR": str(folder), "LC_ALL": "C", "PATH": "/usr/bin:/bin"}
    dbpath = folder / "data"

    def command(tool, *args, body=None):
        return run(pg / tool, *args, body=body, env=env, cwd=folder, timeout=110)

    for tool in ("postgres", "pg_restore", "pg_ctl", "initdb"):
        require(b" 16." in command(tool, "--version"), "PG16 required")
    command(
        "initdb",
        "-D",
        dbpath,
        "-U",
        "fixture",
        "--locale=C",
        "-E",
        "UTF8",
        "--auth-host=reject",
        "--auth-local=peer",
        "--data-checksums",
    )
    with (dbpath / "postgresql.conf").open("a") as out:
        out.write(
            f"\nlisten_addresses=''\nport={port}\nunix_socket_directories='{folder}'\n"
            "unix_socket_permissions=0700\nshared_buffers='32MB'\nmax_connections=15\n"
        )
    (dbpath / "pg_hba.conf").write_text("local all all peer map=private_verify\n")
    (dbpath / "pg_ident.conf").write_text(
        "".join(f"private_verify {login} {u}\n" for u in ("fixture", OWNER, "pvnapi"))
    )
    try:
        command("pg_ctl", "-D", dbpath, "start", "-w", "-l", folder / "pg.log")
        db = await connect(folder, port, user="fixture", database="postgres")
        try:
            require(
                dbpath.samefile(await db.fetchval("SHOW data_directory"))
                and await db.fetchval("SHOW listen_addresses") == "",
                "unexpected cluster",
            )
            await db.execute("CREATE ROLE pvnmigrate LOGIN; CREATE ROLE pvnapi LOGIN")
            await db.execute("CREATE DATABASE projectvpn OWNER pvnmigrate")
            await db.execute("""REVOKE ALL ON DATABASE projectvpn FROM PUBLIC;
                                GRANT CONNECT ON DATABASE projectvpn TO pvnapi""")
        finally:
            await db.close()
        command(
            "pg_restore",
            "-w",
            "--no-owner",
            "--exit-on-error",
            "--single-transaction",
            "-U",
            OWNER,
            "-h",
            folder,
            "-p",
            str(port),
            "-d",
            DB,
            body=data,
        )
        db = await connect(folder, port)
        try:
            async with db.transaction(isolation="repeatable_read", readonly=True):
                restored = await manifest(db)
                require(restored == expected, "restored data, permissions or sequences differ")
        finally:
            await db.close()
        db = await connect(folder, port, user="pvnapi")
        try:
            require(
                await db.fetchval("SELECT count(*) FROM payment_orders")
                == expected["tables"]["payment_orders"][0],
                "application role",
            )
        finally:
            await db.close()
    finally:
        if (dbpath / "postmaster.pid").exists():
            command("pg_ctl", "-D", dbpath, "stop", "-m", "fast", "-w")
    return {
        "tables": len(restored["tables"]),
        "sequences": len(restored["sequences"]),
        "grants": len(restored["acl"]),
        "data_equal": True,
        "application_read": True,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("capture", "seal", "restore", "isolated-check"))
    parser.add_argument("--file", type=Path)
    parser.add_argument("--tool", type=Path)
    parser.add_argument("--pg-bin", type=Path)
    args = parser.parse_args()
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    os.umask(0o077)
    if args.action == "capture":
        asyncio.run(capture())
        return
    require(sys.platform == "darwin" and os.getuid() != 0, "Mac account required")
    if args.action == "isolated-check":
        outcome = asyncio.run(restore(Path.cwd(), args.pg_bin, sys.stdin.buffer.read(MAX + 1)))
    else:
        require(
            args.file is not None
            and args.tool is not None
            and args.tool.is_file()
            and args.tool.resolve() == args.tool
            and args.tool.stat().st_uid == os.getuid()
            and not args.tool.stat().st_mode & 0o022,
            "trusted tool required",
        )
        if args.action == "seal":
            outcome = seal(sys.stdin.buffer.read(MAX + 1), args.tool, args.file)
        else:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            import restore_mac

            started = time.monotonic()
            blob = restore_mac.decrypt(args.file, args.tool)
            unpack(blob)
            with restore_mac.volume() as work:
                policy = (
                    "(version 1) (allow default) (deny network-outbound) "
                    f'(allow network-outbound (remote unix-socket (subpath "{work}")))'
                )
                result = run(
                    "/usr/bin/sandbox-exec",
                    "-p",
                    policy,
                    sys.executable,
                    "-IB",
                    Path(__file__).resolve(),
                    "isolated-check",
                    "--pg-bin",
                    args.pg_bin.resolve(strict=True),
                    env={
                        "HOME": str(work),
                        "TMPDIR": str(work),
                        "PATH": "/usr/bin:/bin",
                        "LC_ALL": "C",
                    },
                    cwd=work,
                    body=blob,
                    timeout=240,
                )
                outcome = json.loads(result)
            require(not work.exists(), "temporary storage still attached")
            outcome.update(cleanup=True, seconds=round(time.monotonic() - started, 1))
    print(json.dumps(outcome, sort_keys=True))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001 - production rows and credentials stay out of logs
        sys.exit("ProjectVPN snapshot failed: " + type(exc).__name__)
