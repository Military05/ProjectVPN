"""Bootstrap only the private ProjectVPN database and queue. Leave Family PostgreSQL alone."""

from __future__ import annotations

import os
import pwd
import secrets
import stat
import subprocess
import time
from pathlib import Path

CONF = Path("/etc/projectvpn")
BIN = Path("/opt/projectvpn/runtime/usr")
PG = BIN / "lib/postgresql/16/bin"
LIB = BIN / "lib/x86_64-linux-gnu"
UNITS = Path("/etc/systemd/system")
DATA = Path("/var/lib/projectvpn-db")
SOCKET = "/run/projectvpn-db"
HARDEN = """NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectControlGroups=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
RestrictSUIDSGID=yes
LockPersonality=yes
CapabilityBoundingSet=
UMask=0077
LimitCORE=0
"""
SLICE = """[Unit]
Description=ProjectVPN private service limits
[Slice]
CPUQuota=80%
CPUWeight=35
IOWeight=30
MemoryHigh=896M
MemoryMax=1152M
TasksMax=200
"""
DB = f"""[Unit]
Description=ProjectVPN PostgreSQL 16 (local peer only)
After=local-fs.target
[Service]
Type=notify
User=pvnpg
Group=pvnpg
Slice=projectvpn.slice
StateDirectory=projectvpn-db
StateDirectoryMode=0700
RuntimeDirectory=projectvpn-db
RuntimeDirectoryMode=0755
WorkingDirectory={DATA}
Environment=LD_LIBRARY_PATH={LIB}
ExecStart={PG}/postgres -D {DATA}/data
Restart=on-failure
RestartSec=10
TimeoutStartSec=90
TimeoutStopSec=90
KillSignal=SIGINT
KillMode=mixed
RestrictAddressFamilies=AF_UNIX
MemoryMax=350M
TasksMax=68
{HARDEN}
[Install]
WantedBy=multi-user.target
"""
CACHE = f"""[Unit]
Description=ProjectVPN local Redis queue
After=local-fs.target
[Service]
Type=exec
User=pvncache
Group=pvncache
Slice=projectvpn.slice
StateDirectory=projectvpn-cache
StateDirectoryMode=0700
WorkingDirectory=/var/lib/projectvpn-cache
Environment=LD_LIBRARY_PATH={LIB}
LoadCredential=redis.conf:{CONF}/redis.conf
ExecStart={BIN}/bin/redis-server %d/redis.conf
Restart=on-failure
RestartSec=10
TimeoutStopSec=45
RestrictAddressFamilies=AF_UNIX AF_INET
IPAddressDeny=any
IPAddressAllow=localhost
MemoryMax=140M
TasksMax=20
{HARDEN}
[Install]
WantedBy=multi-user.target
"""


def require(ok, label):
    if not ok:
        print("stopped:", label, flush=True)
        raise RuntimeError(label)


def run(*argv, data=None, user=None, timeout=60, ok=(0,)):
    cmd = list(argv)
    if user:
        cmd = [
            "/usr/sbin/runuser",
            "-u",
            user,
            "--",
            "/usr/bin/env",
            "-i",
            "PATH=/usr/bin:/bin",
            "LC_ALL=C",
            "LD_LIBRARY_PATH=" + str(LIB),
            *cmd,
        ]
    p = subprocess.run(
        cmd, cwd="/", input=data, capture_output=True, timeout=timeout, check=False, text=True
    )
    if p.returncode not in ok:
        print(
            "failed",
            Path(argv[0]).name,
            p.returncode,
            [
                x
                for x in (
                    "does not exist",
                    "permission denied",
                    "Permission denied",
                    "not found",
                    "could not access",
                    "locale",
                    "timed out",
                    "could not open",
                    "already exists",
                    "read-only",
                    "failed",
                    "Failed",
                )
                if x in p.stderr
            ],
            flush=True,
        )
        raise RuntimeError("installation")
    return p.stdout.strip()


def account(name):
    try:
        info = pwd.getpwnam(name)
    except KeyError:
        run(
            "useradd",
            "--system",
            "--user-group",
            "--no-create-home",
            "--home-dir",
            "/nonexistent",
            "--shell",
            "/usr/sbin/nologin",
            "--comment",
            "ProjectVPN role",
            name,
        )
        info = pwd.getpwnam(name)
    require(
        0 < info.pw_uid < 1000
        and info.pw_shell == "/usr/sbin/nologin"
        and info.pw_gecos == "ProjectVPN role",
        "account collision",
    )
    return info


def write(path, content, mode=0o600):
    if path.exists():
        require(
            path.resolve() == path
            and path.stat().st_uid == 0
            and stat.S_IMODE(path.stat().st_mode) == mode
            and path.read_text() == content,
            "existing file differs: " + path.name,
        )
        return
    with path.open("x") as f:
        os.fchmod(f.fileno(), mode)
        f.write(content)
        f.flush()
        os.fsync(f.fileno())


def sql(stmt, db="postgres", role="pvnpg"):
    return run(
        PG / "psql",
        "-XqAtw",
        "--set=ON_ERROR_STOP=1",
        "-h",
        SOCKET,
        "-d",
        db,
        data=stmt + "\n",
        user=role,
        timeout=25,
    )


def setup():
    os.umask(0o077)
    require(
        os.geteuid() == 0 and (BIN.parent / "packages.json").is_file(), "prepare binaries first"
    )
    CONF.mkdir(mode=0o700, exist_ok=True)
    require(
        CONF.resolve() == CONF and CONF.stat().st_uid == 0 and not CONF.stat().st_mode & 0o077,
        "configuration",
    )
    for name in ("pvnpg", "pvncache", "pvnapi", "pvnmigrate"):
        account(name)
    if not DATA.exists():
        DATA.mkdir(mode=0o700)
        info = pwd.getpwnam("pvnpg")
        os.chown(DATA, info.pw_uid, info.pw_gid)
    require(
        DATA.resolve() == DATA and DATA.stat().st_uid == pwd.getpwnam("pvnpg").pw_uid,
        "data directory",
    )
    folder = DATA / "data"
    if not folder.exists():
        run(
            PG / "initdb",
            "-D",
            folder,
            "--locale=C",
            "-E",
            "UTF8",
            "--auth-host=reject",
            "--auth-local=peer",
            "--data-checksums",
            "-U",
            "pvnpg",
            user="pvnpg",
        )
        with (folder / "postgresql.conf").open("a") as f:
            f.write("""
listen_addresses = ''
unix_socket_directories = '/run/projectvpn-db'
unix_socket_permissions = 0777
shared_buffers = '48MB'
work_mem = '2MB'
maintenance_work_mem = '24MB'
max_connections = 40
max_wal_size = '256MB'
min_wal_size = '64MB'
jit = off
log_statement = 'none'
log_min_error_statement = 'panic'
log_parameter_max_length_on_error = 0
timezone = 'UTC'
""")
        (folder / "pg_hba.conf").write_text(
            "local all pvnpg peer\nlocal projectvpn pvnmigrate,pvnapi peer\nlocal all all reject\n"
        )
    require(
        (folder / "PG_VERSION").read_text().strip() == "16"
        and "unix_socket_directories = '/run/projectvpn-db'"
        in (folder / "postgresql.conf").read_text(),
        "private cluster",
    )
    if not (CONF / "redis.conf").exists():
        require(not run("ss", "-lntH", "sport = :16379"), "cache port in use")
        write(
            CONF / "redis.conf",
            f"""bind 127.0.0.1
port 16379
protected-mode yes
requirepass {secrets.token_hex(32)}
dir /var/lib/projectvpn-cache
maxmemory 64mb
maxmemory-policy noeviction
appendonly yes
appendfsync everysec
save ""
loglevel warning
""",
        )
    for name, contents in [
        ("projectvpn.slice", SLICE),
        ("projectvpn-db.service", DB),
        ("projectvpn-cache.service", CACHE),
    ]:
        write(UNITS / name, contents, 0o644)
    run(
        "systemd-analyze",
        "--generators=no",
        "--man=no",
        "verify",
        UNITS / "projectvpn-db.service",
        UNITS / "projectvpn-cache.service",
    )
    run("systemctl", "daemon-reload")
    run("systemctl", "start", "projectvpn-db.service", "projectvpn-cache.service", timeout=115)
    require(
        sql(
            "SELECT current_setting('listen_addresses') = '' AND current_setting('server_version_num')::int/10000=16;"
        )
        == "t",
        "cluster identity",
    )
    for role in ("pvnmigrate", "pvnapi"):
        if sql(f"SELECT count(*) FROM pg_roles WHERE rolname='{role}';") == "0":
            sql(f"CREATE ROLE {role} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION;")
    if sql("SELECT count(*) FROM pg_database WHERE datname='projectvpn';") == "0":
        sql("CREATE DATABASE projectvpn OWNER pvnmigrate;")
    sql(
        """REVOKE ALL ON DATABASE projectvpn FROM public;
           GRANT CONNECT ON DATABASE projectvpn TO pvnapi;
           REVOKE CREATE ON SCHEMA public FROM PUBLIC;
           GRANT USAGE ON SCHEMA public TO pvnapi;
           ALTER DEFAULT PRIVILEGES FOR ROLE pvnmigrate IN SCHEMA public
             GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO pvnapi;
           ALTER DEFAULT PRIVILEGES FOR ROLE pvnmigrate IN SCHEMA public
             GRANT USAGE, SELECT ON SEQUENCES TO pvnapi;""",
        db="projectvpn",
    )
    require(sql("SELECT current_user='pvnapi';", "projectvpn", "pvnapi") == "t", "app peer")
    for _ in range(15):
        if run("ss", "-lntH", "sport = :16379"):
            break
        time.sleep(0.2)
    require("127.0.0.1:16379" in run("ss", "-lntH", "sport = :16379"), "cache loopback")
    print("isolated PostgreSQL 16 and Redis 7 are running; local peer validated")


if __name__ == "__main__":
    setup()
