"""Build offline, role-specific *inactive* Linux kits from a committed revision."""

from __future__ import annotations

import argparse
import email
import hashlib
import io
import json
import os
import re
import subprocess
import tarfile
import zipfile
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name, parse_wheel_filename

ROOT = Path(__file__).resolve().parents[2]
NODE_MODULES = {
    "__init__",
    "apps/node_agent/__init__",
    "apps/node_agent/__main__",
    "apps/node_agent/config",
    "apps/node_agent/main",
    "apps/node_agent/family",
    "apps/node_agent/routes",
    "apps/node_agent/runtime",
    "core/config",
    "core/logging",
    "core/observability",
    "core/shutdown",
    "core/telemetry",
    "core/time",
    "domain/errors",
    "domain/entities/node",
    "domain/entities/vpn_expiry",
    "domain/vpn/__init__",
    "domain/vpn/expiry",
    "infrastructure/expiry_stub",
    "infrastructure/xui",
    "infrastructure/nodes/auth",
    "infrastructure/nodes/idempotency",
    "schemas/nodes",
}
NODE_ROOTS = [
    "fastapi",
    "httpx",
    "orjson",
    "uvicorn",
    "pydantic",
    "pydantic-settings",
    "prometheus-client",
    "prometheus-fastapi-instrumentator",
    "opentelemetry-api",
    "opentelemetry-sdk",
    "opentelemetry-instrumentation-fastapi",
    "opentelemetry-instrumentation-logging",
    "opentelemetry-exporter-otlp-proto-http",
    "structlog",
    "sentry-sdk",
]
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
FAMILY_DEPLOY = {
    "linux.lock.txt",
    "audit.py",
    "backup.sh",
    "check_telegram.py",
    "extra.py",
    "launch.py",
    "verify_all.py",
}
FAMILY_OPS = {
    "notify.py",
    "monitor/monitor.py",
    "backup/verify.py",
    "offsite/seal.py",
    "offsite/send.py",
}
SAFE_DEFAULTS = """APP_ENV=staging
HOST=127.0.0.1
AUTO_SEED_DEMO_DATA=false
DEMO_NODE_AUTO_REGISTER=false
NODE_AGENT_RUNTIME_MODE=stub
PANEL_MODE=stub
CUSTOMER_MESSAGES_ENABLED=false
CAPACITY_NOTIFICATIONS_ENABLED=false
NEW_SALES_PAUSED=true
"""


def digest(data):
    return hashlib.sha256(data).hexdigest()


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT)


def read_tree(revision):
    buf = git(
        "archive",
        "--format=tar",
        revision,
        "src/shop_bot",
        "alembic",
        "alembic.ini",
        "requirements/runtime.lock",
        "service_bot",
        "ops/move/yandex",
    )
    with tarfile.open(fileobj=io.BytesIO(buf)) as archive:
        return {f.name: archive.extractfile(f).read() for f in archive if f.isfile()}


def checked_wheels(folder, lock):
    """One exact, hash-locked wheel per distribution. Refuse extra files."""
    pins = {}
    for line in re.sub(r"\\\n[ \t]*", " ", lock.decode()).splitlines():
        if line.strip() and not line.lstrip().startswith("#"):
            pin, *flags = line.split()
            name, version = pin.split("==")
            pins[canonicalize_name(name)] = (version, set(flags))
    wheels = {}
    for file in sorted(folder.glob("*.whl")):
        name, version, _, _ = parse_wheel_filename(file.name)
        data = file.read_bytes()
        flag = "--hash=sha256:" + digest(data)
        if (
            file.is_symlink()
            or name in wheels
            or name not in pins
            or pins[name][0] != str(version)
            or flag not in pins[name][1]
        ):
            raise ValueError(f"Unverified or duplicate wheel: {file.name}")
        wheels[name] = (file.name, data, f"{name}=={version} {flag}\n")
    if not wheels or pins.keys() != wheels.keys():
        raise ValueError(f"Incomplete wheelhouse: {sorted(pins.keys() - wheels.keys())}")
    return wheels


def node_closure(wheels):
    target = {
        "python_version": "3.12",
        "python_full_version": "3.12.3",
        "sys_platform": "linux",
        "platform_system": "Linux",
        "platform_machine": "x86_64",
        "extra": "",
    }
    todo = NODE_ROOTS.copy()
    selected = {}
    while todo:
        key = canonicalize_name(todo.pop())
        if key in selected:
            continue
        selected[key] = wheels[key]
        with zipfile.ZipFile(io.BytesIO(wheels[key][1])) as wheel:
            (meta,) = (name for name in wheel.namelist() if name.endswith(".dist-info/METADATA"))
            deps = email.message_from_bytes(wheel.read(meta)).get_all("Requires-Dist", [])
        for raw in deps:
            dep = Requirement(raw)
            if not dep.marker or dep.marker.evaluate(target):
                todo.append(dep.name)
    if {"aiogram", "asyncpg", "sqlalchemy", "alembic", "redis", "arq"} & selected.keys():
        raise ValueError("Unexpected control-plane dependency on node")
    return selected


def add_runtime(files, wheels, role):
    files.update({"wheels/" + name: data for name, data, _ in wheels.values()})
    files["runtime.lock"] = "".join(wheels[k][2] for k in sorted(wheels)).encode()
    mode, port = ("api", 18080) if role == "yandex" else ("node_agent", 18090)
    files["templates/staging.env.example"] = (
        SAFE_DEFAULTS + f"SERVICE_MODE={mode}\nPORT={port}\n"
    ).encode()


def family_files(tree, family_wheels):
    result = {}
    for path, data in tree.items():
        if not path.startswith("service_bot/"):
            continue
        name = path.removeprefix("service_bot/")
        rel = name.removeprefix("deploy/resilience/")
        if rel != name and rel in FAMILY_OPS:
            result["family/reliability/" + rel] = data
            continue
        if not (
            re.fullmatch(r"(?:(?:admin|vpn_bridge)/)?(?!test_|conftest\.)[a-z_0-9]+\.py", name)
            or re.fullmatch(r"assets/(?:cards|mascots)/[a-z0-9-]+\.jpg", name)
            or re.fullmatch(r"migrations/[0-9]{3}_[a-z0-9_]+\.sql", name)
            or name in {"grants.sql", "requirements.txt"}
            or (
                name.startswith("deploy/yandex/")
                and name.removeprefix("deploy/yandex/") in FAMILY_DEPLOY
            )
        ):
            continue
        if name in {"main.py", "deploy/yandex/check_telegram.py"}:
            if data.count(b"from aiogram import Bot\n") != 1:
                raise ValueError("Family Telegram import changed")
            data = data.replace(b"from aiogram import Bot\n", b"from family_api import Bot\n")
        result["family/app/" + name] = data
    # Both interfaces use the same presentation code. Leave the broader domain
    # package (whose initializer imports provisioning) and bot runtime out.
    for rel in sorted(FAMILY_RENDER):
        result["family/app/" + rel] = tree["src/" + rel]
    # The standalone Telegram process is not shipped with Family. Copy its shared catalog.
    result["family/app/vpn_bridge/connection_guide.json"] = tree[
        "src/shop_bot/apps/bot/connection_guide.json"
    ]
    # The protected Family entry point uses the very same ProjectVPN admin shell.
    for rel in ("index.html", "assets/app.js", "assets/family.js", "assets/styles.css"):
        result["family/app/admin/soter_ui/" + rel] = tree[
            "src/shop_bot/apps/api/static/admin/" + rel
        ]
    web = ROOT / "service_bot/web/dist"
    for file in web.rglob("*"):
        rel = file.relative_to(web).as_posix()
        if file.is_dir() and not file.is_symlink():
            continue
        if file.resolve() != file or not re.fullmatch(
            r"index\.html|assets/[a-zA-Z0-9_+-]+\.(?:css|js|woff2|svg)", rel
        ):
            raise ValueError(f"Unexpected web asset: {rel}")
        result[f"family/app/web/dist/{rel}"] = file.read_bytes()
    result["family/app/web/dist/assets/soter-icon.svg"] = tree[
        "src/shop_bot/apps/api/static/admin/assets/soter-icon.svg"
    ]
    index = result["family/app/web/dist/index.html"].decode()
    refs = re.findall(r'["\x27]/?(assets/[^"\x27]+)["\x27]', index)
    if not refs or any("family/app/web/dist/" + ref not in result for ref in refs):
        raise ValueError("Build the Family web panel before packaging")
    linux = checked_wheels(family_wheels, result["family/app/deploy/yandex/linux.lock.txt"])
    result.update({"family/wheels/" + f: data for f, data, _ in linux.values()})
    for name in FAMILY_OPS:
        if "family/reliability/" + name not in result:
            raise ValueError("Missing recovery tool " + name)
    return result


def pack(out, role, files, revision):
    files["RELEASE.json"] = (
        json.dumps(
            {
                "role": role,
                "revision": revision,
                "active": False,
                "messages": False,
                "payments": False,
            },
            sort_keys=True,
        )
        + "\n"
    ).encode()
    files["SHA256SUMS"] = "".join(f"{digest(files[k])}  {k}\n" for k in sorted(files)).encode()
    path = out / (role + ".zip")
    with zipfile.ZipFile(path, "x") as archive:
        for name, data in sorted(files.items()):
            if not name.endswith(".whl") and re.search(
                rb"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----|[0-9]{7,}:[A-Za-z0-9_-]{28,}", data
            ):
                raise ValueError(f"Unexpected sensitive data in {name}")
            info = zipfile.ZipInfo(name)
            info.create_system = 3
            info.external_attr = 0o100600 << 16
            info.compress_type = (
                zipfile.ZIP_STORED if name.endswith(".whl") else zipfile.ZIP_DEFLATED
            )
            archive.writestr(info, data)
    print(role, len(files), "files,", path.stat().st_size, "bytes")
    return f"{digest(path.read_bytes())}  {path.name}\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("wheels", "family-wheels", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    if git("status", "--porcelain", "--untracked-files=no").strip():
        raise SystemExit("Commit changes first")
    revision = git("rev-parse", "HEAD").decode().strip()
    tree = read_tree(revision)
    wheels = checked_wheels(args.wheels, tree["requirements/runtime.lock"])
    node = {k: tree[k] for k in (f"src/shop_bot/{m}.py" for m in NODE_MODULES)}
    add_runtime(node, node_closure(wheels), "netherlands")
    yc = family_files(tree, args.family_wheels)
    for name, data in tree.items():
        if name.startswith("ops/move/yandex/"):
            yc["templates/" + name.removeprefix("ops/move/yandex/")] = data
        elif (
            name == "alembic.ini"
            or name.startswith("alembic/")
            or name == "src/shop_bot/apps/api/static/admin/assets/soter-icon.svg"
            or (
                name.startswith("src/shop_bot/")
                and name != "src/shop_bot/__main__.py"
                and not name.startswith(("src/shop_bot/apps/bot/", "src/shop_bot/apps/node_agent/"))
            )
            and name.endswith((".py", ".html", ".js", ".css"))
        ):
            yc[name] = data
    add_runtime(yc, wheels, "yandex")
    args.out.mkdir(mode=0o700, parents=True, exist_ok=False)
    hashes = pack(args.out, "netherlands", node, revision) + pack(args.out, "yandex", yc, revision)
    (args.out / "SHA256SUMS").write_text(hashes)
    print("Source", revision)


if __name__ == "__main__":
    main()
