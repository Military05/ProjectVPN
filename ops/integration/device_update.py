"""Install or reverse the device guide on the verified private release. Bot only."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import runpy
import shutil
import stat
import sys
import time
from pathlib import Path

import check_private
import preflight
from credentials import db_read
from preflight import JAIL, LIVE, PARENT, paths, require

# On the server the guarded version is installed beside the original switch.
if Path(__file__).with_name("cutover_guarded.py").is_file():
    import cutover_guarded as cutover
else:
    import cutover

BASE = "db114982a673"
UPDATE = "d0777449b4abeaddf62460517bcc1010aac1e0fd"
ROOT = Path("/opt/projectvpn")
PATCH = ROOT / "updates" / UPDATE[:12]
BOT = "family-bot.service"
ARCHIVER = "reliability/offsite/seal.py"
ADDED = {"app/vpn_bridge/devices.py", "app/vpn_bridge/connection_guide.json"}
FILES = sorted(
    {
        *ADDED,
        "app/application.py",
        "app/delivery.py",
        *(f"app/vpn_bridge/{n}.py" for n in ("__init__", "routes", "cases", "private", "views")),
        ARCHIVER,
    }
)
PROBE = """
from vpn_bridge import devices
from delivery import markup
assert len(devices.catalog()["platforms"])==5
assert len(devices.catalog()["stages"])==4
for code in devices.catalog()["platforms"]:
    caption,buttons=devices.page("ui2:guide:"+code,True)
    assert len(caption)<1024 and ('Получить ключ','ui2:key') in buttons
    keys=markup(buttons,cover='vpn').inline_keyboard
    assert {b.url for line in keys for b in line if b.url}==set(devices.URLS.values())
assert devices.description("ios:connect",True) and not devices.description("refund",True)
"""


def trusted(file):
    info = file.lstat()
    require(
        file.resolve() == file
        and info.st_uid == 0
        and not info.st_mode & 0o022
        and stat.S_ISREG(info.st_mode)
        and info.st_size <= 1024 * 1024,
        "trusted update",
    )
    return file.read_bytes()


def current(name):
    return cutover.SEAL if name == ARCHIVER else JAIL / "opt/family" / name


def verified(updated):
    release, _ = paths(BASE)
    require(
        os.path.ismount(JAIL)
        and LIVE.resolve() == LIVE
        and (ROOT / "rollback" / BASE / "active").is_file(),
        "active private base",
    )
    info = json.loads(trusted(PATCH / "manifest.json"))
    require(
        info["base"] == BASE and info["revision"] == UPDATE and sorted(info["files"]) == FILES,
        "update identity",
    )
    for name in FILES:
        new = trusted(PATCH / name)
        require(hashlib.sha256(new).hexdigest() == info["files"][name], "payload mismatch")
        if name.endswith(".py"):
            compile(new, name, "exec")
        if not updated and name in ADDED:
            require(not current(name).exists() and not current(name).is_symlink(), "existing guide")
        else:
            expected = new if updated else trusted(release / "family" / name)
            require(trusted(current(name)) == expected, "working version changed")
    return release / "family"


def candidate():
    require(
        all(
            p.resolve() == p and p.stat().st_uid == 0 and not p.stat().st_mode & 0o022
            for p in LIVE.rglob("*")
        ),
        "live tree",
    )
    test = PARENT / ("verify-guide-" + UPDATE[:12])
    test.mkdir(mode=0o755)
    old_live, old_probe = preflight.LIVE, preflight.PROBE
    try:
        shutil.copytree(LIVE, test, dirs_exist_ok=True)
        for name in FILES:
            if name != ARCHIVER:
                cutover.put(PATCH / name, test / name.removeprefix("app/"))
        # Run in the real bot's jail with a fake Telegram sink, before stopping anything.
        preflight.LIVE = test
        preflight.PROBE = old_probe.replace(
            "asyncio.run(check())", PROBE + "\nasyncio.run(check())"
        )
        require(PROBE in preflight.PROBE, "probe")
        preflight.role_check(BASE, "bot", live=True)
        seal = runpy.run_path(str(PATCH / ARCHIVER))
        require(
            all(not seal["BLOCKED"].search(trusted(PATCH / name)) for name in FILES),
            "backup compatibility",
        )
    finally:
        preflight.LIVE, preflight.PROBE = old_live, old_probe
        shutil.rmtree(test)


def healthy():
    require(
        all(
            cutover.active(n)
            for n in (
                BOT,
                "family-panel.service",
                "family-db.service",
                "family-api.socket",
                "family-telegram-link.service",
                "projectvpn-api.service",
                "family-vpn-api.socket",
            )
        ),
        "service health",
    )
    require((Path("/run/family-telegram-link/control")).is_socket(), "Telegram transport")
    require(
        cutover.usable(8765, "/api/healthz") and cutover.usable(18080, "/health/ready"),
        "API readiness",
    )
    require(db_read("SELECT COUNT(*) FROM schema_versions") == "30", "schema")
    require(
        not any(
            cutover.active(n)
            for n in (
                "family-backup.service",
                "family-restore-check.service",
                "family-offsite.service",
            )
        ),
        "wait for recovery job",
    )


def install(source, updated):
    cutover.invoke("systemctl", "stop", BOT, timeout=35)
    require(not cutover.active(BOT), "single receiver")
    for name in FILES:
        dest = current(name)
        if not updated and name in ADDED:
            if dest.exists():
                require(trusted(dest) == trusted(PATCH / name), "unexpected added file")
                dest.unlink()
            continue
        cutover.put(source / name, dest)
    verified(updated)
    seal = runpy.run_path(str(cutover.SEAL))
    items = list(seal["selected"](Path("/")))
    require(all(not seal["BLOCKED"].search(seal["read"](f)) for f in items), "offsite contents")
    require(all((current(name) in items) == updated for name in ADDED), "offsite guide")
    started = time.time()
    cutover.invoke("systemctl", "start", BOT, timeout=35)
    require(cutover.ready(started), "Telegram polling")
    print("Bot healthy, six workers and poll verified. Panel stayed online.", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check", "apply", "check-current", "rollback"))
    args = parser.parse_args()
    require(os.getuid() == 0, "root only")
    os.umask(0o022)
    with Path("/run/lock/projectvpn-cutover.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        will_update = args.action in ("check", "apply")
        original = verified(not will_update)
        healthy()
        check_private.check()
        if will_update:
            candidate()
        if args.action.startswith("check"):
            print("Guide version and private roles verified", flush=True)
            return
        healthy()
        require(
            db_read(
                "SELECT count(*) FROM outbox WHERE sent_id IS NULL AND failed IS NULL "
                "AND retired_sent_id IS NULL"
            )
            == "0",
            "pending delivery",
        )
        try:
            install(PATCH if will_update else original, will_update)
        except BaseException:
            print("Restoring prior files", flush=True)
            install(original if will_update else PATCH, not will_update)
            raise


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001 - never echo request bodies or raw database output
        sys.exit("Family device update: " + type(exc).__name__)
