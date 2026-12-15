"""Recheck a previously staged kit using only trusted pins and stdlib. No application imports."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
from importlib.metadata import distributions
from pathlib import Path
from zipfile import ZipFile


def require(ok, label):
    if not ok:
        raise ValueError(label)


def private(path, directory=False):
    st = path.lstat()
    mode = stat.S_IFDIR | 0o700 if directory else stat.S_IFREG | 0o600
    require(st.st_uid == os.getuid() and st.st_mode == mode, "unexpected owner, mode or link")
    if not directory:
        require(st.st_nlink == 1, "unexpected hard link")


def normalized(name):
    return re.sub("[-_.]+", "-", name.lower())


def verify(role, revision, digest):
    require(
        re.fullmatch("[0-9a-f]{40}", revision) and re.fullmatch("[0-9a-f]{64}", digest),
        "invalid reference",
    )
    home = Path.home()
    require(home.is_absolute() and home == home.resolve(), "unexpected home")
    parent = home / "projectvpn-prep"
    dest = parent / (revision[:12] + "-" + digest[:12])
    payload = dest / "payload"
    for folder in (parent, dest, payload):
        private(folder, directory=True)
    bundle = dest / "bundle.zip"
    receipt = dest / "VERIFIED.json"
    private(bundle)
    private(receipt)
    with bundle.open("rb") as source:
        require(hashlib.file_digest(source, "sha256").hexdigest() == digest, "archive checksum")
        files = set()
        for path in payload.rglob("*"):
            private(path, directory=path.is_dir())
            if path.is_file():
                files.add(path.relative_to(payload).as_posix())
        with ZipFile(source) as archive:
            require(
                set(archive.namelist()) == files and len(files) == len(archive.namelist()),
                "file list",
            )
            for name in sorted(files):
                require((payload / name).read_bytes() == archive.read(name), "file contents")
    release = json.loads((payload / "RELEASE.json").read_bytes())
    require(
        release
        == {
            "role": role,
            "revision": revision,
            "active": False,
            "messages": False,
            "payments": False,
        },
        "release",
    )
    req = {}
    for line in (payload / "runtime.lock").read_text().splitlines():
        key, version = line.split()[0].split("==")
        req[normalized(key)] = version
    site = dest / "venv/lib/python3.12/site-packages"
    require(site.is_dir() and site.resolve() == site, "virtual environment")
    installed = {normalized(d.name): d.version for d in distributions(path=[str(site)]) if d.name}
    require(req and all(installed.get(k) == v for k, v in req.items()), "installed versions")
    record = json.loads(receipt.read_bytes())
    expected = {
        "revision": revision,
        "release": dest.name,
        "archive_sha256": digest,
        "role": role,
        "files": len(files),
        "wheels": len(req),
        "family_wheels_stored": sum(n.startswith("family/wheels/") for n in files),
        "active": False,
        "unit_syntax": role == "yandex",
    }
    require(
        all(record.get(k) == v for k, v in expected.items()) and record.get("routes", 0) > 0,
        "receipt",
    )
    return {
        "role": role,
        "release": dest.name,
        "payload_files": len(files),
        "versions": len(req),
        "sha256": digest,
        "private": True,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=("yandex", "netherlands"))
    parser.add_argument("revision")
    parser.add_argument("sha256")
    args = parser.parse_args()
    print(json.dumps(verify(args.role, args.revision, args.sha256), sort_keys=True))
