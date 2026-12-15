"""Bind two reviewed Telegram identities to distinct credentials on the Yandex host."""

import ipaddress
import json
import os
import re
import secrets
import stat
import subprocess
import uuid
from pathlib import Path

CONF = Path("/etc/projectvpn")
ENTER = "/srv/family/stage/enter"


def require(ok, label):
    if not ok:
        print("stopped:", label, flush=True)
        raise ValueError(label)


def db_read(query):
    r = subprocess.run(
        [
            ENTER,
            "runuser",
            "-u",
            "svc_migrate",
            "--",
            "psql",
            "-XqAtw",
            "-v",
            "ON_ERROR_STOP=1",
            "-h",
            "/var/lib/family/socket",
            "-d",
            "service_bot",
        ],
        input="BEGIN READ ONLY; SET LOCAL statement_timeout='5s';" + query + ";ROLLBACK;",
        text=True,
        capture_output=True,
        check=True,
        timeout=12,
    )
    return r.stdout.strip()


def save(name, value):
    path = CONF / name
    if not path.exists():
        with path.open("x") as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(value + "\n")
            f.flush()
            os.fsync(f.fileno())
    st = path.lstat()
    require(
        stat.S_ISREG(st.st_mode)
        and st.st_uid == 0
        and stat.S_IMODE(st.st_mode) == 0o600
        and path.read_text() == value + "\n",
        "existing credential mismatch",
    )


def prepare(approved, node):
    require(
        os.getuid() == 0
        and CONF.resolve() == CONF
        and CONF.stat().st_uid == 0
        and not CONF.stat().st_mode & 0o077,
        "configuration",
    )
    os.umask(0o077)
    data = dict(
        l.split("=", 1) for l in Path("/etc/family/staff.env").read_text().splitlines() if "=" in l
    )
    ids = [int(k.strip()) for k in data["STAFF_IDS"].strip("'\"").split(",")]
    require(
        len(ids) == 2
        and len(set(ids)) == 2
        and set(ids) == set(approved)
        and all(type(i) is int and 0 < i < 2**52 for i in ids),
        "staff",
    )
    if (CONF / "vpn.members").exists():
        existing = json.loads((CONF / "vpn.members").read_bytes())
        require(set(existing) == set(ids) and len(existing) == 2, "membership changed")
        ids = existing
    require(
        db_read("SELECT count(*) FROM users WHERE id IN (" + ",".join(map(str, ids)) + ")") == "2",
        "Telegram identities",
    )
    username = db_read("SELECT username FROM admins WHERE enabled ORDER BY id")
    require(re.fullmatch(r"[a-z0-9._-]{3,48}", username), "panel identity requires review")
    require(
        set(node.keys()) == {"version", "host", "port", "sni", "public_key", "clients"}
        and node["version"] == 1
        and ipaddress.IPv4Address(node["host"]).is_global
        and node["port"] == 24444
        and re.fullmatch(r"[a-zA-Z0-9.-]{3,253}", node["sni"])
        and re.fullmatch(r"[A-Za-z0-9_-]{43}", node["public_key"]),
        "endpoint",
    )
    clients = node.pop("clients")
    require(
        len(clients) == 2
        and len({uuid.UUID(c["uuid"]) for c in clients}) == 2
        and all(
            c["slot"] == n
            and set(c.keys()) == {"uuid", "short_id", "slot"}
            and re.fullmatch("[a-f0-9]{16}", c["short_id"])
            for n, c in enumerate(clients, 1)
        ),
        "profiles",
    )
    node["grants"] = dict(zip(map(str, ids), clients, strict=True))
    save("family.profiles", json.dumps(node, sort_keys=True, separators=(",", ":")))
    save("vpn.members", json.dumps(ids, separators=(",", ":")))
    keys = {}
    for role in ("internal", "admin"):
        path = CONF / ("vpn." + role)
        key = path.read_text().strip() if path.exists() else secrets.token_hex(32)
        require(re.fullmatch("[a-f0-9]{64}", key), "credential")
        save(path.name, key)
        keys[role] = key
    require(keys["internal"] != keys["admin"], "role separation")
    (password,) = [
        l.split(" ", 1)[1]
        for l in (CONF / "redis.conf").read_text().splitlines()
        if l.startswith("requirepass ")
    ]
    require(re.fullmatch("[a-f0-9]{64}", password), "cache identity")
    shared = "\n".join(
        [
            "APP_ENV=family",
            "FAMILY_PRIVATE=true",
            "CLOSED_BETA_ENABLED=true",
            "BETA_TELEGRAM_IDS=" + json.dumps(ids, separators=(",", ":")),
            "HOST=127.0.0.1",
            "PORT=18080",
            "CAPACITY_NOTIFICATIONS_ENABLED=false",
            "CUSTOMER_MESSAGES_ENABLED=false",
            "NEW_SALES_PAUSED=true",
            "PAYMENT_DEFAULT_PROVIDER=dummy",
            "AUTO_SEED_DEMO_DATA=false",
            "DEMO_NODE_AUTO_REGISTER=false",
            "OPS_ENABLED=false",
            "DEBUG=false",
            "CAPACITY_RESERVATIONS_ENABLED=false",
            "DATABASE_URL=postgresql+asyncpg://pvnapi@/projectvpn?host=/run/projectvpn-db",
            f"REDIS_URL=redis://:{password}@127.0.0.1:16379/0",
            "WORKER_QUEUE_NAME=projectvpn",
        ]
    )
    for mode in ("api", "worker"):
        # The worker does not need the API credentials or the profiles.
        secret = keys if mode == "api" else {role: secrets.token_hex(32) for role in keys}
        path = CONF / (mode + ".env")
        if mode == "worker" and path.exists():
            old = dict(l.split("=", 1) for l in path.read_text().splitlines())
            secret = {"internal": old["INTERNAL_API_KEY"], "admin": old["ADMIN_API_TOKEN"]}
        save(
            path.name,
            shared
            + f"\nSERVICE_MODE={mode}\nINTERNAL_API_KEY={secret['internal']}\nADMIN_API_TOKEN={secret['admin']}",
        )
    active = "FAMILY_VPN_MODE=private\nFAMILY_VPN_BETA=true"
    save("family-bot.env", active)
    save("family-panel.env", active + "\nFAMILY_VPN_ADMINS=" + username)
    print(
        "two distinct member bindings, one authorized panel login, external sales and delivery disabled"
    )
