"""Reuse the existing pinned, Telegram-only SSH identity across AF_UNIX connections."""

import os
import re
import subprocess
from pathlib import Path

SYSTEM = Path("/etc/systemd/system")
NAME = "family-telegram-link.service"
MUX = "/run/family-telegram-link/control"


def need(ok):
    if not ok:
        raise RuntimeError("Unexpected existing transport")


def write(path, body):
    if path.exists():
        need(not path.is_symlink() and path.read_text() == body)
        return
    with path.open("x") as f:
        os.fchmod(f.fileno(), 0o644)
        f.write(body)


def install():
    need(os.getuid() == 0)
    old = (SYSTEM / "family-api@.service").read_text()
    (start,) = [s for s in old.splitlines() if s.startswith("ExecStart=")]
    need(
        start.startswith("ExecStart=/usr/bin/ssh -F /dev/null ")
        and re.search(r" family_tg@[0-9.]+ telegram-only$", start)
        and all(
            s in start
            for s in (
                "StrictHostKeyChecking=yes",
                "BatchMode=yes",
                "-i %d/key",
                "ClearAllForwardings=yes",
                "ForwardAgent=no",
                "UserKnownHostsFile=%d/hosts",
            )
        )
        and "User=family_api" in old
        and "Group=family_api" in old
    )
    creds = [s for s in old.splitlines() if s.startswith("LoadCredential=")]
    need(len(creds) == 2)
    master = start.removesuffix(" telegram-only").replace(
        "/usr/bin/ssh ", f"/usr/bin/ssh -M -N -S {MUX} "
    )
    client = start.replace("/usr/bin/ssh ", f"/usr/bin/ssh -S {MUX} -o ControlMaster=no ")
    unit = f"""[Unit]
Description=Warm restricted SSH transport for Family Telegram only
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=0
[Service]
Type=exec
User=family_api
Group=family_api
Slice=family.slice
{creds[0]}
{creds[1]}
RuntimeDirectory=family-telegram-link
RuntimeDirectoryMode=0700
{master}
Restart=always
RestartSec=6
RestartSteps=3
RestartMaxDelaySec=35
UMask=0077
LimitCORE=0
PrivateTmp=yes
PrivateDevices=yes
NoNewPrivileges=yes
ProtectHome=yes
ProtectSystem=strict
ProtectControlGroups=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
RestrictAddressFamilies=AF_INET AF_UNIX
RestrictSUIDSGID=yes
CapabilityBoundingSet=
TasksMax=8
MemoryMax=32M
[Install]
WantedBy=multi-user.target
"""
    write(SYSTEM / NAME, unit)
    write(
        SYSTEM / "family-api@.service.d/60-projectvpn.conf",
        "[Service]\nExecStart=\n" + client + "\n",
    )
    for args in (
        ["systemd-analyze", "--generators=no", "--man=no", "verify", str(SYSTEM / NAME)],
        ["systemctl", "daemon-reload"],
        ["systemctl", "start", NAME],
    ):
        subprocess.run(args, capture_output=True, timeout=22, check=True)
    print("prepared warm transport with the pre-existing restricted identity")


if __name__ == "__main__":
    install()
