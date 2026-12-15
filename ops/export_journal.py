#!/usr/bin/env python3
"""Snapshot one live agent journal with SQLite backup before transferring via a private channel."""
import argparse
import os
import tempfile
from pathlib import Path

from vault import copy_journal, require, sha, sync_dir

if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--dest", type=Path, required=True)
    args = parser.parse_args()
    require(args.dest.is_absolute() and args.dest.suffix == ".sqlite3", "bad_export_path")
    require(args.dest.resolve() != args.source.resolve() and not args.dest.exists(), "choose_new_destination")
    with tempfile.TemporaryDirectory(dir=args.dest.parent) as tmp:
        output = Path(tmp) / "journal"
        rows = copy_journal(args.source, output)
        with output.open("rb") as stream:
            os.fsync(stream.fileno())
        os.link(output, args.dest)
        sync_dir(args.dest.parent)
        print(f"rows={rows} sha256={sha(output)}")
