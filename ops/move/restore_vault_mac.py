#!/usr/bin/env python3
"""Verify an offsite ProjectVPN Borg point on a disposable encrypted Mac volume."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import pwd
import re
import resource
import signal
import subprocess
import sys
import tarfile
import time


OPS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(OPS))
sys.path.insert(0, str(OPS / "move"))
from recovery import counts, prepare
from restore_mac import GIB, MAX_VOLUME_GIB, volume
from vault import KEY, Pg, Unsafe, Vault, atomic, lsn, require, sha


MIB = 1024**2
MAX_ENTRIES = 65536
CHUNK = 256 * 1024
VAULT_DIRS = {"base", "dump", "points", "wal", "seals", "work", "events"}
TOP_LEVEL = VAULT_DIRS | {"vault.json"}
SAFE_PATH = re.compile(r"[A-Za-z0-9._+/-]{1,512}")
HEX = re.compile("[0-9a-f]{64}")
REVISION = re.compile("[0-9a-f]{40}")
LSN = re.compile("[0-9A-F]+/[0-9A-F]+")
DB = "projectvpn"
ROLE = "pvnpg"


class BoundedTarInput:
    def __init__(self, source, max_bytes: int):
        self.source = source
        self.remaining = max_bytes

    def read(self, size):
        block = self.source.read(min(size, self.remaining + 1))
        require(len(block) <= self.remaining, "tar_size_limit")
        self.remaining -= len(block)
        return block


class BorgTarEntry(tarfile.TarInfo):
    @classmethod
    def frombuf(cls, *args, **kwargs):
        # Borg 1.2 exports GNU tar. Permit bounded GNU long names and reject
        # sparse and extended formats before tarfile interprets their headers.
        entry = super().frombuf(*args, **kwargs)
        if entry.type == tarfile.GNUTYPE_LONGNAME:
            require(0 < entry.size <= 1024, "tar_name_limit")
        else:
            require(
                entry.type in {tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE},
                "unexpected_tar_type",
            )
        return entry


def extract(stream, root: Path, max_bytes: int) -> dict[str, int | None]:
    root.mkdir(mode=0o700)
    entries = {}
    seen = set()
    written = 0
    with tarfile.open(
        fileobj=BoundedTarInput(stream, max_bytes), mode="r|", tarinfo=BorgTarEntry
    ) as archive:
        for entry in archive:
            name = entry.name
            rel = PurePosixPath(name)
            require(
                SAFE_PATH.fullmatch(name)
                and not rel.is_absolute()
                and rel.as_posix() == name
                and len(rel.parts) <= 16
                and all(part not in {".", ".."} for part in rel.parts)
                and rel.parts[0] in TOP_LEVEL
                and name.lower() not in seen,
                "unsafe_or_duplicate_tar_path",
            )
            require(len(entries) < MAX_ENTRIES, "tar_entry_limit")
            seen.add(name.lower())
            dest = root.joinpath(*rel.parts)
            if entry.isdir():
                require(
                    entry.size == 0 and rel.parts[0] != "vault.json", "unexpected_tar_directory"
                )
                dest.mkdir(mode=0o700, parents=True, exist_ok=True)
                entries[name] = None
                continue
            require(
                entry.isreg() and not entry.sparse and 0 <= entry.size <= max_bytes - written,
                "unexpected_tar_file",
            )
            require(len(rel.parts) > 1 or name == "vault.json", "unexpected_vault_file")
            dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            source = archive.extractfile(entry)
            require(source is not None, "missing_tar_member")
            with source, dest.open("xb") as target:
                left = entry.size
                while left:
                    block = source.read(min(left, CHUNK))
                    require(block, "truncated_tar_member")
                    target.write(block)
                    left -= len(block)
            entries[name] = entry.size
            written += entry.size
        while remainder := archive.fileobj.read(CHUNK):
            require(not remainder.strip(b"\0"), "trailing_tar_data")
    require("vault.json" in entries, "missing_vault_identity")
    return entries


def receipt_manifest(root: Path, entries: dict[str, int | None], point: str) -> str:
    metadata = {}
    for name, length in entries.items():
        parts = name.split("/")
        if (
            name == "vault.json"
            or parts[0] == "seals"
            and length is not None
            or (
                len(parts) == 3
                and parts[0] in {"base", "dump", "points"}
                and KEY.fullmatch(parts[1])
                and parts[2] == "record.json"
            )
        ):
            require(type(length) is int and 0 < length <= MIB, "invalid_archive_metadata")
            metadata[name] = sha(root / name)
        if parts[0] in {"work", "events"}:
            require(len(parts) == 1 and length is None, "unexpected_work_files")
    require(f"points/{point}/record.json" in metadata, "archive_point_missing")
    document = json.dumps({"checksums": metadata, "paths": entries}, sort_keys=True).encode()
    return hashlib.sha256(document).hexdigest()


def check_space(work: Path, identity: dict, point: dict, base: dict) -> None:
    size = identity.get("size")
    require(
        type(size) is int and MIB <= size <= 1024 * MIB and size & (size - 1) == 0,
        "invalid_wal_segment_size",
    )
    require(LSN.fullmatch(point["lsn"]) and LSN.fullmatch(base["end_lsn"]), "invalid_lsn")
    segments = (lsn(point["lsn"]) - 1) // size - (lsn(base["end_lsn"]) - 1) // size + 1
    require(
        0 < segments == point["segments"] and type(base["bytes"]) is int and base["bytes"] > 0,
        "invalid_point_size",
    )
    disk = os.statvfs(work)
    required = base["bytes"] + segments * size + 64 * MIB
    require(required <= disk.f_bavail * disk.f_frsize, "point_exceeds_encrypted_workspace")


@contextlib.contextmanager
def postgres(pg: Pg, work: Path, data: Path):
    with (work / "postgres.log").open("xb") as log:
        child = subprocess.Popen(
            [pg.tools / "postgres", "-D", data],
            env=pg.env,
            cwd=work,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            yield child
        finally:
            if child.poll() is None:
                try:
                    pg.call("pg_ctl", "-D", str(data), "stop", "-m", "fast", "-t", "15", timeout=20)
                    child.wait(timeout=3)
                except (Unsafe, subprocess.TimeoutExpired):
                    child.terminate()
                    try:
                        child.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait()
                    raise


def replay(args, work: Path, stream) -> dict:
    root = work / "vault"
    entries = extract(stream, root, args.volume_gib * GIB)
    require(
        receipt_manifest(root, entries, args.point) == args.manifest, "offsite_receipt_mismatch"
    )
    for name in VAULT_DIRS:
        (root / name).mkdir(mode=0o700, exist_ok=True)
    destination = work / "restore"
    socket = destination / "socket"
    pg = Pg(
        args.pg_bin,
        {
            "PATH": "/usr/bin:/bin",
            "LC_ALL": "C",
            "TMPDIR": str(work),
            "PGHOST": str(socket),
            "PGPORT": "5432",
            "PGUSER": ROLE,
            "PGDATABASE": DB,
        },
    )
    require(
        all(
            " 16." in pg.call(tool, "--version", timeout=5)
            for tool in ("postgres", "pg_controldata", "pg_verifybackup", "pg_ctl", "psql")
        ),
        "pg16_required",
    )
    vault = Vault(root, pg)
    identity = vault.check_root(online=False)
    require(
        identity["database"] == DB
        and identity["version"] == 16
        and identity["primary"]
        and not identity["external"],
        "unexpected_cluster_identity",
    )
    point = vault.record("points", args.point)
    require(point["verified"] is True and point["revision"] == args.revision, "unexpected_point")
    base = vault.record("base", point["base"])
    require(base["verified"] is True, "unverified_base")
    check_space(work, identity, point, base)
    proof = prepare(vault, args.point, destination, args.revision)
    data = destination / "data"
    login = pwd.getpwuid(os.getuid()).pw_name
    require(re.fullmatch(r"[a-zA-Z0-9._-]{1,64}", login), "unexpected_local_user")
    atomic(data / "pg_hba.conf", f"local {DB} {ROLE} peer map=projectvpn_verify\n")
    atomic(data / "pg_ident.conf", f"projectvpn_verify {login} {ROLE}\n")
    started = time.monotonic()
    with postgres(pg, work, data) as child:
        # Larger points can replay hundreds of completed WAL segments.
        timeout = 30 + 30 * args.volume_gib
        while child.poll() is None and time.monotonic() - started < timeout:
            try:
                if (
                    pg.sql(
                        "SELECT pg_is_in_recovery() AND pg_get_wal_replay_pause_state()='paused'"
                    )
                    == "t"
                ):
                    break
            except Unsafe:
                pass
            time.sleep(0.1)
        else:
            raise Unsafe("recovery_did_not_pause")
        replay_lsn = proof["lsn"]
        require(
            pg.sql(
                f"SELECT pg_last_wal_replay_lsn()='{replay_lsn}'::pg_lsn"
                " AND current_setting('transaction_read_only')='on'"
                " AND current_setting('listen_addresses')=''"
                f" AND current_database()='{DB}' AND current_user='{ROLE}'"
                " AND inet_server_addr() IS NULL"
            )
            == "t"
            and data.samefile(pg.sql("SHOW data_directory"))
            and pg.sql("SELECT system_identifier::text FROM pg_control_system()")
            == identity["system"],
            "unexpected_recovery_state",
        )
        stats = counts(pg)
        require(
            stats["schema"] == proof["schema"]
            and not stats["unvalidated_constraints"]
            and not stats["invalid_indexes"],
            "unexpected_schema_or_integrity",
        )
        for key in ("orders", "periods", "configurations"):
            expected = getattr(args, "expect_" + key)
            if expected is not None:
                require(stats[key] == expected, "restored_counts_mismatch")
    return {
        "verified": True,
        "point": args.point,
        "revision": args.revision,
        "read_only": True,
        "exact_lsn": True,
        "schema": stats["schema"],
        "orders": stats["orders"],
        "periods": stats["periods"],
        "configurations": stats["configurations"],
        "segments": proof["segments"],
        "seconds_to_verify": round(time.monotonic() - started, 2),
    }


def isolated(work: Path, args):
    policy = (
        "(version 1) (allow default) (deny network*) (deny file-write*) "
        f'(allow network-bind (local unix-socket (subpath "{work}"))) '
        f'(allow network-outbound (remote unix-socket (subpath "{work}"))) '
        f'(allow file-write* (subpath "{work}") (literal "/dev/null"))'
    )
    command = [
        "/usr/bin/sandbox-exec",
        "-p",
        policy,
        sys.executable,
        "-IB",
        Path(__file__).resolve(),
        "--isolated",
        "--pg-bin",
        args.pg_bin,
        "--point",
        args.point,
        "--revision",
        args.revision,
        "--manifest",
        args.manifest,
        "--volume-gib",
        str(args.volume_gib),
    ]
    for name in ("orders", "periods", "configurations"):
        expected = getattr(args, "expect_" + name)
        if expected is not None:
            command.extend(["--expect-" + name, str(expected)])
    with subprocess.Popen(
        command,
        cwd=work,
        env={"TMPDIR": str(work), "PATH": "/usr/bin:/bin", "LC_ALL": "C"},
        stdin=sys.stdin.buffer,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    ) as child:
        try:
            output, error = child.communicate(timeout=120 + 120 * args.volume_gib)
        except BaseException:
            os.killpg(child.pid, signal.SIGTERM)
            try:
                child.communicate(timeout=15)
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGKILL)
                child.communicate()
            raise
        if child.returncode:
            # Only propagate our own fixed error codes. PostgreSQL logs can
            # include data from WAL and stay on the encrypted volume.
            if re.fullmatch(rb"ProjectVPN vault check failed: [A-Za-z0-9_]+\n", error):
                raise Unsafe(error.decode().split(": ", 1)[1].strip())
            raise Unsafe("isolated_restore_failed")
    proof = json.loads(output)
    require(
        proof.get("verified") is True and proof.get("point") == args.point, "missing_restore_proof"
    )
    return proof


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pg-bin", required=True, type=Path)
    parser.add_argument("--point", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument(
        "--manifest", required=True, help="Manifest hash from the independent Borg receipt"
    )
    parser.add_argument(
        "--volume-gib",
        type=int,
        choices=range(1, MAX_VOLUME_GIB + 1),
        default=1,
        metavar=f"1..{MAX_VOLUME_GIB}",
        help="Encrypted restore workspace size in GiB (default: 1)",
    )
    for name in ("orders", "periods", "configurations"):
        parser.add_argument("--expect-" + name, type=int)
    parser.add_argument("--isolated", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    require(sys.platform == "darwin" and os.getuid() != 0, "mac_account_required")
    require(
        KEY.fullmatch(args.point)
        and REVISION.fullmatch(args.revision)
        and HEX.fullmatch(args.manifest),
        "invalid_point_revision_or_manifest",
    )
    require(
        all(
            value is None or value >= 0
            for value in (args.expect_orders, args.expect_periods, args.expect_configurations)
        ),
        "invalid_expected_count",
    )
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    args.pg_bin = args.pg_bin.resolve(strict=True)
    if args.isolated:
        work = Path.cwd().resolve()
        require(
            work.parent.is_mount()
            and work.stat().st_dev != Path("/").stat().st_dev
            and work.stat().st_uid == os.getuid()
            and work.stat().st_mode & 0o077 == 0
            and not any(work.iterdir())
            and re.fullmatch(r"/[A-Za-z0-9._/-]{1,78}", str(work)),
            "private_workspace_required",
        )
        proof = replay(args, work, sys.stdin.buffer)
    else:
        started = time.monotonic()
        with volume(size_gib=args.volume_gib) as work:
            proof = isolated(work, args)
        require(not work.exists(), "volume_cleanup_failed")
        proof.update(cleanup=True, total_seconds=round(time.monotonic() - started, 2))
    print(json.dumps(proof, sort_keys=True))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        label = str(exc) if isinstance(exc, Unsafe) else type(exc).__name__
        if not re.fullmatch(r"[A-Za-z0-9_]+", label):
            label = "invalid_restore"
        sys.exit("ProjectVPN vault check failed: " + label)
