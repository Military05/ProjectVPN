"""Read the independent Family listener counters. Only two pseudonymous byte pairs leave NL."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import time
from pathlib import Path

ROOT = Path("/var/lib/projectvpn-agent")
STATE = ROOT / "traffic.json"
SERVICE = "projectvpn-family-xray.service"


def run(*cmd, data=None, timeout=6):
    return subprocess.run(
        cmd, input=data, capture_output=True, check=True, timeout=timeout
    ).stdout.strip()


def generation():
    # The unprivileged reporter has no access to the system manager bus.
    group = Path("/sys/fs/cgroup/system.slice") / SERVICE
    (pid,) = (group / "cgroup.procs").read_text().split()
    if not pid.isdecimal():
        raise ValueError("listener unavailable")
    ticks = (Path("/proc") / pid / "stat").read_text().rsplit(")", 1)[1].split()[19]
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    return hashlib.sha256(f"{boot}/{pid}/{ticks}".encode()).hexdigest()


def read_totals():
    ref = generation()
    raw = run("/opt/projectvpn/bin/xray", "api", "statsquery", "--server=127.0.0.1:46189")
    if len(raw) > 65536:
        raise ValueError("unexpected counter size")
    values = {}
    for field in json.loads(raw).get("stat", []):
        k = field["name"]
        if not re.fullmatch(r"user>>>family-[12]>>>traffic>>>(uplink|downlink)", k):
            continue
        if k in values or not 0 <= int(field.get("value", 0)) < 2**63:
            raise ValueError("counter")
        values[k] = int(field.get("value", 0))
    if generation() != ref:
        raise ValueError("listener restarted")
    return ref, [
        values.get(f"user>>>family-{slot}>>>traffic>>>{kind}", 0)
        for slot in (1, 2)
        for kind in ("uplink", "downlink")
    ]


def sample():
    previous = (
        json.loads(STATE.read_bytes())
        if STATE.exists()
        else {"id": "", "raw": [0] * 4, "total": [0] * 4}
    )
    totals = previous["total"]
    online = False
    try:
        ref, counters = read_totals()
        if ref == previous["id"] and any(
            n < old for n, old in zip(counters, previous["raw"], strict=True)
        ):
            raise ValueError("partial response")
        base = previous["raw"] if ref == previous["id"] else [0] * 4
        totals = [n - b + t for n, b, t in zip(counters, base, totals, strict=True)]
        draft = STATE.with_suffix(".tmp")
        with draft.open("w") as out:
            json.dump({"id": ref, "raw": counters, "total": totals}, out)
            out.flush()
            os.fsync(out.fileno())
        os.replace(draft, STATE)
        online = True
    except (subprocess.SubprocessError, ValueError, OSError, KeyError):
        totals = previous["total"]
    return {"v": 1, "at": int(time.time()), "online": online, "traffic": [totals[:2], totals[2:]]}


def send(report):
    creds = Path(os.environ["CREDENTIALS_DIRECTORY"])
    host = os.environ["PVN_FEED_HOST"]
    receipt = run(
        "/usr/bin/ssh",
        "-T",
        "-F",
        "/dev/null",
        "-a",
        "-x",
        "-i",
        creds / "identity",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=8",
        # Keep the existing restricted session across samples. The private state
        # directory belongs only to this sender and survives service restarts.
        "-o",
        "ControlMaster=auto",
        "-o",
        "ControlPath=" + str(ROOT / "feed.socket"),
        "-o",
        "ControlPersist=120",
        "-o",
        "ServerAliveInterval=10",
        "-o",
        "ServerAliveCountMax=2",
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "PasswordAuthentication=no",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "UserKnownHostsFile=" + str(creds / "known_hosts"),
        "-o",
        "GlobalKnownHostsFile=/dev/null",
        "-o",
        "UpdateHostKeys=no",
        "-o",
        "ClearAllForwardings=yes",
        "-o",
        "LogLevel=ERROR",
        "pvnfeed@" + host,
        data=json.dumps(report, separators=(",", ":")).encode(),
        timeout=18,
    )
    return receipt == b"ok"


def main():
    os.umask(0o077)
    previous = None
    while True:
        try:
            ok = send(sample())
        except (OSError, ValueError, subprocess.SubprocessError):
            ok = False
        if ok != previous:
            print("Aggregate acknowledged" if ok else "Waiting for acknowledgment", flush=True)
            previous = ok
        time.sleep(45 if ok else 15)


if __name__ == "__main__":
    main()
