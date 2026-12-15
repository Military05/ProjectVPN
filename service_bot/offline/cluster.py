"""PG 17 in a private temporary directory. No TCP, inherited DSN or persistent cluster."""

import os
import pwd
import re
import secrets
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path

import psycopg
from migrate import migrate


class Cluster:
    def __init__(self, path, binaries):
        self.home = path
        self.data = path / "data"
        self.binaries = binaries
        self.port = 20000 + secrets.randbelow(40000)

    def call(self, cmd, *args):
        subprocess.run(
            [self.binaries / cmd, "-D", self.data, *args],
            cwd=self.home,
            env={"PATH": "/usr/bin:/bin", "HOME": str(self.home), "LC_ALL": "C"},
            capture_output=True,
            check=True,
            timeout=40,
        )

    def dsn(self, role="svc_bot"):
        if role not in ("fixture", "svc_migrate", "svc_bot", "svc_panel"):
            raise ValueError("Invalid stand role")
        return f"host={self.home} port={self.port} user={role} dbname=postgres connect_timeout=4"

    def initialize(self, *, apply_migrations=True):
        username = pwd.getpwuid(os.getuid()).pw_name
        if not re.fullmatch(r"[a-zA-Z0-9._-]+", username):
            raise ValueError("Unsupported local username")
        self.call(
            "initdb",
            "-U",
            "fixture",
            "--locale=C",
            "-E",
            "UTF8",
            "--auth-host=reject",
            "--auth-local=peer",
            "--data-checksums",
        )
        with (self.data / "postgresql.conf").open("a") as out:
            out.write(
                f"\nlisten_addresses=''\nport={self.port}\nunix_socket_directories='{self.home}'\n"
                "unix_socket_permissions=0700\nshared_buffers='32MB'\nmax_connections=30\n"
            )
        (self.data / "pg_hba.conf").write_text("local postgres all peer map=local_stand\n")
        (self.data / "pg_ident.conf").write_text(
            "".join(
                f"local_stand {username} {role}\n"
                for role in ("fixture", "svc_migrate", "svc_panel", "svc_bot")
            )
        )
        self.call("pg_ctl", "start", "-w", "-l", self.home / "db.log")
        with psycopg.connect(self.dsn("fixture")) as db:
            if (
                db.info.server_version // 10000 != 17
                or db.execute("SHOW listen_addresses").fetchone()[0]
                or not self.data.samefile(db.execute("SHOW data_directory").fetchone()[0])
            ):
                raise RuntimeError("Expected disposable PostgreSQL 17")
            db.execute(
                "CREATE ROLE svc_migrate LOGIN; CREATE ROLE svc_bot LOGIN; "
                "CREATE ROLE svc_panel LOGIN; ALTER DATABASE postgres OWNER TO svc_migrate"
            )
        if apply_migrations:
            with psycopg.connect(self.dsn("svc_migrate"), autocommit=True) as db:
                db.execute("SET search_path TO public, pg_temp")
                migrate(db, grants=True)


@contextmanager
def temporary_cluster(binaries, *, workspace="/tmp", apply_migrations=True):
    if not os.getuid():
        raise ValueError("Run as a regular user")
    with tempfile.TemporaryDirectory(prefix="family-stand-", dir=workspace) as name:
        root = Path(name).resolve()
        if not re.fullmatch(r"/[A-Za-z0-9_./-]{1,82}", str(root)):
            raise ValueError("Use a short local workspace without special characters")
        cluster = Cluster(root, Path(binaries).resolve(strict=True))
        try:
            cluster.initialize(apply_migrations=apply_migrations)
            yield cluster
        finally:
            if (cluster.data / "postmaster.pid").exists():
                cluster.call("pg_ctl", "stop", "-m", "fast", "-w")
