"""Install the separate two-member Family listener. Never modify a source Xray instance."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import uuid
from pathlib import Path

ETC = Path("/etc/projectvpn")
BIN = Path("/opt/projectvpn/bin/xray")
UNIT = Path("/etc/systemd/system/projectvpn-family-xray.service")
PORT, STATS = 24444, 46189
SERVICE = """[Unit]
Description=Family private VPN profiles (independent listener)
After=network-online.target time-sync.target
Wants=network-online.target
StartLimitIntervalSec=120
StartLimitBurst=6

[Service]
Type=exec
DynamicUser=yes
User=pvnray
LoadCredential=xray.json:/etc/projectvpn/xray.json
Environment=XRAY_LOCATION_ASSET=/usr/local/share/xray
ExecStart=/opt/projectvpn/bin/xray run -config %d/xray.json
Restart=on-failure
RestartSec=8
TimeoutStopSec=15
LimitCORE=0
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectControlGroups=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
RestrictSUIDSGID=yes
LockPersonality=yes
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK
CapabilityBoundingSet=
UMask=0077
MemoryHigh=120M
MemoryMax=180M
TasksMax=80
CPUQuota=60%
Environment=GOMEMLIMIT=88MiB
Environment=GOMAXPROCS=1

[Install]
WantedBy=multi-user.target
"""


def require(ok, label):
    if not ok:
        print("stopped:", label, flush=True)
        raise RuntimeError(label)


def run(*argv, limit=20):
    r = subprocess.run(
        argv,
        capture_output=True,
        timeout=limit,
        check=False,
        text=True,
        env={
            "LANG": "C",
            "PATH": "/usr/local/bin:/usr/bin:/usr/sbin:/bin:/sbin",
            "XRAY_LOCATION_ASSET": "/usr/local/share/xray",
        },
    )
    if r.returncode:
        # Xray diagnostics can include credentials. Never forward a complete exception or command.
        print(
            "failure",
            Path(argv[0]).name,
            r.returncode,
            [
                label
                for label in (
                    "permission denied",
                    "failed to load",
                    "invalid",
                    "unknown",
                    "not found",
                    "is not allowed",
                    "already in use",
                    "failed to start",
                )
                if label in (r.stderr + r.stdout).lower()
            ],
            flush=True,
        )
        raise RuntimeError("command")
    return r.stdout.strip()


def directory(path, mode):
    path.mkdir(mode=mode, exist_ok=True)
    s = path.lstat()
    require(
        stat.S_ISDIR(s.st_mode)
        and path.resolve() == path
        and s.st_uid == 0
        and stat.S_IMODE(s.st_mode) == mode,
        "unsafe directory",
    )


def write(path, data, mode=0o600):
    if path.exists():
        require(
            path.is_file()
            and not path.is_symlink()
            and path.read_bytes() == data
            and path.stat().st_uid == 0
            and stat.S_IMODE(path.stat().st_mode) == mode,
            "existing file differs",
        )
        return
    with path.open("xb") as f:
        os.fchmod(f.fileno(), mode)
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


def generate(base):
    # Reuse the already validated transport destination only. No clients, keys or short IDs are copied.
    (template,) = [
        v for v in base["inbounds"] if v["protocol"] == "vless" and str(v["port"]) == "443"
    ]
    tls = template["streamSettings"]["realitySettings"]
    (sni,) = tls["serverNames"]
    require(
        re.fullmatch(r"[a-zA-Z0-9.-]{3,253}", sni) and tls["dest"].endswith(":443"), "transport"
    )
    result = dict(line.split(": ", 1) for line in run(BIN, "x25519").splitlines() if ": " in line)
    private, public = result["PrivateKey"], result["Password (PublicKey)"]
    require(
        all(re.fullmatch(r"[a-zA-Z0-9_-]{43}", k) for k in (private, public))
        and private != tls["privateKey"],
        "new keypair",
    )
    accounts = [
        {"id": str(uuid.uuid4()), "email": f"family-{n}", "level": 1, "flow": "xtls-rprx-vision"}
        for n in (1, 2)
    ]
    short = [secrets.token_hex(8) for _ in accounts]
    require(len({c["id"] for c in accounts}) == len(set(short)) == 2, "unique members")
    config = {
        "log": {"access": "none", "loglevel": "error"},
        "stats": {},
        "api": {
            "tag": "family-stats",
            "listen": f"127.0.0.1:{STATS}",
            "services": ["StatsService"],
        },
        "policy": {"levels": {"1": {"statsUserUplink": True, "statsUserDownlink": True}}},
        "inbounds": [
            {
                "tag": "family",
                "listen": "0.0.0.0",
                "port": PORT,
                "protocol": "vless",
                "settings": {"clients": accounts, "decryption": "none"},
                "streamSettings": {
                    "network": "raw",
                    "security": "reality",
                    "realitySettings": {
                        "dest": tls["dest"],
                        "serverNames": [sni],
                        "privateKey": private,
                        "shortIds": short,
                        "xver": 0,
                        "show": False,
                    },
                },
            }
        ],
        "outbounds": [
            {"protocol": "freedom", "tag": "internet", "settings": {"domainStrategy": "UseIP"}},
            {"protocol": "blackhole", "tag": "deny"},
        ],
        "routing": {
            "domainStrategy": "IPIfNonMatch",
            "rules": [
                {
                    "type": "field",
                    "inboundTag": ["family"],
                    "port": "25,465,587",
                    "outboundTag": "deny",
                },
                {
                    "type": "field",
                    "inboundTag": ["family"],
                    "ip": [
                        "geoip:private",
                        "169.254.0.0/16",
                        "100.64.0.0/10",
                        "::1/128",
                        "fc00::/7",
                        "fe80::/10",
                    ],
                    "outboundTag": "deny",
                },
            ],
        },
    }
    write(ETC / "xray.json", json.dumps(config, indent=2).encode())
    write(
        ETC / "public.json",
        json.dumps({"version": 1, "port": PORT, "public_key": public, "sni": sni}).encode(),
    )


def install():
    require(os.geteuid() == 0, "root required")
    os.umask(0o022)
    directory(BIN.parent.parent, 0o755)
    directory(BIN.parent, 0o755)
    directory(ETC, 0o700)
    pid = run("systemctl", "show", "xray.service", "-p", "MainPID", "--value")
    require(pid.isdigit() and int(pid) > 1, "original xray")
    proc = Path("/proc") / pid
    args = (proc / "cmdline").read_bytes().decode().strip("\0").split("\0")
    (src,) = [Path(p) for p in args if p.startswith("/") and p.endswith(".json")]
    binary = (proc / "exe").resolve()
    require(
        binary.is_file() and binary.stat().st_uid == 0 and not binary.stat().st_mode & 0o022,
        "binary permissions",
    )
    for p in (PORT, STATS):
        require(not run("ss", "-lntH", "sport = :" + str(p)), "port already in use")
    require(not UNIT.exists() or UNIT.read_text() == SERVICE, "unit name conflict")
    require(Path("/usr/local/share/xray/geoip.dat").is_file(), "asset")
    if not BIN.exists():
        with binary.open("rb") as source, BIN.open("xb") as dest:
            shutil.copyfileobj(source, dest)
        BIN.chmod(0o755)
    require(
        not BIN.is_symlink() and BIN.stat().st_uid == 0 and not BIN.stat().st_mode & 0o022,
        "installed binary",
    )
    with binary.open("rb") as source, BIN.open("rb") as dest:
        require(
            hashlib.file_digest(source, "sha256").digest()
            == hashlib.file_digest(dest, "sha256").digest(),
            "pinned binary",
        )
    if not (ETC / "xray.json").exists() and not (ETC / "public.json").exists():
        generate(json.loads(src.read_bytes()))
    cfg = json.loads((ETC / "xray.json").read_bytes())
    require(
        len(cfg["inbounds"]) == 1
        and cfg["inbounds"][0]["port"] == PORT
        and len(cfg["inbounds"][0]["settings"]["clients"]) == 2
        and (ETC / "public.json").is_file(),
        "configuration",
    )
    run(BIN, "run", "-test", "-config", ETC / "xray.json")
    write(UNIT, SERVICE.encode(), 0o644)
    run("systemd-analyze", "--generators=no", "--man=no", "verify", UNIT)
    run("systemctl", "daemon-reload")
    run("systemctl", "start", UNIT.name)
    print(
        "new listener",
        PORT,
        "clients",
        len(cfg["inbounds"][0]["settings"]["clients"]),
        "original unchanged",
        run("systemctl", "show", "xray.service", "-p", "MainPID", "--value") == pid,
    )


if __name__ == "__main__":
    install()
