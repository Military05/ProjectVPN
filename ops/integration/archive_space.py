"""Stop the ProjectVPN WAL receiver before using the disk reserve."""

from __future__ import annotations

import argparse
import os
import signal
import stat
import subprocess
import sys
from pathlib import Path

ARCHIVE = Path("/var/lib/projectvpn-archive")
VAULT = ARCHIVE / "vault"
COMMAND = ("/usr/bin/python3", "-B", "/opt/projectvpn/archive-tools/vault.py", "receive")
GIB = 1024**3
MIN_FREE = 8 * GIB
MAX_VAULT = 8 * GIB
INTERVAL = 30


class SpaceError(RuntimeError):
    """Report a fixed reason without exposing host paths or settings."""


def missing_ok(error: OSError) -> None:
    if not isinstance(error, FileNotFoundError):
        raise error


def check() -> None:
    if os.getenv("VPN_VAULT") != str(VAULT) or VAULT.resolve() != VAULT or not VAULT.is_dir():
        raise SpaceError("unexpected archive directory")
    fs = os.statvfs(ARCHIVE)
    if fs.f_bavail * fs.f_frsize < MIN_FREE:
        raise SpaceError("less than 8 GiB free on the archive filesystem")

    used = 0
    linked = set()
    for _, _, files, directory in os.fwalk(VAULT, onerror=missing_ok, follow_symlinks=False):
        for name in files:
            try:
                info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                continue  # The archive may publish or remove a working file during this scan.
            if not stat.S_ISREG(info.st_mode):
                continue
            if info.st_nlink > 1:
                key = (info.st_dev, info.st_ino)
                if key in linked:
                    continue
                linked.add(key)
            used += info.st_blocks * 512
            if used > MAX_VAULT:
                raise SpaceError("the local vault exceeds 8 GiB")


def stop_child(child: subprocess.Popen) -> None:
    if child.poll() is not None:
        return
    child.terminate()
    try:
        child.wait(timeout=5)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()


def interrupted(signum, _frame) -> None:
    raise SystemExit(128 + signum)


def receive() -> int:
    check()
    signal.signal(signal.SIGTERM, interrupted)
    with subprocess.Popen(COMMAND, stdin=subprocess.DEVNULL) as child:
        try:
            while True:
                try:
                    return child.wait(timeout=INTERVAL)
                except subprocess.TimeoutExpired:
                    check()
        finally:
            # A second stop signal must not interrupt reaping the receiver.
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            stop_child(child)


def main() -> int:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("action", choices=("check", "receive"))
    args = cli.parse_args()
    try:
        if args.action == "check":
            check()
            return 0
        return receive()
    except SpaceError as error:
        print("ProjectVPN archive disk guard:", error, file=sys.stderr)
    except (OSError, RuntimeError):
        print("ProjectVPN archive disk guard: could not check archive or run receiver", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
