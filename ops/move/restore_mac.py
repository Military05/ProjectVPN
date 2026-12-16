"""Rehearse a trusted, encrypted Family 028–030 copy in a disposable local Mac PG17.

The existing Family tools use Keychain. No server login or database URL is accepted.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import plistlib
import re
import runpy
import secrets
import stat
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

FAMILY = Path(__file__).resolve().parents[2] / "service_bot"
MAXIMUM = 128 * 1024**2
GIB = 1024**3
MAX_VOLUME_GIB = 12


def require(ok, label):
    if not ok:
        raise ValueError(label)


def image(*args, phrase=None):
    return subprocess.run(
        ["/usr/bin/hdiutil", *args], input=phrase, capture_output=True, check=True, timeout=60
    ).stdout


@contextmanager
def volume(*, size_gib: int | None = None):
    workspace = Path("/private/tmp")
    if size_gib is not None:
        require(type(size_gib) is int and 1 <= size_gib <= MAX_VOLUME_GIB, "invalid_volume_gib")
        # A sparse image grows as the restore writes to it. Check the backing
        # filesystem before accepting the selected restore size.
        storage = os.statvfs(workspace)
        require(storage.f_bavail * storage.f_frsize >= size_gib * GIB, "insufficient_volume_space")
    work = Path(tempfile.mkdtemp(prefix="familypg-", dir=workspace))
    disk = work / "temporary.sparseimage"
    mount = work / "vol"
    try:
        phrase = secrets.token_urlsafe(34).encode() + b"\0"
        image(
            "create",
            "-quiet",
            "-size",
            f"{size_gib or 1}g",
            "-type",
            "SPARSE",
            "-fs",
            "APFS",
            "-volname",
            "FamilyTest",
            "-encryption",
            "AES-256",
            "-stdinpass",
            disk,
            phrase=phrase,
        )
        require(disk.is_file() and not disk.is_symlink(), "private disk")
        status = plistlib.loads(image("isencrypted", "-plist", disk))
        require(status.get("encrypted") == 1, "encrypted volume required")
        image(
            "attach",
            "-nobrowse",
            "-noautoopen",
            "-owners",
            "on",
            "-mountpoint",
            mount,
            "-stdinpass",
            disk,
            phrase=phrase,
        )
        del phrase
        require(mount.is_mount() and mount.stat().st_dev != work.stat().st_dev, "volume mount")
        folder = mount / "private"
        folder.mkdir(mode=0o700)
        require(
            folder.stat().st_uid == os.getuid() and folder.stat().st_mode & 0o077 == 0,
            "private workspace",
        )
        yield folder
    finally:
        if mount.is_mount():
            image("detach", mount)
        require(not mount.is_mount(), "encrypted volume still attached")
        if disk.is_file() and not disk.is_symlink():
            disk.unlink()
        if mount.is_dir():
            mount.rmdir()
        work.rmdir()


def decrypt(file, tool, expected=None):
    with os.fdopen(os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        st = os.fstat(stream.fileno())
        require(
            stat.S_ISREG(st.st_mode)
            and st.st_uid == os.getuid()
            and not st.st_mode & 0o077
            and 0 < st.st_size <= MAXIMUM,
            "private backup required",
        )
        blob = stream.read(MAXIMUM + 1)
        require(len(blob) == st.st_size, "backup changed")
    if expected is not None:
        require(hashlib.sha256(blob).hexdigest() == expected, "backup checksum")
    return subprocess.run(
        [tool, "open"], input=blob, capture_output=True, timeout=120, check=True
    ).stdout


def load(args):
    source = args.backup
    if re.fullmatch(r"[0-9]{8}T[0-9]{6}Z\.dump\.gcm", source.name):
        vault = args.tools / "family-vault"
        check = source.with_name(source.name.replace(".dump.", ".audit."))
        metadata = json.loads(decrypt(check, vault))
        require({"tables", "extra", "sha256"} <= metadata.keys(), "snapshot audit")
        return metadata, decrypt(source, vault, args.sha256)
    require(
        re.fullmatch(r"[0-9]{8}T[0-9]{6}Z\.fam", source.name) and args.sha256,
        "offsite receipt required",
    )
    archive = decrypt(source, args.tools / "reliability/family-offsite", args.sha256)
    reader = runpy.run_path(str(FAMILY / "deploy/resilience/offsite/verify-family.py"))
    hashes, name, data = reader["verified_dump"](archive)
    require(name == f"var/backups/family/service-{source.stem}.dump", "offsite time")
    return {"sha256": hashes[name]}, data


def rehearse(args):
    metadata, data = load(args)
    require(hashlib.sha256(data).hexdigest() == metadata["sha256"], "dump checksum")
    with volume() as folder:
        policy = (
            "(version 1) (allow default) (deny network-outbound) "
            f'(allow network-outbound (remote unix-socket (subpath "{folder}")))'
        )
        env = {
            "PATH": "/usr/bin:/bin",
            "LC_ALL": "C",
            "HOME": str(folder),
            "TMPDIR": str(folder),
            "PYTHONPATH": str(FAMILY),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        cmd = [
            "/usr/bin/sandbox-exec",
            "-p",
            policy,
            FAMILY / ".venv/bin/python",
            "-B",
            "-P",
            "-m",
            "offline.rehearse",
            "--pg-bin",
            args.pg_bin.resolve(strict=True),
            "--pg-restore",
            args.pg_restore.resolve(strict=True),
            "--workspace",
            folder,
        ]
        body = json.dumps(metadata, separators=(",", ":")).encode() + b"\n" + data
        result = subprocess.run(
            cmd, input=body, env=env, cwd=folder, capture_output=True, timeout=300, check=True
        )
        proof = json.loads(result.stdout)
        require(
            proof["compared_to_live_snapshot"] == ("tables" in metadata)
            and proof["temporary_cluster_removed"],
            "incomplete rehearsal",
        )
    require(not folder.exists(), "volume cleanup")
    return proof


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backup", type=Path)
    parser.add_argument(
        "--tools", type=Path, required=True, help="Local trusted Family recovery tools"
    )
    parser.add_argument("--pg-bin", type=Path, required=True)
    parser.add_argument("--pg-restore", type=Path, required=True)
    parser.add_argument("--sha256", help="Trusted encrypted-file hash, mandatory for .fam")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        require(sys.platform == "darwin" and os.getuid() != 0, "regular Mac account required")
        print(json.dumps(rehearse(args), sort_keys=True))
    except Exception as exc:  # noqa: BLE001 - never echo file contents, DSNs or child output
        sys.exit("Local restore failed (" + type(exc).__name__ + ")")
