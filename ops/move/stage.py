"""Read a pinned ZIP on stdin. Prepare a private, inactive directory on Ubuntu 24.04.

No service manager calls, network installs, migrations, service startup or live configuration.
Pass both the archive SHA-256 and source revision from the trusted build machine.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import zipfile
from pathlib import Path, PurePosixPath

MIB = 1024 * 1024
MAX_ARCHIVE = 80 * MIB
ROLES = ("yandex", "netherlands")
FAMILY_RENDER = frozenset({
    "shop_bot/__init__.py",
    "shop_bot/apps/bot/__init__.py",
    "shop_bot/apps/bot/account_views.py",
    "shop_bot/apps/bot/keyboards.py",
    "shop_bot/apps/bot/notification_views.py",
    "shop_bot/apps/bot/payment_views.py",
    "shop_bot/domain/services/offer.py",
    "shop_bot/schemas/bot.py",
})
# Neither the ASGI lifespans nor the worker main function may run during inspection.
PROBE = """
import os, sys
def offline(event, args):
    if event in {"socket.connect", "socket.bind", "socket.sendto", "socket.getaddrinfo",
                 "socket.gethostbyname", "subprocess.Popen", "os.system"}:
        raise RuntimeError("offline check: forbidden operation " + event)
sys.addaudithook(offline)
sys.path.insert(0, os.path.abspath("payload/src"))
from shop_bot.core.config import get_settings
s = get_settings()
if (s.is_production or s.host != "127.0.0.1" or s.customer_messages_enabled
    or s.capacity_notifications_enabled or s.auto_seed_demo_data or s.demo_node_auto_register
    or not s.new_sales_paused or s.node_agent_runtime_mode != "stub" or s.panel_mode != "stub"):
    raise RuntimeError("unsafe defaults")
if s.service_mode == "api":
    from shop_bot.apps.worker.main import WorkerSettings
    from shop_bot.apps.api.main import create_app
    if not WorkerSettings.functions or s.port != 18080:
        raise RuntimeError("worker or api settings")
    required = {"/health/live", "/health/ready"}
elif s.service_mode == "node_agent" and s.port == 18090:
    from shop_bot.apps.node_agent.main import create_app
    from shop_bot.infrastructure.xui import XuiClient
    required = {"/health", "/clients/provision", "/clients/revoke"}
else:
    raise RuntimeError("unexpected service mode")
paths = set(create_app().openapi()["paths"])
if any(not any(path.endswith(suffix) for path in paths) for suffix in required):
    raise RuntimeError("missing routes")
print(len(paths))
"""


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def inspect_bundle(data, role, revision, digest):
    require(len(data) <= MAX_ARCHIVE and sha(data) == digest, "archive checksum")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        entries = archive.infolist()
        names = {e.filename for e in entries}
        require(0 < len(entries) == len(names) <= 1500, "archive names")
        require(sum(e.file_size for e in entries) <= 160 * MIB, "uncompressed size")
        for entry in entries:
            name = entry.filename
            path = PurePosixPath(name)
            require(
                stat.S_ISREG(entry.external_attr >> 16)
                and re.fullmatch(r"[a-zA-Z0-9._+/@-]{1,224}", name)
                and not path.is_absolute()
                and path.as_posix() == name
                and all(not p.startswith(".") for p in path.parts),
                "unsafe archive entry",
            )
        require(
            json.loads(archive.read("RELEASE.json"))
            == {
                "role": role,
                "revision": revision,
                "active": False,
                "messages": False,
                "payments": False,
            },
            "source or role mismatch",
        )
        manifest = archive.read("SHA256SUMS").decode().splitlines()
        expected = sorted(names - {"SHA256SUMS"})
        require(len(expected) == len(manifest), "file count")
        for line, name in zip(manifest, expected, strict=True):
            require(line == f"{sha(archive.read(name))}  {name}", "file hash mismatch")
        if role == "netherlands":
            require(
                all(
                    n.startswith(("wheels/", "src/shop_bot/"))
                    or n
                    in {
                        "SHA256SUMS",
                        "RELEASE.json",
                        "runtime.lock",
                        "templates/staging.env.example",
                    }
                    for n in names
                ),
                "unexpected node file",
            )
            require(
                not any(
                    n.startswith(
                        (
                            "src/shop_bot/apps/api/",
                            "src/shop_bot/apps/worker/",
                            "src/shop_bot/apps/bot/",
                            "src/shop_bot/application/",
                            "src/shop_bot/infrastructure/persistence/",
                        )
                    )
                    for n in names
                ),
                "control code on node",
            )
            required = {
                "src/shop_bot/apps/node_agent/main.py",
                "src/shop_bot/infrastructure/xui.py",
            }
        else:
            required = {
                "family/app/web/dist/index.html",
                "family/app/admin/vpn.py",
                "family/app/migrations/029_vpn_intents.sql",
                "family/app/migrations/030_vpn_support.sql",
                "src/shop_bot/apps/api/main.py",
                "src/shop_bot/apps/worker/main.py",
                "templates/family-vpn-api.socket",
                "templates/family-vpn-api.service",
            }
            family_render = {
                n.removeprefix("family/app/")
                for n in names
                if n.startswith("family/app/shop_bot/")
            }
            if family_render or "family/app/vpn_bridge/interface.py" in names:
                require(family_render == FAMILY_RENDER, "unexpected or incomplete Family render library")
                for path in family_render:
                    original = "src/" + path
                    if original in names:
                        require(
                            archive.read("family/app/" + path) == archive.read(original),
                            "Family render source mismatch",
                        )
            if "family/app/admin/soter.py" in names:
                for part in ("index.html", "assets/app.js", "assets/family.js", "assets/styles.css"):
                    ui = "family/app/admin/soter_ui/" + part
                    original = "src/shop_bot/apps/api/static/admin/" + part
                    require(
                        ui in names and original in names and archive.read(ui) == archive.read(original),
                        "Soter and ProjectVPN UI mismatch",
                    )
                icon = "family/app/web/dist/assets/soter-icon.svg"
                original_icon = "src/shop_bot/apps/api/static/admin/assets/soter-icon.svg"
                if b'/assets/soter-icon.svg' in archive.read("family/app/admin/soter_ui/index.html"):
                    require(
                        icon in names and original_icon in names
                        and archive.read(icon) == archive.read(original_icon),
                        "Soter favicon mismatch",
                    )
            if "family/app/vpn_bridge/devices.py" in names:
                require("family/app/vpn_bridge/connection_guide.json" in names, "missing VPN guide")
            for file in ("main.py", "deploy/yandex/check_telegram.py"):
                require(
                    b"from family_api import Bot\n" in archive.read("family/app/" + file),
                    "Telegram transport",
                )
            require(
                not any(
                    n.startswith(("src/shop_bot/apps/bot/", "src/shop_bot/apps/node_agent/"))
                    for n in names
                ),
                "duplicate bot or node",
            )
        require(required <= names, "incomplete kit")
    return len(names)


def workspace(revision, digest):
    home = Path.home()
    require(
        home.is_absolute()
        and home == home.resolve()
        and home.stat().st_uid == os.getuid()
        and home.stat().st_mode & 0o022 == 0,
        "unsafe home",
    )
    parent = home / "projectvpn-prep"
    parent.mkdir(mode=0o700, exist_ok=True)
    st = parent.lstat()
    require(
        stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() and stat.S_IMODE(st.st_mode) == 0o700,
        "unsafe parent",
    )
    require(shutil.disk_usage(parent).free >= 2048 * MIB, "disk reserve")
    dest = parent / (revision[:12] + "-" + digest[:12])
    dest.mkdir(mode=0o700)
    return dest


def unpack(dest, data):
    archive = dest / "bundle.zip"
    with archive.open("xb") as file:
        file.write(data)
    require(sha(archive.read_bytes()) == sha(data), "archive on disk")
    payload = dest / "payload"
    with zipfile.ZipFile(archive) as source:
        for name in source.namelist():
            file = payload / name
            file.parent.mkdir(parents=True, exist_ok=True)
            with file.open("xb") as out:
                out.write(source.read(name))
            require(sha(file.read_bytes()) == sha(source.read(name)), "unpacked file")
            if file.suffix == ".py":
                compile(file.read_bytes(), name, "exec", dont_inherit=True)
    return payload


def verify(dest, payload, role):
    tmp = dest / "tmp"
    tmp.mkdir()
    env = {
        "HOME": str(dest),
        "TMPDIR": str(tmp),
        "PATH": "/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PIP_CONFIG_FILE": os.devnull,
    }

    def call(args):
        result = subprocess.run(
            args,
            cwd=dest,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if result.returncode:
            # No environment dump. Output only comes from the isolated, synthetic check.
            raise RuntimeError((result.stderr or result.stdout)[-1600:])
        return result.stdout.strip()

    py = dest / "venv/bin/python"
    call([sys.executable, "-IB", "-m", "venv", "--copies", "venv"])
    pip = [
        str(py),
        "-IB",
        "-m",
        "pip",
        "--disable-pip-version-check",
        "--no-cache-dir",
        "--no-input",
    ]
    call(
        [
            *pip,
            "install",
            "--no-index",
            "--no-compile",
            "--no-deps",
            "--require-hashes",
            "--only-binary=:all:",
            "--find-links=payload/wheels",
            "-r",
            "payload/runtime.lock",
        ]
    )
    call([*pip, "check"])
    units = False
    if role == "yandex":
        paths = [
            str(payload / "templates" / ("family-vpn-api." + ext)) for ext in ("socket", "service")
        ]
        call(["systemd-analyze", "--generators=no", "--man=no", "verify", *paths])
        units = True
    for line in (payload / "templates/staging.env.example").read_text().splitlines():
        key, value = line.split("=", 1)
        require(
            key
            in {
                "APP_ENV",
                "HOST",
                "AUTO_SEED_DEMO_DATA",
                "DEMO_NODE_AUTO_REGISTER",
                "NODE_AGENT_RUNTIME_MODE",
                "PANEL_MODE",
                "CUSTOMER_MESSAGES_ENABLED",
                "CAPACITY_NOTIFICATIONS_ENABLED",
                "NEW_SALES_PAUSED",
                "SERVICE_MODE",
                "PORT",
            },
            "unexpected variable",
        )
        env[key] = value
    require(env["SERVICE_MODE"] == ("api" if role == "yandex" else "node_agent"), "wrong mode")
    return {
        "routes": int(call([str(py), "-IB", "-c", PROBE]).splitlines()[-1]),
        "unit_syntax": units,
        "wheels": len(list((payload / "wheels").glob("*.whl"))),
        "family_wheels_stored": len(list((payload / "family/wheels").glob("*.whl"))),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=ROLES)
    parser.add_argument("revision")
    parser.add_argument("sha256")
    args = parser.parse_args()
    require(
        re.fullmatch("[0-9a-f]{40}", args.revision) and re.fullmatch("[0-9a-f]{64}", args.sha256),
        "invalid reference",
    )
    require(sys.version_info[:2] == (3, 12) and os.uname().machine == "x86_64", "target platform")
    os.umask(0o077)
    os.nice(10)
    data = sys.stdin.buffer.read(MAX_ARCHIVE + 1)
    count = inspect_bundle(data, args.role, args.revision, args.sha256)
    dest = workspace(args.revision, args.sha256)
    payload = unpack(dest, data)
    del data
    checks = verify(dest, payload, args.role)
    record = {
        "role": args.role,
        "release": dest.name,
        "revision": args.revision,
        "archive_sha256": args.sha256,
        "files": count,
        "active": False,
        **checks,
    }
    with (dest / "VERIFIED.json").open("x") as f:
        print(json.dumps(record, sort_keys=True), file=f)
    print(json.dumps(record, sort_keys=True))


if __name__ == "__main__":
    main()
