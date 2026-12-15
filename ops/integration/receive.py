#!/usr/bin/python3 -I
"""Restricted login shell for the NL aggregate. No command execution or dynamic paths."""

import fcntl
import json
import os
import signal
import sys
import tempfile
import time
from pathlib import Path

FOLDER = Path("/var/lib/projectvpn-status")


def valid(report):
    if not isinstance(report, dict) or set(report) != {"v", "at", "online", "traffic"}:
        return False
    counters = report["traffic"]
    return (
        type(report["v"]) is int
        and report["v"] == 1
        and type(report["at"]) is int
        and -15 <= time.time() - report["at"] <= 120
        and type(report["online"]) is bool
        and isinstance(counters, list)
        and len(counters) == 2
        and all(
            isinstance(pair, list)
            and len(pair) == 2
            and all(type(n) is int and 0 <= n < 2**63 for n in pair)
            for pair in counters
        )
    )


def receive():
    signal.alarm(12)
    os.umask(0o027)
    if sys.argv[1:] != ["-c", "projectvpn-feed"] or os.environ.get("SSH_ORIGINAL_COMMAND", ""):
        return 2
    body = sys.stdin.buffer.read(513)
    if not body or len(body) > 512:
        return 2
    report = json.loads(body)
    if not valid(report):
        return 2
    final = FOLDER / "current.json"
    with (FOLDER / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if final.exists():
            previous = json.loads(final.read_bytes())
            if previous["at"] >= report["at"]:
                return 3
            if any(
                a < b
                for row, prev in zip(report["traffic"], previous["traffic"], strict=True)
                for a, b in zip(row, prev, strict=True)
            ):
                return 3
        with tempfile.NamedTemporaryFile(dir=FOLDER, delete=False) as out:
            os.fchmod(out.fileno(), 0o640)
            out.write(json.dumps(report, separators=(",", ":")).encode())
            out.flush()
            os.fsync(out.fileno())
        os.replace(out.name, final)
    print("ok")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(receive())
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        sys.exit(1)
