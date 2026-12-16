"""Package, verify and roll back a code-only Family bot update on the private release."""

from __future__ import annotations

import argparse
import ctypes
import fcntl
import hashlib
import io
import json
import os
import re
import runpy
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile


JAIL = Path("/srv/family/root")
LIVE = JAIL / "opt/family/app"
ROOT = Path("/opt/projectvpn")
SEAL = Path("/srv/family/reliability/offsite/seal.py")
LOCK = Path("/run/lock/projectvpn-cutover.lock")
BOT = "family-bot.service"
ARCHIVER = "reliability/offsite/seal.py"
APP_FILES = frozenset({
    "application.py",
    "config.py",
    "delivery.py",
    "main.py",
    "storage.py",
    "vpn_bridge/cases.py",
    "vpn_bridge/checkout.py",
    "vpn_bridge/client.py",
    "vpn_bridge/devices.py",
    "vpn_bridge/interface.py",
    "vpn_bridge/private.py",
    "vpn_bridge/routes.py",
})
RENDER_FILES = frozenset({
    "shop_bot/__init__.py",
    "shop_bot/apps/bot/__init__.py",
    "shop_bot/apps/bot/account_views.py",
    "shop_bot/apps/bot/keyboards.py",
    "shop_bot/apps/bot/notification_views.py",
    "shop_bot/apps/bot/payment_views.py",
    "shop_bot/domain/services/offer.py",
    "shop_bot/schemas/bot.py",
})
FILES = sorted({ARCHIVER} | {"app/" + name for name in APP_FILES | RENDER_FILES})
PEERS = (
    "family-panel.service", "family-db.service", "family-api.socket",
    "projectvpn-api.service", "projectvpn-worker.service", "projectvpn-db.service",
    "projectvpn-cache.service", "family-vpn-api.socket", "pvn-archive-receive.service",
)
BACKUPS = ("family-backup.service", "family-offsite.service", "family-restore-check.service")
WORKERS = ("delivery", "cleanup", "cards", "staff", "payments", "news")
HEARTBEAT = JAIL / "var/lib/family/health/bot.json"
MAX_FILE = 1024 * 1024
MAX_BUNDLE = 2 * 1024 * 1024
PROBE = r"""
import os
import sys
from pathlib import Path

def deny(event, _):
    if event.startswith("socket.") or event in {"subprocess.Popen", "os.system"}:
        raise RuntimeError("offline probe")

sys.addaudithook(deny)
sys.path.insert(0, os.getcwd())
import family_api, main
from vpn_bridge import interface
from shop_bot.apps.bot import account_views
from shop_bot.schemas.bot import BotDashboardResponse

assert main.Bot is family_api.Bot
assert Path(account_views.__file__).is_relative_to(Path.cwd() / "shop_bot")
assert os.getenv("FAMILY_VPN_CHECKOUT", "").lower() != "true"
assert os.getenv("FAMILY_VPN_MODE") == "private"
assert os.getenv("FAMILY_VPN_BETA", "").lower() == "true"
caption, rows = interface.home(free=True)
assert "vless://" not in caption and "Продажи пока закрыты" in caption and rows
caption, _ = account_views._my_vpn_screen(BotDashboardResponse(), show_key=False)
assert "vless://" not in caption
print("verified")
"""


def need(ok, step):
    if not ok:
        raise ValueError(step)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def read(path, limit=MAX_FILE, *, root=False):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        need(
            stat.S_ISREG(info.st_mode) and info.st_size <= limit
            and path.resolve() == path and (not root or (info.st_uid == 0 and not info.st_mode & 0o022)),
            "unexpected file",
        )
        data = stream.read(limit + 1)
        need(len(data) == info.st_size, "file changed while reading")
        return data


def write_once(path, data):
    with path.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def replace(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            os.fchmod(stream.fileno(), 0o644)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(tmp, path)
            fsync_dir(path.parent)
        finally:
            tmp.unlink(missing_ok=True)


def directory(path):
    info = path.lstat()
    need(
        path.resolve() == path and stat.S_ISDIR(info.st_mode)
        and info.st_uid == 0 and not info.st_mode & 0o022,
        "unsafe rollout directory",
    )


def current_name(name, app=LIVE):
    return SEAL if name == ARCHIVER else app / name.removeprefix("app/")


def hashes(names, app=LIVE):
    result = {}
    for name in names:
        path = current_name(name, app)
        result[name] = sha(read(path, root=True)) if path.exists() or path.is_symlink() else None
    return result


def ref(value):
    need(isinstance(value, str) and re.fullmatch(r"[a-f0-9]{40}", value), "invalid Git revision")
    return value


def validate_hashes(values, *, absent=False):
    need(isinstance(values, dict) and list(sorted(values)) == FILES, "unexpected manifest paths")
    need(
        all((v is None and absent) or isinstance(v, str) and re.fullmatch(r"[a-f0-9]{64}", v)
            for v in values.values()),
        "invalid file hash",
    )


def git_source(revision, name):
    if name == ARCHIVER:
        path = "service_bot/deploy/resilience/offsite/seal.py"
    else:
        relative = name.removeprefix("app/")
        path = ("src/" if relative in RENDER_FILES else "service_bot/") + relative
    result = subprocess.run(
        ["git", "show", f"{revision}:{path}"], cwd=Path(__file__).resolve().parents[2],
        capture_output=True, timeout=15, check=False,
    )
    need(result.returncode == 0 and len(result.stdout) <= MAX_FILE, "missing or excessive source file")
    data = result.stdout
    if name == "app/main.py":
        need(data.count(b"from aiogram import Bot\n") == 1, "unexpected Family transport import")
        data = data.replace(b"from aiogram import Bot\n", b"from family_api import Bot\n")
    return data


def pack(args):
    revision = ref(args.revision)
    old = json.loads(read(args.baseline.resolve(strict=True)))
    validate_hashes(old, absent=True)
    files = {name: git_source(revision, name) for name in FILES}
    files["manifest.json"] = json.dumps({
        "revision": revision, "before": old, "after": {name: sha(data) for name, data in files.items()},
    }, sort_keys=True).encode()
    out = io.BytesIO()
    with ZipFile(out, "w", compression=ZIP_DEFLATED) as archive:
        for name, data in sorted(files.items()):
            archive.writestr(name, data)
    data = out.getvalue()
    need(len(data) <= MAX_BUNDLE, "bundle too large")
    write_once(args.bundle, data)
    print(sha(data))


def bundle(args):
    data = read(args.bundle.absolute(), MAX_BUNDLE)
    need(re.fullmatch(r"[a-f0-9]{64}", args.sha256) and sha(data) == args.sha256, "bundle checksum")
    with ZipFile(io.BytesIO(data)) as archive:
        entries = archive.infolist()
        need(
            sorted(info.filename for info in entries) == sorted(FILES + ["manifest.json"])
            and all(info.file_size <= MAX_FILE for info in entries),
            "unexpected bundle contents",
        )
        meta = json.loads(archive.read("manifest.json"))
        need(set(meta) == {"revision", "before", "after"}, "manifest shape")
        ref(meta["revision"])
        validate_hashes(meta["before"], absent=True)
        validate_hashes(meta["after"])
        files = {name: archive.read(name) for name in FILES}
    for name, contents in files.items():
        need(sha(contents) == meta["after"][name], "bundle member hash")
        compile(contents, name, "exec", dont_inherit=True)
    return meta, files


def system(*args, timeout=35):
    result = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
    need(result.returncode == 0, "system command failed")
    return result.stdout.strip()


def state(unit):
    return system("systemctl", "show", unit, "-p", "ActiveState", "--value")


def peers():
    result = {}
    for unit in PEERS:
        need(state(unit) == b"active", "peer unavailable")
        result[unit] = system("systemctl", "show", unit, "-p", "InvocationID", "--value")
    return result


def backups_idle():
    need(all(state(unit) == b"inactive" for unit in BACKUPS), "Family backup job running")


def verified_host():
    need(os.geteuid() == 0 and os.path.ismount(JAIL), "private Family host required")
    for path in (LIVE.parent, LIVE, ROOT / "rollback", SEAL.parent):
        directory(path)
    need((ROOT / "rollback/db114982a673/active").is_file(), "private Family release missing")
    need((ROOT / "updates/2e9621a8c7b9/manifest.json").is_file(), "Soter baseline missing")
    socket = LIVE.parent / "vpn-checkout/api.sock"
    need(not socket.exists() and not socket.is_symlink(), "checkout is installed")


def validate_selector(app, seal):
    archive = runpy.run_path(str(seal))
    for name in FILES:
        source = seal if name == ARCHIVER else current_name(name, app)
        need(not archive["BLOCKED"].search(read(source, root=True)), "archive secret filter")
    need(archive["FAMILY_RENDER"] == RENDER_FILES, "archive render allowlist")


def preflight(candidate):
    probe = (
        "systemd-run", "--quiet", "--pipe", "--wait", "--collect",
        "-p", "Type=exec", "-p", "User=svc_bot", "-p", "Group=svc_bot",
        "-p", f"RootDirectory={JAIL}",
        "-p", f"WorkingDirectory=/{candidate.relative_to(JAIL)}",
        "-p", "EnvironmentFile=/etc/projectvpn/family-bot.env",
        "-p", "NoNewPrivileges=yes", "-p", "ProtectSystem=strict",
        "-p", "RestrictAddressFamilies=AF_UNIX", "-p", "LimitCORE=0",
        "/opt/family/venv/bin/python", "-IB", "-c", PROBE,
    )
    need(system(*probe, timeout=45) == b"verified", "private bot candidate import")


def make_candidate(candidate, files):
    for path in LIVE.rglob("*"):
        info = path.lstat()
        need(
            (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))
            and info.st_uid == 0 and not info.st_mode & 0o022,
            "unsafe file in active Family app",
        )
    shutil.copytree(LIVE, candidate)
    for name in FILES:
        if name != ARCHIVER:
            target = current_name(name, candidate)
            parents = target.relative_to(candidate).parents
            for relative in reversed(parents):
                directory_path = candidate / relative
                if not directory_path.exists():
                    directory_path.mkdir()
                    directory_path.chmod(0o755)
            replace(target, files[name])


def exchange(left, right):
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.renameat2(-100, os.fsencode(left), -100, os.fsencode(right), 2):
        raise OSError(ctypes.get_errno(), "atomic app exchange")
    fsync_dir(left.parent)


def wait_bot(start):
    until = time.monotonic() + 105
    while time.monotonic() < until:
        if state(BOT) == b"active":
            pid = system("systemctl", "show", BOT, "-p", "MainPID", "--value")
            try:
                hb = json.loads(read(HEARTBEAT))
                if (hb["state"] == "running" and hb["pid"] == int(pid)
                        and hb["timestamp"] > time.time() - 25 and hb["poll"] >= start
                        and all(hb["workers"].get(name, 0) >= start for name in WORKERS)):
                    return
            except (OSError, ValueError, KeyError, TypeError):
                pass
        time.sleep(1)
    raise RuntimeError("new Family poll and workers not confirmed")


def start_bot():
    start = time.time()
    system("systemctl", "start", BOT)
    wait_bot(start)


def location(revision):
    return ROOT / "rollback" / ("family-bot-" + revision), LIVE.parent / ("bot-spare-" + revision)


def verify_live(meta, state_key, active_archive=True):
    need(hashes(FILES) == meta[state_key], "unexpected active Family file hashes")
    if active_archive:
        archive = runpy.run_path(str(SEAL))
        listing = set(archive["selected"](Path("/")))
        need(
            all(current_name(name) in listing for name in FILES),
            "new bot modules or seal missing from backups",
        )


def restore(meta, prior, other, previous):
    # The new selector also supports the old app. Exchange the code first.
    system("systemctl", "stop", BOT)
    paths = [name for name in FILES if name != ARCHIVER]
    old = {name: meta[previous][name] for name in paths}
    if hashes(paths) != old:
        need(hashes(paths, other) == old, "rollback code hash")
        exchange(LIVE, other)
    replace(SEAL, prior)
    verify_live(meta, previous, active_archive=(previous == "after"))
    start_bot()


def rollout(args):
    meta, files = bundle(args)
    verify_live(meta, "before", active_archive=False)
    initial = peers()
    need(state(BOT) == b"active", "Family bot not active")
    backups_idle()
    if args.action == "check":
        with tempfile.TemporaryDirectory(prefix="bot-check-", dir=LIVE.parent) as tmp:
            workspace = Path(tmp)
            workspace.chmod(0o755)
            candidate = workspace / "app"
            make_candidate(candidate, files)
            seal = workspace / "seal.py"
            write_once(seal, files[ARCHIVER])
            validate_selector(candidate, seal)
            preflight(candidate)
        print("Verified staged private bot and native screens. Running Family bot unchanged.")
        return
    record, candidate = location(meta["revision"])
    need(not record.exists() and not candidate.exists(), "rollout revision already staged")
    record.mkdir(mode=0o700)
    prior = read(SEAL, root=True)
    write_once(record / "before-seal.py", prior)
    write_once(record / "after-seal.py", files[ARCHIVER])
    write_once(record / "manifest.json", json.dumps(meta, sort_keys=True).encode())
    fsync_dir(record)
    fsync_dir(record.parent)
    make_candidate(candidate, files)
    validate_selector(candidate, record / "after-seal.py")
    preflight(candidate)
    verify_live(meta, "before", active_archive=False)
    backups_idle()
    try:
        system("systemctl", "stop", BOT)
        need(state(BOT) == b"inactive", "Family bot still running")
        backups_idle()
        # The updated selector accepts the old and new trees during the atomic exchange.
        replace(SEAL, files[ARCHIVER])
        exchange(LIVE, candidate)
        verify_live(meta, "after")
        start_bot()
        need(peers() == initial, "a peer service restarted")
    except BaseException:
        restore(meta, prior, candidate, "before")
        raise
    print("New Family bot polling. Panel, ProjectVPN runtime and archive receiver preserved.")


def rollback(args):
    record, other = location(ref(args.revision))
    directory(record)
    directory(other)
    meta = json.loads(read(record / "manifest.json", root=True))
    need(meta["revision"] == args.revision, "wrong rollback revision")
    validate_hashes(meta["before"], absent=True)
    validate_hashes(meta["after"])
    paths = [name for name in FILES if name != ARCHIVER]
    expected = {key: {name: meta[key][name] for name in paths} for key in ("before", "after")}
    running = hashes(paths)
    need(running in expected.values(), "unexpected current Family bot")
    if running == expected["after"]:
        need(hashes(paths, other) == expected["before"], "prior bot files changed")
    old = read(record / "before-seal.py", root=True)
    new = read(record / "after-seal.py", root=True)
    need(sha(old) == meta["before"][ARCHIVER] and sha(new) == meta["after"][ARCHIVER],
         "saved seal versions changed")
    working_seal = read(SEAL, root=True)
    need(working_seal in (old, new), "unexpected current archive selector")
    if running == expected["before"] and working_seal == old and state(BOT) == b"active":
        print("Previous Family bot already active.")
        return
    initial = peers()
    backups_idle()
    try:
        restore(meta, old, other, "before")
        need(peers() == initial, "a peer service restarted")
    except BaseException:
        if running == expected["after"]:
            restore(meta, new, other, "after")
        raise
    print("Previous Family bot and backup selector restored.")


def interrupted(_signum, _frame):
    raise KeyboardInterrupt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("baseline")
    packing = commands.add_parser("pack")
    packing.add_argument("revision")
    packing.add_argument("baseline", type=Path)
    packing.add_argument("bundle", type=Path)
    for cmd in ("check", "apply"):
        load = commands.add_parser(cmd)
        load.add_argument("bundle", type=Path)
        load.add_argument("sha256")
    commands.add_parser("rollback").add_argument("revision")
    args = parser.parse_args()
    os.umask(0o077)
    if args.action == "pack":
        pack(args)
        return
    verified_host()
    if args.action == "baseline":
        print(json.dumps(hashes(FILES), sort_keys=True))
        return
    with os.fdopen(os.open(LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "r+") as lock:
        info = os.fstat(lock.fileno())
        need(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022,
             "unsafe shared cutover lock")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        signal.signal(signal.SIGTERM, interrupted)
        if args.action == "rollback":
            rollback(args)
        else:
            rollout(args)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, KeyboardInterrupt) as exc:
        # Never pass subprocess output, environment, paths or socket replies to the journal.
        label = " ".join(str(exc).split())
        if not isinstance(exc, ValueError) or not re.fullmatch("[a-zA-Z ]{1,100}", label):
            label = type(exc).__name__
        sys.exit("Family bot update failed: " + label)
