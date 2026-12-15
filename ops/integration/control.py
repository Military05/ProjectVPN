"""Install the private control plane from the owner's previously verified, pinned archive."""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from zipfile import ZipFile

from yandex_data import CONF, HARDEN, UNITS, require, run, sql, write

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "move"))
from stage import MAX_ARCHIVE, inspect_bundle

ROOT = Path("/opt/projectvpn")
SOCK = "family-vpn-api.socket"


def deploy_files(source, digest, revision):
    require(
        re.fullmatch("[0-9a-f]{40}", revision) and re.fullmatch("[0-9a-f]{64}", digest),
        "release reference",
    )
    dest = ROOT / "releases" / revision[:12]
    require(dest.resolve() == dest and ROOT.stat().st_uid == 0, "release path")
    with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        require(stat.S_ISREG(os.fstat(stream.fileno()).st_mode), "archive")
        data = stream.read(MAX_ARCHIVE + 1)
    inspect_bundle(data, "yandex", revision, digest)
    if dest.exists():
        require(
            (dest / ".verified").read_text() == digest and dest.stat().st_uid == 0,
            "release mismatch",
        )
        with ZipFile(io.BytesIO(data)) as archive:
            require(
                all((dest / n).read_bytes() == archive.read(n) for n in archive.namelist()),
                "installation changed",
            )
        return dest
    parent = dest.parent
    parent.mkdir(exist_ok=True, mode=0o755)
    temp = parent / ("." + dest.name + ".new")
    temp.mkdir(mode=0o755)
    try:
        with ZipFile(io.BytesIO(data)) as archive:
            for name in archive.namelist():
                path = temp / name
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("xb") as local:
                    local.write(archive.read(name))
                path.chmod(0o644)
                require(path.read_bytes() == archive.read(name), "release on disk")
        write(temp / ".verified", digest, 0o644)
        temp.rename(dest)
    finally:
        if temp.is_dir() and not temp.is_symlink():
            shutil.rmtree(temp)
    print("release contents verified", flush=True)
    return dest


def execute(args, env, cwd, user=None, timeout=140):
    cmd = (
        list(args)
        if not user
        else [
            "/usr/sbin/runuser",
            "-u",
            user,
            "--",
            "/usr/bin/env",
            "-i",
            *(f"{k}={v}" for k, v in env.items()),
            *args,
        ]
    )
    p = subprocess.run(
        cmd, cwd=cwd, env=env, capture_output=True, timeout=timeout, check=False, text=True
    )
    if p.returncode:
        # Arguments and connection strings should never be logged.
        print(
            "failed step",
            Path(args[0]).name,
            [
                x
                for x in (
                    "IntegrityError",
                    "UndefinedTableError",
                    "SyntaxError",
                    "OperationalError",
                    "ConnectionRefusedError",
                    "PermissionError",
                    "Permission denied",
                    "No such file",
                    "Authentication",
                    "not found",
                    "ModuleNotFoundError",
                    "InvalidAuthorization",
                    "InvalidPassword",
                    "TypeError",
                    "ValueError",
                    "required",
                    "RuntimeError",
                    "alembic",
                    "InvalidCatalogName",
                    "ProgrammingError",
                    "InsufficientPrivilege",
                    "TimeoutError",
                    "ValidationError",
                )
                if x in p.stderr
            ],
            flush=True,
        )
        raise RuntimeError("installation")
    return p.stdout


def runtime(dest):
    venv = dest / "venv"
    py = venv / "bin/python"
    env = {
        "PATH": "/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "PIP_CONFIG_FILE": os.devnull,
        "PYTHONDONTWRITEBYTECODE": "1",
        "HOME": "/nonexistent",
    }
    if not py.is_file():
        execute(["/usr/bin/python3", "-IB", "-m", "venv", "--copies", "venv"], env, dest)
    pip = [py, "-IB", "-m", "pip", "--no-input", "--no-cache-dir", "--disable-pip-version-check"]
    execute(
        [
            *pip,
            "install",
            "--no-index",
            "--require-hashes",
            "--only-binary=:all:",
            "--no-deps",
            "--no-compile",
            "--find-links=wheels",
            "-r",
            "runtime.lock",
        ],
        env,
        dest,
    )
    execute([*pip, "check"], env, dest)
    env.update(
        PYTHONPATH=str(dest / "src"),
        DATABASE_URL="postgresql+asyncpg://pvnmigrate@/projectvpn?host=/run/projectvpn-db",
    )
    require(
        sql(
            "SELECT current_database()='projectvpn' AND current_user='pvnmigrate' AND "
            "current_setting('listen_addresses')='';",
            "projectvpn",
            "pvnmigrate",
        )
        == "t",
        "database identity",
    )
    execute([py, "-BP", "-m", "alembic", "upgrade", "head"], env, dest, user="pvnmigrate")
    version = sql("SELECT version_num FROM alembic_version;", "projectvpn", "pvnapi")
    require(version == "20261215_0023", "schema head")
    require(
        sql("SELECT count(*) FROM payment_orders;", "projectvpn", "pvnapi") == "0",
        "unexpected orders",
    )
    print("runtime and private schema ready", flush=True)


def service(role, dest):
    profiles = (
        "LoadCredential=family.profiles:/etc/projectvpn/family.profiles" if role == "api" else ""
    )
    return f"""[Unit]
Description=ProjectVPN private Family {role}
After=projectvpn-db.service projectvpn-cache.service
Wants=projectvpn-db.service projectvpn-cache.service
StartLimitIntervalSec=90
StartLimitBurst=6

[Service]
Type=exec
Slice=projectvpn.slice
User=pvnapi
Group=pvnapi
WorkingDirectory={dest}
Environment=LANG=C.UTF-8
Environment=PYTHONPATH={dest}/src
Environment=PYTHONDONTWRITEBYTECODE=1
EnvironmentFile={CONF}/{role}.env
{profiles}
ExecStart={dest}/venv/bin/python -BP -m shop_bot.apps.{role}
Restart=on-failure
RestartSec=8
TimeoutStopSec=95
KillSignal=SIGTERM
MemoryMax=310M
TasksMax=45
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
IPAddressDeny=any
IPAddressAllow=localhost
{HARDEN}
[Install]
WantedBy=multi-user.target
"""


def check_health():
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for _ in range(35):
        try:
            with op.open("http://127.0.0.1:18080/health/ready", timeout=1.5) as r:
                if r.status == 200 and json.load(r) == {"status": "ready"}:
                    return
        except (OSError, ValueError):
            pass
        time.sleep(0.7)
    raise RuntimeError("API not ready")


def launch(dest):
    units = []
    for role in ("api", "worker"):
        path = UNITS / f"projectvpn-{role}.service"
        if role == "api" and not path.exists():
            require(not run("ss", "-lntH", "sport = :18080"), "API port")
        write(path, service(role, dest), 0o644)
        units.append(path)
    for name in ("family-vpn-api.socket", "family-vpn-api.service"):
        write(UNITS / name, (dest / "templates" / name).read_text(), 0o644)
        units.append(UNITS / name)
    run("systemd-analyze", "--generators=no", "--man=no", "verify", *units)
    run("systemctl", "daemon-reload")
    run("systemctl", "start", "projectvpn-api.service", "projectvpn-worker.service", SOCK)
    check_health()
    require(
        all(
            run("systemctl", "is-active", n) == "active"
            for n in ("projectvpn-api.service", "projectvpn-worker.service", SOCK)
        ),
        "control services",
    )
    print("API ready. Queue worker and isolated Family socket active.", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("sha256")
    parser.add_argument("revision")
    args = parser.parse_args()
    require(
        os.getuid() == 0 and (CONF / "family.profiles").is_file(), "prepare the private credentials"
    )
    os.umask(0o022)
    dest = deploy_files(args.archive, args.sha256, args.revision)
    runtime(dest)
    launch(dest)


if __name__ == "__main__":
    main()
