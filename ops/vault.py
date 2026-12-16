#!/usr/bin/env python3
"""ProjectVPN backup host. PostgreSQL 16 CLI tools and the Python standard library."""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import gzip
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import zlib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO
from uuid import uuid4

DAY = 86400
SLOT = "projectvpn_archive"
WAL = re.compile(r"[0-9A-F]{24}")
WAL_COMPRESSIONS = ("none", "gzip")
WAL_READ_CHUNK = 1024 * 1024
KEY = re.compile(r"pv_[0-9]{8}T[0-9]{6}_[a-f0-9]{12}")


class Unsafe(RuntimeError):
    """Only non-sensitive error codes should reach operator logs."""


def require(condition: object, code: str) -> None:
    if not condition:
        raise Unsafe(code)


def stamp() -> str:
    return datetime.now(UTC).strftime("pv_%Y%m%dT%H%M%S_") + uuid4().hex[:12]


def sync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic(path: Path, payload: str) -> None:
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as out:
        out.write(payload)
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name, path)
    sync_dir(path.parent)


def save(path: Path, obj: Any) -> None:
    atomic(path, json.dumps(obj, sort_keys=True, indent=2) + "\n")


def load(path: Path) -> dict[str, Any]:
    require(path.is_file() and not path.is_symlink(), "record_missing")
    return json.loads(path.read_text())


def sha(path: Path) -> str:
    require(path.is_file() and not path.is_symlink(), "invalid_file")
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def summary(path: Path) -> dict[str, Any]:
    files = sorted(path.rglob("*")) if path.is_dir() else [path]
    digest, size = hashlib.sha256(), 0
    for item in files:
        require(not item.is_symlink(), "unsupported_symlink")
        if item.is_file():
            digest.update(f"{item.relative_to(path.parent)}\0{sha(item)}\n".encode())
            size += item.stat().st_size
    return {"bytes": size, "sha256": digest.hexdigest()}


def lsn(value: str) -> int:
    high, low = value.split("/")
    return (int(high, 16) << 32) + int(low, 16)


def segment(timeline: int, index: int, size: int) -> str:
    log, part = divmod(index, (1 << 32) // size)
    return f"{timeline:08X}{log:08X}{part:08X}"


def open_wal(path: Path) -> BinaryIO:
    # Completed files are renamed into place by pg_receivewal. Never follow a
    # replacement symlink or block opening a pipe in a damaged archive.
    return os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb")


def require_wal_file(info: os.stat_result, size: int, compression: str) -> None:
    require(stat.S_ISREG(info.st_mode), "wal_gap")
    require(info.st_size == size if compression == "none" else info.st_size > 0, "wal_gap")


def decode_wal(source: BinaryIO, size: int, output: BinaryIO | None = None) -> None:
    # Reading through EOF verifies the gzip trailer, including CRC and length.
    # Limit decompression to one byte more than the expected PG segment size.
    remaining = size
    with gzip.GzipFile(fileobj=source, mode="rb") as decoded:
        while True:
            try:
                block = decoded.read(min(WAL_READ_CHUNK, remaining + 1))
            except (OSError, EOFError, zlib.error):
                raise Unsafe("wal_corrupt") from None
            if not block:
                break
            remaining -= len(block)
            require(remaining >= 0, "wal_segment_size")
            if output is not None:
                output.write(block)
    require(remaining == 0, "wal_segment_size")


def copy_journal(source: Path, dest: Path) -> int:
    require(source.is_file() and not source.is_symlink() and not dest.exists(), "journal_missing")
    with contextlib.closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as inp:
        with contextlib.closing(sqlite3.connect(dest)) as out:
            inp.backup(out, pages=512)
            out.execute("PRAGMA journal_mode=DELETE")
            require(out.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "journal_corrupt")
            return int(out.execute("SELECT COUNT(*) FROM node_operation_journal").fetchone()[0])


class Pg:
    def __init__(self, tools: Path, env: dict[str, str] | None = None):
        self.tools = tools.resolve(strict=True)
        self.env = dict(os.environ if env is None else env)
        self.env.update(PGCONNECT_TIMEOUT="10", PGAPPNAME="projectvpn_archive", LC_ALL="C")
        self.env["PATH"] = str(self.tools) + os.pathsep + self.env.get("PATH", "")

    def call(self, cmd: str, *args: str, timeout: int = 7200) -> str:
        # Never pass connection strings on the command line or expose a DB error in an alert.
        result = subprocess.run(
            [self.tools / cmd, *args], env=self.env, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, timeout=timeout, text=True,
        )
        require(result.returncode == 0, f"{cmd}_failed")
        return result.stdout.strip()

    def sql(self, query: str) -> str:
        return self.call("psql", "-X", "-w", "-Aqt", "-v", "ON_ERROR_STOP=1", "-c", query, timeout=60)

    def identity(self) -> dict[str, Any]:
        row = json.loads(self.sql("""
            SELECT json_build_object('system', system_identifier::text, 'database', current_database(),
                'version', current_setting('server_version_num')::int / 10000,
                'size', pg_size_bytes(current_setting('wal_segment_size')), 'primary', NOT pg_is_in_recovery(),
                'external', EXISTS (SELECT FROM pg_tablespace WHERE spcname NOT IN ('pg_default','pg_global')))
            FROM pg_control_system()
        """))
        require(row["version"] == 16 and row["primary"] and not row["external"], "unsupported_cluster")
        require(" 16." in self.call("pg_basebackup", "--version"), "unsupported_tools")
        return row


class Vault:
    def __init__(self, root: Path, pg: Pg):
        require(root.is_absolute() and not root.is_symlink(), "bad_vault_path")
        self.root, self.pg = root, pg

    def init(self, wal_compression: str = "none") -> None:
        require(wal_compression in WAL_COMPRESSIONS, "unsupported_wal_compression")
        identity = self.pg.identity()
        if wal_compression != "none":
            identity["wal_compression"] = wal_compression
        self.root.mkdir(mode=0o700, exist_ok=False)
        for folder in ("wal", "seals", "base", "dump", "points", "events", "work"):
            (self.root / folder).mkdir(mode=0o700)
        save(self.root / "vault.json", identity)

    def check_root(self, *, online: bool = True) -> dict[str, Any]:
        require(self.root.is_dir() and self.root.stat().st_mode & 0o077 == 0
                and self.root.stat().st_uid == os.geteuid(), "archive_unavailable")
        identity = load(self.root / "vault.json")
        require(identity.get("wal_compression", "none") in WAL_COMPRESSIONS, "unsupported_wal_compression")
        for folder in ("wal", "seals", "base", "dump", "points", "events", "work"):
            path = self.root / folder
            require(path.is_dir() and not path.is_symlink(), "archive_unavailable")
        if online:
            pg_identity = {key: value for key, value in identity.items() if key != "wal_compression"}
            require(self.pg.identity() == pg_identity, "wrong_database_or_cluster")
        return identity

    def _wal_path(self, name: str, compression: str) -> Path:
        require(WAL.fullmatch(name), "bad_wal_name")
        return self.root / "wal" / (name + ".gz" if compression == "gzip" else name)

    def receive(self) -> None:
        identity = self.check_root()
        binary = str(self.pg.tools / "pg_receivewal")
        options = [binary, "-w", "--synchronous", "--no-loop", "--status-interval=1", f"--slot={SLOT}",
                   "--directory", str(self.root / "wal")]
        if identity.get("wal_compression") == "gzip":
            options.append("--compress=gzip:1")
        os.execve(binary, options, self.pg.env)

    def copy_wal(self, name: str, dest: Path) -> None:
        """Verify the sealed archive bytes and publish an ordinary PG WAL file."""
        identity = self.check_root(online=False)
        compression = identity.get("wal_compression", "none")
        source_path = self._wal_path(name, compression)
        expected = load(self.root / "seals" / name)["sha256"]
        with open_wal(source_path) as source:
            info = os.fstat(source.fileno())
            require_wal_file(info, identity["size"], compression)
            require(hashlib.file_digest(source, "sha256").hexdigest() == expected, "wal_corrupt")
            source.seek(0)
            with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as output:
                temporary = Path(output.name)
                try:
                    if compression == "gzip":
                        decode_wal(source, identity["size"], output)
                    else:
                        shutil.copyfileobj(source, output, length=WAL_READ_CHUNK)
                    require(output.tell() == identity["size"], "wal_segment_size")
                    after = os.fstat(source.fileno())
                    require((after.st_mtime_ns, after.st_size) == (info.st_mtime_ns, info.st_size), "wal_changed")
                    output.flush()
                    os.fsync(output.fileno())
                    os.link(temporary, dest, follow_symlinks=False)
                    sync_dir(dest.parent)
                finally:
                    temporary.unlink(missing_ok=True)

    def latest(self, group: str) -> dict[str, Any]:
        records = [p for p in (self.root / group).iterdir() if KEY.fullmatch(p.name) and not p.is_symlink()]
        require(records, f"{group}_missing")
        # A run is published by a single directory rename after verification.
        name = max(records, key=lambda p: (p.name[:18], p.stat().st_mtime_ns)).name
        return self.record(group, name)

    def record(self, group: str, name: str) -> dict[str, Any]:
        require(KEY.fullmatch(name), "bad_identifier")
        folder = self.root / group / name
        require(not folder.is_symlink(), "invalid_record")
        row = load(folder / "record.json")
        require(row["id"] == name and row["kind"] == group, "different_record")
        return row

    def _publish(self, folder: Path, group: str, name: str, **fields: Any) -> dict[str, Any]:
        record = {"kind": group, "id": name, "finished": time.time(), "verified": True, **fields}
        save(folder / "record.json", record)
        dest = self.root / group / name
        require(not dest.exists(), "record_conflict")
        folder.rename(dest)
        sync_dir(dest.parent)
        return record

    def base(self) -> dict[str, Any]:
        started = time.time()
        self.check_root()
        name = stamp()
        path = self.root / "work" / name
        path.mkdir()
        data = path / "data"
        self.pg.call("pg_basebackup", "-w", "-Fp", "-X", "stream", "--manifest-checksums=SHA256",
                     "--checkpoint=fast", "-D", str(data))
        self.pg.call("pg_verifybackup", str(data))
        ranges = load(data / "backup_manifest")["WAL-Ranges"]
        require(len(ranges) == 1, "new_timeline_requires_base")
        return self._publish(
            path, "base", name, started=started, timeline=ranges[0]["Timeline"], end_lsn=ranges[0]["End-LSN"],
            manifest=sha(data / "backup_manifest"), **summary(data),
        )

    def dump(self) -> dict[str, Any]:
        started = time.time()
        self.check_root()
        name = stamp()
        path = self.root / "work" / name
        path.mkdir()
        data = path / "database.dump"
        self.pg.call("pg_dump", "-w", "--format=custom", "--file", str(data))
        self.pg.call("pg_restore", "--list", str(data))
        self.pg.call("pg_restore", "--file", os.devnull, str(data))
        with data.open("rb") as stream:
            os.fsync(stream.fileno())
        return self._publish(path, "dump", name, started=started, **summary(data))

    def chain(
        self, base: dict[str, Any], point: dict[str, Any], *, seal: bool = False, deep: bool = False,
    ) -> tuple[list[str], str]:
        identity = self.check_root(online=False)
        size, timeline = identity["size"], base["timeline"]
        compression = identity.get("wal_compression", "none")
        first = (lsn(base["end_lsn"]) - 1) // size
        last = (lsn(point["lsn"]) - 1) // size
        require(first <= last and point["wal"] == segment(timeline, last, size), "timeline_or_lsn_mismatch")
        digest, files = hashlib.sha256(), []
        for n in range(first, last + 1):
            name = segment(timeline, n, size)
            file = self._wal_path(name, compression)
            try:
                info = file.lstat()
            except FileNotFoundError:
                raise Unsafe("wal_gap") from None
            require_wal_file(info, size, compression)
            index = self.root / "seals" / name
            if seal and not index.exists():
                with open_wal(file) as data:
                    require_wal_file(os.fstat(data.fileno()), size, compression)
                    if compression == "gzip":
                        decode_wal(data, size)
                        data.seek(0)
                    sha256 = hashlib.file_digest(data, "sha256").hexdigest()
                save(index, {"sha256": sha256, "mtime_ns": info.st_mtime_ns})
            meta = load(index)
            if deep or info.st_mtime_ns != meta["mtime_ns"]:
                with open_wal(file) as data:
                    require_wal_file(os.fstat(data.fileno()), size, compression)
                    require(hashlib.file_digest(data, "sha256").hexdigest() == meta["sha256"], "wal_corrupt")
            digest.update(f"{name} {meta['sha256']}\n".encode())
            files.append(name)
        value = digest.hexdigest()
        if not seal:
            require(value == point["chain_sha256"], "wal_index_changed")
        return files, value

    def point(self, revision: str, journals: dict[str, Path]) -> dict[str, Any]:
        started = time.time()
        identity = self.check_root()
        require(re.fullmatch(r"[a-f0-9]{40}", revision), "missing_release")
        require(self.pg.sql(f"SELECT active FROM pg_replication_slots WHERE slot_name='{SLOT}'") == "t",
                "receiver_offline")
        base = self.latest("base")
        name = stamp()
        path = self.root / "work" / name
        path.mkdir()
        journal_stats = {}
        previous = None
        if any(KEY.fullmatch(p.name) for p in (self.root / "points").iterdir()):
            previous = self.latest("points")
            require(set(previous["journals"]).issubset(journals), "missing_agent_export")
        for label, src in journals.items():
            require(re.fullmatch(r"[a-zA-Z0-9_-]{1,60}", label), "invalid_node_label")
            dest = path / (label + ".sqlite3")
            count = copy_journal(src, dest)
            with dest.open("rb") as stream:
                os.fsync(stream.fileno())
            journal_stats[label] = {"rows": count, "sha256": sha(dest), "bytes": dest.stat().st_size}
        schema = self.pg.sql("SELECT version_num FROM alembic_version")
        require(re.fullmatch(r"[a-zA-Z0-9_]{1,60}", schema), "ambiguous_schema")
        # Take the clock sample before writing the marker, for a conservative age estimate.
        target = float(self.pg.sql("SELECT extract(epoch FROM clock_timestamp())"))
        location = self.pg.sql(f"SELECT pg_create_restore_point('{name}')")
        require(re.fullmatch(r"[0-9A-F]+/[0-9A-F]+", location), "bad_restore_lsn")
        wal = self.pg.sql(f"SELECT pg_walfile_name('{location}'::pg_lsn)")
        require(WAL.fullmatch(wal), "bad_wal_name")
        self.pg.sql("SELECT pg_switch_wal()")
        self.pg.sql(f"SELECT pg_create_restore_point('flush_{name}')")
        deadline = time.monotonic() + 60
        wal_file = self._wal_path(wal, identity.get("wal_compression", "none"))
        while not wal_file.is_file():
            require(time.monotonic() < deadline, "wal_timeout")
            time.sleep(.2)
        point = {"target": target, "lsn": location, "wal": wal}
        files, chain = self.chain(base, point, seal=True)
        bridge = None
        if previous and previous["base"] != base["id"]:
            # Seal the gap between the last marker on last week's base and this week's first.
            try:
                old_base = self.record("base", previous["base"])
                _, bridge = self.chain(old_base, point, seal=True)
            except Unsafe:
                bridge = "gap"
        return self._publish(
            path, "points", name, started=started, base=base["id"], schema=schema, revision=revision,
            journals=journal_stats, chain_sha256=chain, bridge=bridge, segments=len(files),
            bytes=len(files) * identity["size"] + sum(item["bytes"] for item in journal_stats.values()), **point,
        )

    def verify_journals(self, point: dict[str, Any]) -> None:
        for label, item in point["journals"].items():
            require(re.fullmatch(r"[a-zA-Z0-9_-]{1,60}", label), "invalid_node_label")
            file = self.root / "points" / point["id"] / (label + ".sqlite3")
            require(sha(file) == item["sha256"], "journal_corrupt")

    def history(self, until: float) -> dict[str, Any]:
        cutoff = until - 14 * DAY
        records = sorted((p.name for p in (self.root / "points").iterdir() if KEY.fullmatch(p.name)), reverse=True)
        window = []
        for name in records:
            row = self.record("points", name)
            window.append(row)
            if row["target"] <= cutoff:
                break
        require(window, "points_missing")
        window.sort(key=lambda r: r["target"])
        bases: dict[str, dict[str, Any]] = {}
        last: dict[str, Any] | None = None
        maximum = 0.0
        for row in window:
            self.verify_journals(row)
            if row["base"] not in bases:
                bases[row["base"]] = self.record("base", row["base"])
                data = self.root / "base" / row["base"] / "data"
                require(sha(data / "backup_manifest") == bases[row["base"]]["manifest"], "manifest_changed")
                self.pg.call("pg_verifybackup", str(data))
            if last:
                require(set(last["journals"]).issubset(row["journals"]), "missing_agent_export")
                maximum = max(maximum, row["target"] - last["target"])
                if row["base"] != last["base"]:
                    require(row.get("bridge") not in (None, "gap"), "wal_history_gap")
                    self.chain(bases[last["base"]], {**row, "chain_sha256": row["bridge"]}, deep=True)
            last = row
        assert last is not None
        self.chain(bases[last["base"]], last, deep=True)
        return {"oldest_point": window[0]["target"], "retained_days": (until - window[0]["target"]) / DAY,
                "bases_checked": len(bases), "longest_gap_seconds": maximum, "points_checked": len(window),
                "window_ok": window[0]["target"] <= cutoff and maximum <= 900}

    def inspect(self, *, deep: bool = False, now: float | None = None) -> dict[str, Any]:
        self.check_root(online=False)
        latest, base, dump = self.latest("points"), self.latest("base"), self.latest("dump")
        now = time.time() if now is None else now
        ages = {"point": now - latest["target"], "base": now - base["finished"], "dump": now - dump["finished"]}
        require(min(ages.values()) >= -60, "clock_skew")
        require(ages["point"] <= 900, "restore_point_overdue")
        require(ages["base"] <= 7 * DAY + 7200, "base_overdue")
        require(ages["dump"] <= DAY + 7200, "dump_overdue")
        anchor = self.record("base", latest["base"])
        files, digest = self.chain(anchor, latest)
        self.verify_journals(latest)
        data = self.root / "base" / anchor["id"] / "data"
        require(sha(data / "backup_manifest") == anchor["manifest"], "manifest_changed")
        period = {}
        if deep:
            period = self.history(now)
            require(summary(self.root / "dump" / dump["id"] / "database.dump")["sha256"] == dump["sha256"],
                    "logical_dump_corrupt")
        return {"target": latest["target"], "segments": len(files), "sha256": digest, "age_seconds": ages,
                "bytes": latest["bytes"], "verified": True, "deep": deep, **period}


def cli() -> int:
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("init", "receive", "base", "dump", "point", "check", "scrub"))
    parser.add_argument("--root", type=Path, default=os.getenv("VPN_VAULT"))
    parser.add_argument("--pg-bin", type=Path, default=os.getenv("VPN_PG_BIN"))
    parser.add_argument("--wal-compression", choices=WAL_COMPRESSIONS,
                        help="Set the WAL file format when initializing a new archive")
    parser.add_argument("--revision", default=os.getenv("VPN_RELEASE"))
    parser.add_argument("--journals", type=Path, default=os.getenv("VPN_JOURNALS"))
    parser.add_argument("--metrics", type=Path, default=os.getenv("VPN_BACKUP_METRICS"))
    parser.add_argument("--require-window", action="store_true",
                        help="For a release scrub, also require 14 days of history with gaps at most 15 minutes")
    args = parser.parse_args()
    if args.require_window and args.action != "scrub":
        parser.error("--require-window applies only to scrub")
    if args.wal_compression is not None and args.action != "init":
        parser.error("--wal-compression applies only to init")
    if not args.root or not args.pg_bin:
        parser.error("Provide VPN_VAULT and VPN_PG_BIN")
    event = {"action": args.action, "started": time.time()}
    try:
        vault = Vault(args.root, Pg(args.pg_bin))
        if args.action == "init":
            vault.init(args.wal_compression or "none")
        elif args.action == "receive":
            vault.receive()
        else:
            vault.check_root(online=False)
            with (vault.root / "work" / (args.action + ".lock")).open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if args.action == "point":
                    require(args.revision, "missing_release")
                    journals = {}
                    if args.journals:
                        require(args.journals.is_dir(), "journal_inbox_missing")
                        journals = {p.stem: p for p in args.journals.glob("*.sqlite3")}
                        require(journals, "journal_inbox_empty")
                        for path in journals.values():
                            require(-60 <= time.time() - path.stat().st_mtime <= 900, "journal_export_overdue")
                    result = vault.point(args.revision, journals)
                elif args.action in ("check", "scrub"):
                    result = vault.inspect(deep=args.action == "scrub")
                else:
                    result = vault.base() if args.action == "base" else vault.dump()
                for key in ("id", "bytes", "segments", "target", "sha256", "chain_sha256", "age_seconds",
                            "retained_days", "bases_checked", "longest_gap_seconds", "points_checked", "window_ok"):
                    if key in result:
                        event[key] = result[key]
                if args.require_window:
                    require(result["retained_days"] >= 14, "history_shorter_than_14_days")
                    require(result["longest_gap_seconds"] <= 900, "restore_point_gap_over_15_minutes")
                if args.action in ("base", "dump"):
                    try:
                        event["target"] = vault.latest("points")["target"]
                    except Unsafe as exc:
                        if str(exc) != "points_missing":
                            raise
                        event["target"] = None
        event["verified"] = True
    except Exception as exc:
        event.update(verified=False, error=str(exc) if isinstance(exc, Unsafe) else type(exc).__name__)
    event["finished"] = time.time()
    try:
        if (args.root.is_absolute() and not args.root.is_symlink() and (args.root / "events").is_dir()
                and not (args.root / "events").is_symlink() and (args.root / "vault.json").is_file()):
            save(args.root / "events" / (stamp() + ".json"), event)
    except OSError:
        event.update(verified=False, error="evidence_write_failed")
    try:
        if args.metrics and args.action in ("check", "scrub") and args.metrics.is_dir():
            prefix = "projectvpn_backup_" + args.action
            metrics = f"{prefix}_ok {int(event['verified'])}\n{prefix}_timestamp_seconds {event['finished']:.0f}\n"
            if "target" in event:
                metrics += f"{prefix}_point_seconds {event['target']:.0f}\n"
            if "retained_days" in event:
                metrics += f"{prefix}_retained_days {event['retained_days']:.4f}\n"
                metrics += f"{prefix}_longest_gap_seconds {event['longest_gap_seconds']:.0f}\n"
            metric = args.metrics / (prefix + ".prom")
            atomic(metric, metrics)
            metric.chmod(0o644)
        elif args.metrics and args.action in ("check", "scrub"):
            raise OSError("metrics_directory_missing")
    except OSError:
        event.update(verified=False, error="evidence_write_failed")
    print(json.dumps(event, sort_keys=True))
    return 0 if event["verified"] else 1


if __name__ == "__main__":
    sys.exit(cli())
