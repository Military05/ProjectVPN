"""Install or reverse the Soter panel on the verified private Family release. Web only."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import http.client
import json
import os
import runpy
import shutil
import sys
import time
from pathlib import Path

import device_update as guide
import preflight
from device_update import ARCHIVER, BASE, ROOT, current, cutover, trusted
from preflight import JAIL, LIVE, PARENT, paths, require

PANEL = "family-panel.service"
REVISION = "2e9621a8c7b9bc50ea491a7d94768f3fd24e3762"
MANIFEST = "6125743a361d5c6c6c0a7ea8aa5afe0fcdefe40519ea41c2dd221726abc148db"
PATCH = ROOT / "updates" / REVISION[:12]
ADDED = {
    "app/admin/soter.py",
    "app/admin/soter_ui/index.html",
    "app/admin/soter_ui/assets/styles.css",
    "app/admin/soter_ui/assets/app.js",
    "app/admin/soter_ui/assets/family.js",
    "app/web/dist/assets/index-BWE3YIW_.js",
    "app/web/dist/assets/index-wC6UGDwH.css",
}
CHANGED = {"app/admin/app.py", "app/admin/vpn.py", "app/web/dist/index.html", ARCHIVER}
FILES = sorted(ADDED | CHANGED)

PROBE = r"""
import asyncio, os, sys
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, os.getcwd())
from admin import app, soter
from admin.settings import Settings
from fastapi import HTTPException

async def check():
    cfg = Settings.load()
    assert cfg.vpn.admin and cfg.vpn.mode == 'private' and len(cfg.vpn_admins) == 1
    assert cfg.cookie == 'local_service_admin'
    assert soter.UI == Path.cwd()/'admin/soter_ui'
    assert all((soter.UI/'assets'/f).stat().st_size for f in soter.ASSETS)
    assert 'admin-token' not in soter.page() and 'data-family-session' in soter.page()
    request = SimpleNamespace(app=app.create_app(cfg))
    try:
        await soter.snapshot(request, SimpleNamespace(username=''))
    except HTTPException as e:
        assert e.status_code == 403
    else:
        raise RuntimeError('missing role check')
    view = await soter.snapshot(request, SimpleNamespace(username=next(iter(cfg.vpn_admins))))
    assert view['network']['profiles'] == view['network']['participants'] == 2
    assert view['network']['paused'] and view['network']['mode'] == 'private'
    assert [row['slot'] for row in view['buyers']] == [1,2]
    assert all(set(row) == {'slot','orders'} for row in view['buyers'])
    assert 'telegram_id' not in repr(view) and 'vless://' not in repr(view)
    assert not any(str(n) in repr(view['buyers']) for n in cfg.vpn.members)
asyncio.run(check())
print("verified")
"""


def prior(name):
    if name == ARCHIVER:
        return guide.PATCH / ARCHIVER
    return paths(BASE)[0] / "family" / name


def verified(updated):
    require(
        os.path.ismount(JAIL)
        and LIVE.resolve() == LIVE
        and (ROOT / "rollback" / BASE / "active").is_file()
        and guide.UPDATE[:12] == "d0777449b4ab"
        and BASE == "db114982a673",
        "expected private release",
    )
    manifest = trusted(PATCH / "manifest.json")
    require(hashlib.sha256(manifest).hexdigest() == MANIFEST, "signed-off manifest")
    meta = json.loads(manifest)
    require(
        meta["revision"] == REVISION
        and meta["guide"] == guide.UPDATE[:12]
        and meta["base"] == BASE
        and sorted(meta["files"]) == FILES,
        "panel identity",
    )
    for name in FILES:
        data = trusted(PATCH / name)
        require(hashlib.sha256(data).hexdigest() == meta["files"][name], "asset mismatch")
        if name.endswith(".py"):
            compile(data, name, "exec")
        target = current(name)
        if name in ADDED and not updated:
            require(not target.exists() and not target.is_symlink(), "new file already exists")
        else:
            require(trusted(target) == (data if updated else trusted(prior(name))), "file drift")
    if not updated:
        guide.verified(True)
    for name in ("app/admin/soter_ui", "app/admin/soter_ui/assets"):
        dest = current(name)
        require(
            dest.is_dir()
            and dest.resolve() == dest
            and not dest.stat().st_uid
            and not dest.stat().st_mode & 0o022
            if updated
            else not dest.exists() and not dest.is_symlink(),
            "private UI directory",
        )


def role_check(path):
    previous = preflight.LIVE, preflight.PROBE
    try:
        preflight.LIVE, preflight.PROBE = path, PROBE
        preflight.role_check(BASE, "panel", live=True)
    finally:
        preflight.LIVE, preflight.PROBE = previous


def candidate():
    require(
        all(
            not p.is_symlink() and not p.stat().st_uid and not p.stat().st_mode & 0o022
            for p in LIVE.rglob("*")
        ),
        "panel ownership",
    )
    dest = PARENT / ("verify-soter-" + REVISION[:12])
    dest.mkdir(mode=0o755)
    try:
        shutil.copytree(LIVE, dest, dirs_exist_ok=True)
        for name in FILES:
            if name != ARCHIVER:
                target = dest / name.removeprefix("app/")
                target.parent.mkdir(parents=True, exist_ok=True)
                cutover.put(PATCH / name, target)
        role_check(dest)
        seal = runpy.run_path(str(PATCH / ARCHIVER))
        require(all(not seal["BLOCKED"].search(trusted(PATCH / n)) for n in FILES), "archive rules")
    finally:
        shutil.rmtree(dest)


def get(path):
    conn = http.client.HTTPConnection("127.0.0.1", 8765, timeout=4)
    try:
        conn.request("GET", path)
        res = conn.getresponse()
        return res.status, res.getheader("Location"), res.read(10000)
    finally:
        conn.close()


def check_http(updated):
    until = time.monotonic() + 30
    while not cutover.usable(8765, "/api/healthz"):
        require(time.monotonic() < until, "panel readiness")
        time.sleep(0.35)
    code, _, body = get("/")
    require(code == 200 and body == trusted(LIVE / "web/dist/index.html"), "Family UI")
    if updated:
        require(get("/admin-ui/")[:2] == (303, "/#soter"), "login required")
        require(get("/api/vpn/soter")[0] == 401, "no anonymous data")
        require(get("/admin-ui/assets/app.js")[0] == 401, "no anonymous assets")
    else:
        require(get("/api/vpn/soter")[0] == 404, "restored panel")


def install(updated):
    cutover.invoke("systemctl", "stop", PANEL, timeout=30)
    require(not cutover.active(PANEL), "stop panel")
    if updated:
        for folder in ("app/admin/soter_ui", "app/admin/soter_ui/assets"):
            current(folder).mkdir(mode=0o755, exist_ok=True)
    for name in FILES:
        target = current(name)
        if updated:
            cutover.put(PATCH / name, target)
        elif name in CHANGED:
            cutover.put(prior(name), target)
        elif target.exists():
            require(trusted(target) == trusted(PATCH / name), "unexpected local edits")
            target.unlink()
    if not updated:
        for folder in ("app/admin/soter_ui/assets", "app/admin/soter_ui"):
            if current(folder).exists():
                current(folder).rmdir()
    verified(updated)
    cutover.invoke("systemctl", "start", PANEL, timeout=35)
    check_http(updated)
    # Check only the file selection and safety filters. Do not send a new backup.
    seal = runpy.run_path(str(cutover.SEAL))
    items = set(seal["selected"](Path("/")))
    require(all((current(name) in items) == updated for name in ADDED), "UI in backups")
    require(all(not seal["BLOCKED"].search(seal["read"](f)) for f in items), "archive contents")
    print("Family panel healthy, access policy and backup selection verified", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check", "apply", "check-current", "rollback"))
    action = parser.parse_args().action
    require(os.getuid() == 0, "root only")
    os.umask(0o022)
    with Path("/run/lock/projectvpn-cutover.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        update = action in {"check", "apply"}
        verified(not update)
        guide.healthy()
        if update:
            candidate()
        elif action == "check-current":
            role_check(LIVE)
            check_http(True)
        if action.startswith("check"):
            print("Panel and ProjectVPN session verified", flush=True)
            return
        guide.healthy()
        verified(not update)
        try:
            install(update)
        except BaseException:
            print("Reverting panel switch", flush=True)
            install(not update)
            raise


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        sys.exit("Soter panel update failed: " + type(exc).__name__)
