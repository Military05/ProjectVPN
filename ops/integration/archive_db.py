"""Prepare the live ProjectVPN PostgreSQL 16 socket for local backup.

Run prepare, initialize the local vault, then run slot. The Family cluster is separate.
"""

from __future__ import annotations

import argparse
import fcntl
import grp
import os
import re
import stat
import tempfile
import time

from yandex_data import CONF, DATA, PG, SOCKET, account, require, run, sql, write

DB = "projectvpn"
ROLE = "pvnbackup"
SLOT = "projectvpn_archive"
HBA = DATA / "data/pg_hba.conf"
BASE_HBA = "local all pvnpg peer\nlocal projectvpn pvnmigrate,pvnapi peer\nlocal all all reject\n"
ARCHIVE_HBA = BASE_HBA.replace(
    "local all all reject\n",
    "local projectvpn pvnbackup peer\nlocal replication pvnbackup peer\nlocal all all reject\n",
)
ROLE_OWNER = CONF / "archive-db.owner"
SLOT_OWNER = CONF / "archive-slot.owner"
SLOT_CAP = "max_slot_wal_keep_size"


def cluster_identity() -> str:
    require(
        DATA.resolve() == DATA
        and HBA.resolve() == HBA
        and CONF.resolve() == CONF
        and CONF.is_dir()
        and CONF.stat().st_uid == 0
        and not CONF.stat().st_mode & 0o077,
        "private ProjectVPN paths",
    )
    identifier = sql(f"""
        SELECT system_identifier FROM pg_catalog.pg_control_system()
        WHERE current_user = 'pvnpg'
          AND current_setting('server_version_num')::int / 10000 = 16
          AND NOT pg_is_in_recovery()
          AND inet_server_addr() IS NULL
          AND current_setting('listen_addresses') = ''
          AND current_setting('unix_socket_directories') = '{SOCKET}'
          AND current_setting('data_directory') = '{DATA / "data"}'
          AND current_setting('hba_file') = '{HBA}'
          AND current_setting('wal_level') IN ('replica', 'logical')
          AND current_setting('max_wal_senders')::int >= 3
          AND current_setting('max_replication_slots')::int >= 2
          AND EXISTS (SELECT FROM pg_database
              WHERE datname = '{DB}' AND datdba = 'pvnmigrate'::regrole AND datallowconn);
    """)
    require(re.fullmatch(r"[1-9][0-9]{0,19}", identifier), "socket-only ProjectVPN primary")
    return identifier


def owner_matches(path, identity: str) -> bool:
    if not path.exists() and not path.is_symlink():
        return False
    info = path.lstat()
    require(
        stat.S_ISREG(info.st_mode)
        and info.st_uid == 0
        and stat.S_IMODE(info.st_mode) == 0o600
        and path.read_text() == identity + "\n",
        "ownership marker differs: " + path.name,
    )
    return True


def role_state() -> str:
    return sql(f"""
        SELECT rolcanlogin AND rolreplication AND rolinherit
          AND NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolbypassrls)
          AND rolpassword IS NULL AND rolvaliduntil IS NULL
          AND NOT EXISTS (SELECT FROM pg_auth_members m
              WHERE m.member = r.oid AND m.roleid <> 'pg_read_all_data'::regrole)
        FROM pg_authid r WHERE rolname = '{ROLE}';
    """)


def configure_role() -> None:
    info = account(ROLE)
    require(
        info.pw_dir == "/nonexistent"
        and info.pw_gid != 0
        and grp.getgrgid(info.pw_gid).gr_name == ROLE
        and set(os.getgrouplist(ROLE, info.pw_gid)) == {info.pw_gid}
        and run("getent", "shadow", ROLE).split(":")[1].startswith(("!", "*")),
        "pvnbackup system account differs",
    )
    state = role_state()
    require(state in ("", "t"), "pvnbackup database role differs")
    create = f"CREATE ROLE {ROLE} LOGIN REPLICATION;" if not state else ""
    sql(f"""
        BEGIN;
        {create}
        GRANT CONNECT ON DATABASE {DB} TO {ROLE};
        GRANT pg_read_all_data TO {ROLE};
        GRANT EXECUTE ON FUNCTION pg_catalog.pg_control_system(),
            pg_catalog.pg_create_restore_point(text), pg_catalog.pg_switch_wal() TO {ROLE};
        COMMIT;
    """, DB)
    require(role_state() == "t", "backup role privileges")


def hba_contents() -> str:
    info = HBA.lstat()
    require(
        stat.S_ISREG(info.st_mode)
        and info.st_uid == DATA.stat().st_uid
        and not info.st_mode & 0o022,
        "ProjectVPN HBA ownership",
    )
    content = HBA.read_text()
    require(content in (BASE_HBA, ARCHIVE_HBA), "unexpected ProjectVPN HBA")
    require(sql("SELECT count(*) = 0 FROM pg_hba_file_rules WHERE error IS NOT NULL;") == "t",
            "existing HBA syntax")
    return content


def replace_hba(expected: str, replacement: str) -> None:
    info = HBA.stat()
    with tempfile.NamedTemporaryFile(dir=HBA.parent, delete=False) as target:
        path = target.name
        try:
            os.fchown(target.fileno(), info.st_uid, info.st_gid)
            os.fchmod(target.fileno(), stat.S_IMODE(info.st_mode))
            target.write(replacement.encode("ascii"))
            target.flush()
            os.fsync(target.fileno())
            require(HBA.resolve() == HBA and HBA.read_text() == expected, "HBA changed during update")
            os.replace(path, HBA)
        finally:
            if os.path.exists(path):
                os.unlink(path)


def bounded() -> bool:
    return sql(f"SELECT setting::int BETWEEN 1 AND 1024 FROM pg_settings WHERE name = '{SLOT_CAP}';") == "t"


def configure_cap() -> None:
    if bounded():
        return
    require(
        sql(f"""SELECT setting = '-1' AND source = 'default' FROM pg_settings
                 WHERE name = '{SLOT_CAP}';""") == "t",
        "existing slot cap is not the expected default",
    )
    require(sql("SELECT count(*) = 0 FROM pg_replication_slots;") == "t", "existing replication slots")
    # Handle a retry between ALTER SYSTEM and the configuration reload.
    setting = sql(f"""
        SELECT count(*) = 0 OR (
            count(*) = 1 AND bool_and(sourcefile = '{DATA / "data/postgresql.auto.conf"}'
                                      AND setting = '1GB' AND error IS NULL))
        FROM pg_file_settings WHERE name = '{SLOT_CAP}';
    """)
    require(setting == "t", "existing slot cap in configuration files")
    sql(f"ALTER SYSTEM SET {SLOT_CAP} = '1GB';")


def reload() -> None:
    require(sql("SELECT pg_reload_conf();") == "t", "reload ProjectVPN PostgreSQL")


def check(identity: str) -> None:
    require(owner_matches(ROLE_OWNER, identity) and hba_contents() == ARCHIVE_HBA, "peer access prepared")
    require(bounded(), "slot WAL cap is missing or above 1 GB")
    require(role_state() == "t", "backup role privileges")
    ready = sql(f"""
        SELECT current_user = '{ROLE}'
          AND current_database() = '{DB}'
          AND inet_server_addr() IS NULL
          AND (SELECT system_identifier::text = '{identity}' FROM pg_catalog.pg_control_system())
          AND has_table_privilege('public.alembic_version', 'SELECT')
          AND NOT has_table_privilege('public.alembic_version', 'INSERT,UPDATE,DELETE,TRUNCATE')
          AND has_function_privilege('pg_catalog.pg_create_restore_point(text)', 'EXECUTE')
          AND has_function_privilege('pg_catalog.pg_switch_wal()', 'EXECUTE')
          AND (SELECT count(*) >= 0 FROM pg_catalog.pg_replication_slots);
    """, DB, ROLE)
    require(ready == "t", "backup database peer authentication or privileges")
    replication = run(
        PG / "psql", "-XqAtw", "--set=ON_ERROR_STOP=1",
        "-h", SOCKET, "-d", "replication=true", "-c", "IDENTIFY_SYSTEM;",
        user=ROLE, timeout=10,
    )
    require(replication.split("|", 1)[0] == identity, "backup replication peer authentication")


def prepare(identity: str) -> None:
    before = hba_contents()
    if not owner_matches(ROLE_OWNER, identity):
        require(not role_state() and before == BASE_HBA, "unowned backup role or HBA")
        write(ROLE_OWNER, identity + "\n")
    configure_cap()
    configure_role()
    if before != ARCHIVE_HBA:
        replace_hba(before, ARCHIVE_HBA)
    try:
        # ProjectVPN's database stays online. Neither Family nor the bot is involved.
        hba_contents()
        reload()
        for _ in range(25):
            if bounded():
                break
            time.sleep(0.2)
        check(identity)
    except Exception:
        if before != ARCHIVE_HBA:
            replace_hba(ARCHIVE_HBA, before)
            reload()
        raise
    print("ProjectVPN archive role, local peer and bounded WAL verified")


def ensure_slot(identity: str) -> None:
    check(identity)
    others = sql(f"SELECT count(*) FROM pg_replication_slots WHERE slot_name <> '{SLOT}';")
    require(others == "0", "foreign replication slot")
    existing = sql(f"""
        SELECT slot_type = 'physical' AND NOT temporary AND plugin IS NULL
          AND wal_status IS DISTINCT FROM 'lost'
        FROM pg_replication_slots WHERE slot_name = '{SLOT}';
    """)
    owned = owner_matches(SLOT_OWNER, identity)
    require(not existing or (owned and existing == "t"), "unowned or unusable archive slot")
    if not existing:
        if not owned:
            write(SLOT_OWNER, identity + "\n")
        require(sql(f"SELECT slot_name FROM pg_create_physical_replication_slot('{SLOT}', true);") == SLOT,
                "create bounded physical slot")
    print("ProjectVPN physical archive slot ready")


def main() -> None:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("action", choices=("prepare", "check", "slot"))
    args = cli.parse_args()
    require(os.geteuid() == 0, "root only")
    os.umask(0o077)
    identity = cluster_identity()
    with os.fdopen(os.open(CONF / "archive-db.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.action == "prepare":
            prepare(identity)
        elif args.action == "slot":
            ensure_slot(identity)
        else:
            check(identity)
            print("ProjectVPN archive database checks passed")


if __name__ == "__main__":
    main()
