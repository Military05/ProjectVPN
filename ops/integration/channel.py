"""Create the single-purpose, one-way traffic feed. Both public keys are supplied by pinned sessions."""

import grp
import ipaddress
import os
import pwd
import re
import stat
import subprocess
from pathlib import Path

ETC = Path("/etc/projectvpn")
BIN = Path("/opt/projectvpn")
FEED_HOME = Path("/var/lib/projectvpn-feed")
GATE = BIN / "receive"
STATE = Path("/var/lib/projectvpn-status")
UNIT = Path("/etc/systemd/system/projectvpn-agent.service")


def require(ok, label):
    if not ok:
        print("stopped:", label, flush=True)
        raise ValueError(label)


def run(*cmd):
    result = subprocess.run(cmd, capture_output=True, check=True, timeout=35)
    return result.stdout.strip()


def file(path, data, mode):
    if not path.exists():
        with path.open("xb") as f:
            os.fchmod(f.fileno(), mode)
            f.write(data)
    st = path.lstat()
    require(
        stat.S_ISREG(st.st_mode)
        and st.st_uid == 0
        and stat.S_IMODE(st.st_mode) == mode
        and path.read_bytes() == data,
        "unexpected file: " + path.name,
    )


def checked_public(public):
    fields = public.strip().split()
    require(
        len(fields) >= 2
        and fields[0] == "ssh-ed25519"
        and re.fullmatch(r"[A-Za-z0-9+/]{68}", fields[1]),
        "public key",
    )
    return " ".join(fields[:2])


def make_key():
    require(
        os.getuid() == 0 and ETC.is_dir() and ETC.stat().st_mode & 0o077 == 0, "private storage"
    )
    key = ETC / "feed"
    if not key.exists():
        run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "projectvpn-status", "-f", key)
    require(
        not key.is_symlink() and key.stat().st_uid == 0 and not key.stat().st_mode & 0o077,
        "feed identity",
    )
    return checked_public(run("ssh-keygen", "-y", "-f", key).decode())


def receive(script, public, host):
    addr = ipaddress.IPv4Address(host)
    require(addr.is_global, "sender address")
    require(BIN.is_dir() and BIN.resolve() == BIN and BIN.stat().st_uid == 0, "prefix")
    file(GATE, script, 0o755)
    try:
        info = pwd.getpwnam("pvnfeed")
    except KeyError:
        run(
            "useradd",
            "--system",
            "--user-group",
            "--no-create-home",
            "--home-dir",
            FEED_HOME,
            "--shell",
            GATE,
            "--comment",
            "ProjectVPN intake",
            "pvnfeed",
        )
        info = pwd.getpwnam("pvnfeed")
    require(
        0 < info.pw_uid < 1000
        and info.pw_dir == str(FEED_HOME)
        and info.pw_shell == str(GATE)
        and info.pw_gecos == "ProjectVPN intake",
        "unexpected service identity",
    )
    os.umask(0o022)
    for d in (FEED_HOME, FEED_HOME / ".ssh"):
        d.mkdir(mode=0o755, exist_ok=True)
        require(
            d.resolve() == d and d.stat().st_uid == 0 and not d.stat().st_mode & 0o022,
            "key directory",
        )
    line = f'from="{addr}",restrict,command="projectvpn-feed" {checked_public(public)}\n'
    file(FEED_HOME / ".ssh/authorized_keys", line.encode(), 0o644)
    if not STATE.exists():
        STATE.mkdir(mode=0o750)
        os.chown(STATE, info.pw_uid, grp.getgrnam("pvnapi").gr_gid)
        STATE.chmod(0o2750)
    require(
        STATE.resolve() == STATE
        and STATE.stat().st_uid == info.pw_uid
        and STATE.stat().st_gid == grp.getgrnam("pvnapi").gr_gid
        and stat.S_IMODE(STATE.stat().st_mode) == 0o2750,
        "status directory",
    )
    return checked_public(Path("/etc/ssh/ssh_host_ed25519_key.pub").read_text())


def send(script, hostkey, host):
    addr = ipaddress.IPv4Address(host)
    require(addr.is_global, "receiver address")
    file(BIN / "agent.py", script, 0o644)
    file(ETC / "feed_hosts", f"{addr} {checked_public(hostkey)}\n".encode(), 0o600)
    unit = f"""[Unit]
Description=ProjectVPN private aggregate sender
After=network-online.target projectvpn-family-xray.service
Wants=network-online.target
[Service]
Type=exec
DynamicUser=yes
User=pvnagent
StateDirectory=projectvpn-agent
StateDirectoryMode=0700
LoadCredential=identity:{ETC}/feed
LoadCredential=known_hosts:{ETC}/feed_hosts
Environment=PVN_FEED_HOST={addr}
Environment=PATH=/usr/bin:/bin
ExecStart=/usr/bin/python3 -IB {BIN}/agent.py
Restart=on-failure
RestartSec=12
UMask=0077
LimitCORE=0
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectControlGroups=yes
ProtectKernelModules=yes
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK
IPAddressDeny=any
IPAddressAllow=localhost {addr}/32
CapabilityBoundingSet=
MemoryMax=96M
TasksMax=36
CPUQuota=18%
[Install]
WantedBy=multi-user.target
"""
    # Contains just the peer address. Keep the sender SSH credential separate.
    file(UNIT, unit.encode(), 0o644)
    run("systemd-analyze", "--generators=no", "--man=no", "verify", UNIT)
    run("systemctl", "daemon-reload")
    run("systemctl", "start", UNIT.name)
    print("sender", run("systemctl", "is-active", UNIT.name).decode())
