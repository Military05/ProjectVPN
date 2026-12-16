#!/usr/bin/env python3
"""Publish a verified PostgreSQL recovery point to a dedicated Borg 1.2 repository."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os
import re
import stat
import subprocess
import sys
import time
from bisect import bisect_right
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from vault import DAY, KEY, Pg, Unsafe, Vault, load, require, save, sha, summary


SAFE_PATH = re.compile(r"[A-Za-z0-9_+./-]+")
HASH = re.compile(r"[0-9a-f]{64}")
ENCRYPTED = {"repokey", "repokey-blake2", "keyfile", "keyfile-blake2"}


def trusted(root: Path, path: Path) -> int | None:
    rel = path.relative_to(root)
    require(SAFE_PATH.fullmatch(rel.as_posix()), "unexpected_archive_path")
    require(all(part not in {".", ".."} for part in rel.parts), "unexpected_archive_path")
    require(path.resolve() == path, "archive_symlink")
    info = path.lstat()
    require(info.st_uid == os.geteuid() and not info.st_mode & 0o022, "archive_permissions")
    if stat.S_ISDIR(info.st_mode):
        return None
    require(stat.S_ISREG(info.st_mode), "unexpected_archive_type")
    return info.st_size


def complete(vault: Vault, kind: str) -> list[dict]:
    records = []
    for folder in (vault.root / kind).iterdir():
        if KEY.fullmatch(folder.name):
            records.append(vault.record(kind, folder.name))
    require(all(row.get("verified") is True for row in records), "unverified_archive_record")
    return records


def plan(vault: Vault, name: str | None) -> tuple[dict, dict[str, int | None], str]:
    root = vault.root
    identity = vault.check_root(online=False)
    point = vault.record("points", name) if name else vault.latest("points")
    require(point.get("verified") is True, "unverified_point")
    base = vault.record("base", point["base"])
    vault.verify_journals(point)
    wal, _ = vault.chain(base, point, deep=True)
    bases = [base]
    bridge = point.get("bridge")
    if bridge is not None:
        require(isinstance(bridge, str) and HASH.fullmatch(bridge), "unverified_base_bridge")
        previous = [
            row for row in complete(vault, "points")
            if row["target"] < point["target"]
        ]
        require(previous, "previous_point_missing")
        previous_base = vault.record("base", max(previous, key=lambda row: row["target"])["base"])
        require(previous_base["id"] != base["id"], "wrong_bridge_base")
        bridge_wal, _ = vault.chain(previous_base, {**point, "chain_sha256": bridge}, deep=True)
        wal = sorted(set(wal) | set(bridge_wal))
        bases.append(previous_base)
    # Anchor the auxiliary dump to the point so retries use the same file set.
    dumps = [row for row in complete(vault, "dump") if row["finished"] <= point["finished"]]
    require(dumps, "no_verified_dump_before_point")
    dump = max(dumps, key=lambda row: (row["finished"], row["id"]))
    data = root / "dump" / dump["id"] / "database.dump"
    require(summary(data)["sha256"] == dump["sha256"], "dump_changed")

    files = {}

    def include(path: Path) -> None:
        files[path.relative_to(root).as_posix()] = trusted(root, path)

    def include_tree(path: Path) -> None:
        include(path)
        for item in sorted(path.iterdir()):
            if trusted(root, item) is None:
                include_tree(item)
            else:
                include(item)

    metadata = [root / "vault.json", data.with_name("record.json")]
    include(root / "dump")
    include(data.parent)
    include(data)
    for target in bases:
        require(target.get("verified") is True, "unverified_base")
        folder = root / "base" / target["id"]
        base_data = folder / "data"
        require(sha(base_data / "backup_manifest") == target["manifest"], "manifest_changed")
        require(summary(base_data)["sha256"] == target["sha256"], "base_changed")
        include(root / "base")
        include(folder)
        include_tree(base_data)
        metadata.append(folder / "record.json")
    folder = root / "points" / point["id"]
    include(root / "points")
    include(folder)
    metadata.append(folder / "record.json")
    for label in point["journals"]:
        # verify_journals validated the file name and its hash above.
        include(folder / (label + ".sqlite3"))
    for name in ("wal", "seals", "work", "events"):
        # Borg's path-list mode includes these directories themselves.
        include(root / name)
    suffix = ".gz" if identity.get("wal_compression") == "gzip" else ""
    for segment in wal:
        include(root / "wal" / (segment + suffix))
        metadata.append(root / "seals" / segment)
    for record in metadata:
        include(record)
    checksums = {path.relative_to(root).as_posix(): sha(path) for path in metadata}
    encoded = json.dumps({"checksums": checksums, "paths": files}, sort_keys=True).encode()
    digest = hashlib.sha256(encoded).hexdigest()
    return point, dict(sorted(files.items())), digest


class Borg:
    def __init__(self, executable: str):
        self.executable = executable
        url = urlsplit(os.environ.get("BORG_REPO", ""))
        require(
            url.scheme == "ssh" and url.hostname and url.path.startswith("/")
            and url.path != "/" and url.password is None and not url.query and not url.fragment,
            "dedicated_ssh_repository_required",
        )
        require(os.environ.get("BORG_PASSCOMMAND") and os.environ.get("BORG_RSH"), "borg_access_required")

    def call(self, operation: str, *args: str, cwd: Path, data: bytes = b"") -> str:
        result = subprocess.run(
            [self.executable, operation, "--lock-wait", "15", *args],
            input=data,
            capture_output=True,
            cwd=cwd,
            timeout=210,
            check=False,
        )
        require(result.returncode == 0, f"borg_{operation}_failed")
        return result.stdout.decode()

    def archives(self, root: Path, pattern: str) -> tuple[dict[str, str], str]:
        listing = json.loads(self.call("list", "--json", "--glob-archives", pattern, cwd=root))
        repo = listing["repository"]["id"]
        require(HASH.fullmatch(repo), "invalid_borg_repository")
        require(listing["encryption"]["mode"] in ENCRYPTED, "repository_encryption_required")
        archives = {}
        for row in listing["archives"]:
            name, aid = row["name"], row["id"]
            require(
                KEY.fullmatch(name) and HASH.fullmatch(aid) and name not in archives,
                "unexpected_borg_archive",
            )
            archives[name] = aid
        return archives, repo

    def find(self, root: Path, name: str) -> tuple[str | None, str]:
        archives, repo = self.archives(root, name)
        require(not archives or set(archives) == {name}, "unexpected_borg_archive_list")
        return archives.get(name), repo

    def verify(
        self, root: Path, name: str, files: dict[str, int | None], digest: str,
        repo: str, expected_id: str,
    ) -> str:
        details = json.loads(self.call("info", "--json", "::" + name, cwd=root))
        archives = details["archives"]
        require(details["repository"]["id"] == repo and len(archives) == 1, "borg_archive_unconfirmed")
        archive = archives[0]
        aid = archive["id"]
        require(
            archive["name"] == name and HASH.fullmatch(aid) and aid == expected_id
            and archive["comment"] == "projectvpn:" + digest,
            "different_offsite_archive",
        )
        # This also handles a completed remote create whose response was lost,
        # or a create that returned a warning after storing an incomplete archive.
        actual = {}
        lines = self.call(
            "list", "--json-lines", "--format", "{type}{path}{size}", "::" + name, cwd=root,
        ).splitlines()
        for line in lines:
            row = json.loads(line)
            path = row["path"]
            require(path not in actual and row["type"] in ("-", "d"), "unexpected_offsite_entry")
            actual[path] = row["size"] if row["type"] == "-" else None
        require(actual == files, "incomplete_offsite_archive")
        return aid


def publish(vault: Vault, borg: Borg, name: str | None) -> dict:
    root = vault.root
    vault.check_root(online=False)
    folder = root / "work" / "offsite"
    folder.mkdir(exist_ok=True, mode=0o700)
    require(trusted(root, folder) is None, "invalid_offsite_receipt_directory")
    with (folder / "publish.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        point, files, digest = plan(vault, name)
        name = point["id"]
        existing, repo = borg.find(root, name)
        if existing is None:
            created = json.loads(borg.call(
                "create", "--json", "--paths-from-stdin", "--compression", "lz4",
                "--comment", "projectvpn:" + digest, "::" + name,
                cwd=root, data="".join(path + "\n" for path in files).encode(),
            ))
            require(created["repository"]["id"] == repo, "borg_repository_changed")
            existing = created["archive"]["id"]
        aid = borg.verify(root, name, files, digest, repo, existing)
        receipt = {
            "verified": True, "point": name, "target": point["target"],
            "repository": repo, "archive": aid, "manifest": digest,
            "files": sum(size is not None for size in files.values()),
            "bytes": sum(size or 0 for size in files.values()),
            "verified_at": time.time(),
        }
        dest = folder / (name + ".json")
        if dest.exists():
            saved = load(dest)
            require(
                all(saved[key] == receipt[key] for key in ("repository", "archive", "manifest")),
                "offsite_receipt_changed",
            )
        save(dest, receipt)
        return receipt


def history(vault: Vault, borg: Borg, *, now: float | None = None) -> dict:
    """Audit the remote archive index against receipts already verified on publication."""
    root = vault.root
    vault.check_root(online=False)
    folder = root / "work" / "offsite"
    require(folder.is_dir() and trusted(root, folder) is None, "offsite_receipts_missing")
    receipts = {}
    for path in folder.glob("*.json"):
        point = path.stem
        require(KEY.fullmatch(point) and trusted(root, path) is not None, "invalid_offsite_receipt")
        row = load(path)
        target = row.get("target")
        require(
            row.get("verified") is True and row.get("point") == point
            and HASH.fullmatch(row["repository"]) and HASH.fullmatch(row["archive"])
            and HASH.fullmatch(row["manifest"])
            and type(target) in (float, int) and math.isfinite(target) and target > 0,
            "invalid_offsite_receipt",
        )
        receipts[point] = row
    require(receipts, "offsite_receipts_missing")
    # Read local receipts first. Each receipt can only be written after its
    # archive was confirmed, so a concurrent publication cannot look missing.
    archives, repo = borg.archives(root, "pv_*")
    for name, row in receipts.items():
        require(row["repository"] == repo, "offsite_repository_mismatch")
        require(name in archives, "offsite_archive_missing")
        require(archives[name] == row["archive"], "offsite_archive_id_mismatch")
    targets = sorted(row["target"] for row in receipts.values())
    require(len(targets) == len(set(targets)), "duplicate_offsite_target")
    current = time.time() if now is None else now
    age = current - targets[-1]
    require(age >= -60, "offsite_target_in_future")
    cutoff = current - 14 * DAY
    # Include the latest point at or before the cutoff so an outage crossing
    # the edge of the requested window still contributes to the longest gap.
    window = targets[max(0, bisect_right(targets, cutoff) - 1):]
    gap = max((after - before for before, after in zip(window, window[1:])), default=0)
    return {
        "verified": True,
        "scope": "offsite_receipts",
        "points_checked": len(targets),
        "window_points": len(window),
        "earliest_target_utc": datetime.fromtimestamp(targets[0], UTC).isoformat(),
        "latest_target_utc": datetime.fromtimestamp(targets[-1], UTC).isoformat(),
        "latest_age_seconds": age,
        "retained_days": (current - targets[0]) / DAY,
        "longest_gap_seconds": gap,
        "window_ok": window[0] <= cutoff and age <= 900 and gap <= 900,
    }


def main() -> int:
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("plan", "publish", "history"))
    parser.add_argument("--root", type=Path, default=os.getenv("VPN_VAULT"))
    parser.add_argument("--pg-bin", type=Path, default=os.getenv("VPN_PG_BIN"))
    parser.add_argument("--point", help="Select a specific completed point for plan or publish")
    parser.add_argument("--require-window", action="store_true", help="Require a complete 14-day offsite history")
    parser.add_argument("--borg", default="borg")
    args = parser.parse_args()
    if not args.root or not args.pg_bin:
        parser.error("Provide VPN_VAULT and VPN_PG_BIN")
    if args.require_window and args.action != "history":
        parser.error("--require-window applies only to history")
    if args.point is not None and args.action == "history":
        parser.error("--point applies only to plan or publish")
    try:
        vault = Vault(args.root, Pg(args.pg_bin))
        if args.action == "publish":
            report = publish(vault, Borg(args.borg), args.point)
        elif args.action == "history":
            report = history(vault, Borg(args.borg))
        else:
            point, files, digest = plan(vault, args.point)
            report = {
                "point": point["id"], "manifest": digest,
                "files": sum(size is not None for size in files.values()),
                "bytes": sum(size or 0 for size in files.values()),
            }
        print(json.dumps(report, sort_keys=True))
        if args.require_window and not report["window_ok"]:
            return 1
    except Exception as exc:
        reason = str(exc) if isinstance(exc, Unsafe) else type(exc).__name__
        print(json.dumps({"verified": False, "error": reason}, sort_keys=True), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
