"""One monitoring pass. No Telegram polling, business writes or VPN restarts."""

import argparse
import fcntl
import json
import os
import shutil
import stat
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path("/srv/family/root")
OPS = Path("/var/lib/family-ops")
STATE = OPS / "monitor.json"
MAINTENANCE = Path("/etc/family/maintenance")
HEARTBEAT = ROOT / "var/lib/family/health/bot.json"
BACKUPS = ROOT / "var/backups/family"
NOTIFY = "/srv/family/reliability/notify.py"
PG = "/usr/lib/postgresql/17/bin/psql"
ENTER = "/srv/family/stage/enter"
VPN = {
    "yc-relay.service": 443,
    "nl-pilot-xray.service": 24443,
    "nl-happ-edge.service": 9443,
}
DB, BOT, PANEL = "family-db.service", "family-bot.service", "family-panel.service"
TIMER = "family-backup.timer"
VERIFY_TIMER = "family-restore-check.timer"
OFFSITE_TIMER = "family-offsite.timer"
SOCKET = "family-api.socket"
BACKUP = "family-backup.service"
WORKERS = ("delivery", "cleanup", "cards", "staff", "payments", "news")
HOUR = 3600

# The advisory lock is the single bigint key acquired by Store.lock_poller().
# Never return Telegram IDs, invoices, message bodies, or other client data.
SQL = """
WITH lock_key AS (
  SELECT hashtextextended('service_bot:poller:' || current_schema(), 0) AS k
), ready AS (
  SELECT o.id,o.attempts FROM outbox o
  WHERE o.sent_id IS NULL AND o.retired_sent_id IS NULL AND o.failed IS NULL
    AND o.due<=extract(epoch from now())
    AND NOT EXISTS (SELECT 1 FROM staff_cleanup c WHERE c.entry=o.id)
    AND NOT EXISTS (SELECT 1 FROM outbox p WHERE p.destination=o.destination
      AND p.topic IS NOT DISTINCT FROM o.topic AND p.id<o.id
      AND p.sent_id IS NULL AND p.retired_sent_id IS NULL AND p.failed IS NULL
      AND NOT EXISTS (SELECT 1 FROM staff_cleanup c WHERE c.entry=p.id))
  ORDER BY o.id LIMIT 1
)
SELECT json_build_object(
 'locks',(SELECT count(*) FROM pg_locks l JOIN pg_stat_activity a USING(pid)
    CROSS JOIN lock_key WHERE a.datname=current_database() AND a.usename='svc_bot'
    AND l.locktype='advisory' AND l.granted AND l.objsubid=1
    AND l.classid::bigint=((k>>32)&4294967295) AND l.objid::bigint=(k&4294967295)),
 'head',(SELECT md5(id::text||':'||attempts::text) FROM ready),
 'uncertain',((SELECT count(*) FROM outbox WHERE failed IN
   ('ReminderUnconfirmed','ShiftUnconfirmed') AND sent_id IS NULL)
   +(SELECT count(*) FROM news_posts WHERE state='uncertain')
   +(SELECT count(*) FROM support_reminders WHERE uncertain)),
 'stale_news',EXISTS(SELECT FROM news_posts WHERE
     (state='sending' AND updated_at < now()-interval '10 minutes')
     OR (state='queued' AND due < now()-interval '10 minutes')),
 'durable',(current_setting('fsync')='on' AND current_setting('full_page_writes')='on'
   AND current_setting('synchronous_commit')='on' AND NOT pg_is_in_recovery()),
 'ledger', (SELECT count(*) FROM (SELECT 1 FROM bill_ledger LIMIT 1) b) IS NOT NULL
);
"""


def run(args, *, timeout=4, data=None):
    """Discard all service/transport diagnostics that might contain private data."""
    try:
        result = subprocess.run(
            args,
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            text=True,
            check=False,
        )
        return result.returncode, result.stdout.strip()
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return -1, ""


def json_file(path):
    # The bot writes its own heartbeat. Never follow a symlink as root.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("not regular")
        obj = json.loads(stream.read(65536))
        if not isinstance(obj, dict):
            raise TypeError("not object")
        return obj


def save(state):
    tmp = OPS / ".monitor.tmp"
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(state, fh, sort_keys=True)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, STATE)
    fd = os.open(OPS, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def units():
    names = [DB, BOT, PANEL, SOCKET, TIMER, BACKUP, VERIFY_TIMER, OFFSITE_TIMER, *VPN]
    _rc, out = run(
        ["systemctl", "show", "-p", "Id,ActiveState,MainPID,UnitFileState", *names]
    )
    result = {}
    for group in out.split("\n\n"):
        values = dict(line.split("=", 1) for line in group.splitlines() if "=" in line)
        if values.get("Id") in names:
            result[values["Id"]] = values
    return result


def active(status, unit):
    return status.get(unit, {}).get("ActiveState") == "active"


def postgres():
    code, output = run(
        [
            ENTER,
            "runuser",
            "-u",
            "family_pg",
            "--",
            "env",
            "PGOPTIONS=-c default_transaction_read_only=on -c statement_timeout=3000 -c lock_timeout=1200",
            "PGCONNECT_TIMEOUT=2",
            PG,
            "-X",
            "-w",
            "-h",
            "/var/lib/family/socket",
            "-d",
            "service_bot",
            "-qAt",
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            SQL,
        ],
        timeout=7,
    )
    if code:
        return {}
    try:
        obj = json.loads(output)
        return obj if isinstance(obj, dict) else {}
    except ValueError:
        return {}


def http_checks():
    curl = [
        "curl",
        "-q",
        "--noproxy",
        "*",
        "-s",
        "--max-time",
        "3",
        "--connect-timeout",
        "2",
    ]
    rc, body = run([*curl, "-f", "http://127.0.0.1:8765/api/healthz"])
    try:
        api = rc == 0 and json.loads(body) == {"ok": True}
    except ValueError:
        api = False
    # A deliberate 404 from the public root tests TLS and the loopback edge.
    # This is not an end-to-end VPN test. No private subscription URL is used.
    code, response = run(
        [
            *curl,
            "--connect-to",
            "153.51.173.244:9443:127.0.0.1:9443",
            "-o",
            "/dev/null",
            "-w",
            "%{http_code}",
            "https://153.51.173.244:9443/",
        ]
    )
    return api, code == 0 and response == "404"


def vpn_listeners():
    rc, output = run(["ss", "-H", "-lnt"])
    if rc:
        return set()
    return {
        int(addr)
        for line in output.splitlines()
        if len(line.split()) >= 4
        if (addr := line.split()[3].rsplit(":", 1)[-1]).isdigit()
    }


def fresh(now, stamp, maxage):
    return type(stamp) in (int, float) and 0 < stamp and -5 <= now - stamp <= maxage


def recent_file(path, now, maxage, *, dump=False):
    try:
        info = path.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_size <= 0
            or not fresh(now, info.st_mtime, maxage)
        ):
            return False
        if dump:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                return stream.read(5) == b"PGDMP"
        return True
    except OSError:
        return False


def verified_restore(now):
    marker = OPS / "verified.json"
    if not recent_file(marker, now, 9 * 24 * HOUR):
        return False
    try:
        return json_file(marker).get("orphan_count") == 0
    except (OSError, TypeError, ValueError):
        return False


def space(path):
    try:
        used = shutil.disk_usage(path)
        return (
            used.free > max(1024**3, used.total * 0.1)
            and os.statvfs(path).f_favail > 1024
        )
    except OSError:
        return False


def bot_checks(status, hb, now, billing):
    valid = bool(
        active(status, BOT)
        and hb.get("state") == "running"
        and str(hb.get("pid")) == status[BOT].get("MainPID")
        and fresh(now, hb.get("timestamp"), 25)
    )
    timers = hb.get("worker_retry_until", {})
    workers = hb.get("workers", {})
    if not isinstance(timers, dict) or not isinstance(workers, dict):
        valid = False
    optional = ("vpn_orders", "vpn_support") if valid and ("vpn_orders" in workers or "vpn_support" in workers) else ()
    workers_ok = valid and all(
        fresh(now, workers.get(n), 180)
        or (type(timers.get(n)) in (int, float) and now < timers[n])
        for n in (*WORKERS, *optional)
    )
    # Confirm getUpdates even for an empty inbox. A large batch may still be
    # consuming updates from the last successful response.
    poll = valid and (
        fresh(now, hb.get("poll"), 100) or fresh(now, hb.get("update"), 100)
    )
    payment = workers_ok and fresh(now, hb.get("payments_ok"), 180)
    paused = hb.get("telegram_retry_until")
    cooldown = valid and type(paused) in (int, float) and paused > now
    return {
        "bot": valid,
        "poll": poll,
        "workers": workers_ok,
        "payments": payment if billing else None,
    }, cooldown


def observe(state, now):
    status = units()
    mounted = os.path.ismount(ROOT)
    db = postgres() if mounted and active(status, DB) else {}
    api, edge = http_checks()
    ports = vpn_listeners()
    try:
        hb = json_file(HEARTBEAT)
    except (TypeError, ValueError, OSError):
        hb = {}
    if (
        active(status, BOT)
        and hb.get("state") in ("starting", "retry", "stopping")
        and str(hb.get("pid")) == status[BOT].get("MainPID")
        and fresh(now, hb.get("timestamp"), 25)
    ):
        # The process is already retrying its own connection or draining.
        # Report prolonged downtime without interrupting that backoff.
        status[BOT]["transition"] = True
    local = datetime.fromtimestamp(now, ZoneInfo("Europe/Amsterdam"))
    checks, cooldown = bot_checks(status, hb, now, 10 <= local.hour < 20)
    head = db.get("head")
    if db and (not head or state.get("head") != head):
        state.update(head=head, head_since=now)
    stuck = bool(head and now - state.get("head_since", now) >= 600)
    checks.update(
        db=bool(db),
        lock=(db.get("locks") == 1) if db else None,
        ledger=db.get("durable") and db.get("ledger") if db else None,
        queue=not stuck and not db.get("stale_news") if db else None,
        review=db.get("uncertain") == 0 if db else None,
        panel=active(status, PANEL) and api,
        transport=active(status, SOCKET),
        vpn=edge and all(active(status, u) and p in ports for u, p in VPN.items()),
        disk=space(Path("/")),
        family_disk=mounted and space(ROOT),
        backup=active(status, TIMER)
        and any(
            recent_file(p, now, 30 * HOUR, dump=True)
            for p in sorted(BACKUPS.glob("service-*.dump"), reverse=True)
        ),
        restore=active(status, VERIFY_TIMER) and verified_restore(now),
        offsite=active(status, OFFSITE_TIMER)
        and recent_file(OPS / "offsite.json", now, 30 * HOUR),
    )
    return checks, status, cooldown


LABELS = {
    "db": "База данных",
    "lock": "Единственный обработчик Telegram",
    "bot": "Процесс бота",
    "poll": "Получение обновлений Telegram",
    "workers": "Фоновые задачи",
    "panel": "API панели",
    "transport": "Канал Telegram",
    "ledger": "Финансовый реестр и надёжность записи",
    "payments": "Проверка начислений и напоминаний",
    "queue": "Очередь отправки",
    "review": "Есть неподтверждённые отправки, нужна ручная сверка",
    "vpn": "VPN (службы, порты и локальный TLS)",
    "disk": "Свободное место на ВМ",
    "family_disk": "Диск Family",
    "backup": "Локальная копия БД",
    "restore": "Пробное восстановление, временные БД и таймер",
    "offsite": "Внешняя копия и таймер",
}


def repair_plan(state, checks, status, now):
    misses = state["misses"]
    attempts = state.setdefault("attempts", {})
    plan = []

    def propose(unit, key, *, restart=False):
        props = status.get(unit, {})
        if misses.get(key, 0) < 3:
            return
        # Do not race starting, stopping, masked, disabled or missing units.
        if props.get("UnitFileState") != "enabled" and not (
            unit in (SOCKET, BACKUP) and props.get("UnitFileState") == "static"
        ):
            return
        action = "start"
        if props.get("ActiveState") == "active":
            if not restart or unit not in (PANEL, BOT):
                return
            action = "try-restart"
        elif props.get("ActiveState") not in ("failed", "inactive"):
            return
        recent = [t for t in attempts.get(unit, []) if now - t < 6 * HOUR]
        if len(recent) >= 2 or (recent and now - recent[-1] < 900):
            return
        plan.append((action, unit))
        attempts[unit] = recent + [now]

    # Never touch VPN services that are running, even for a failed socket probe.
    for unit in VPN:
        propose(unit, "vpn")
    if not checks["family_disk"] or not checks["disk"]:
        return plan
    if not checks["db"]:
        propose(DB, "db")
        return plan
    propose(PANEL, "panel", restart=True)
    if not checks["transport"]:
        propose(SOCKET, "transport")
    elif not active(status, BOT):
        propose(BOT, "bot")
    elif (
        checks["lock"]
        and misses.get("bot", 0) >= 3
        and not status[BOT].get("transition")
    ):
        propose(BOT, "bot", restart=True)
    elif checks["lock"] and checks["bot"]:
        propose(BOT, "workers", restart=True)
    if not active(status, TIMER):
        propose(TIMER, "backup")
    else:
        propose(BACKUP, "backup")
    return plan


def summarize(checks, issues, boot):
    if issues:
        return "🔴 Сервер требует внимания\nНе пройдены проверки\n" + "\n".join(
            "• " + LABELS[key] for key in sorted(issues)
        )
    lines = ["🟢 Сервер восстановлен" if boot else "🟢 Проверки снова проходят"]
    for name in (
        "vpn",
        "db",
        "poll",
        "workers",
        "panel",
        "ledger",
        "payments",
        "queue",
        "backup",
        "offsite",
        "restore",
    ):
        if checks.get(name) is True:
            lines.append(LABELS[name] + " — проверено")
    if checks.get("payments") is None:
        lines.append("Проверка платежей вне окна рассылки")
    lines.append("Длительность простоя неизвестна")
    return "\n".join(lines)


def decide(state, checks, status, now, boot_id, cooldown, prime=False):
    """Debounce failures, 2 successful recovery samples and one report per boot."""
    initial = "boot" not in state
    if prime or initial or state["boot"] != boot_id:
        previous = state.get("attempts", {})
        state.clear()
        state.update(
            boot=boot_id,
            boot_pending=not (initial or prime),
            misses={},
            attempts=previous,
            issues=[],
            healthy=0,
        )
    state["checks"] = checks
    state["checked"] = now
    if prime:
        return [], None
    for key, ok in checks.items():
        failed = ok is False and not (key == "poll" and cooldown)
        state["misses"][key] = state["misses"].get(key, 0) + 1 if failed else 0
    errors = sorted(k for k, count in state["misses"].items() if count >= 3)
    plan = repair_plan(state, checks, status, now)
    good = all(v is not False for v in checks.values())
    state["healthy"] = state["healthy"] + 1 if good else 0
    if state["healthy"] >= 2 and state.get("retry_key") != "healthy":
        state.update(retry_key="", retries=0)
    if errors and state.get("retry_key") == "healthy":
        state.update(retry_key="", retries=0)
    if errors:
        if not set(errors) - set(state["issues"]):
            return plan, None
        if state["issues"] and now - state.get("sent", 0) < 600:
            return plan, None
    elif state["healthy"] < 2 or not (state["boot_pending"] or state["issues"]):
        return plan, None
    key = ",".join(errors) if errors else "healthy"
    if state.get("retry_key") == key and (
        now < state["retry_at"] or state["retries"] >= 3
    ):
        return plan, None
    return plan, (key, errors, summarize(checks, errors, state["boot_pending"]))


def deliver(state, event, now):
    key, errors, message = event
    # Record first. A crash between submission and acknowledgement must not
    # produce a duplicate. Only a known rejection can reopen this exact event.
    previous = state["issues"], state["boot_pending"], state.get("sent", 0)
    state.update(issues=errors, boot_pending=False, sent=now, delivery="unknown")
    save(state)
    rc, _ = run(["/usr/bin/python3", "-IB", NOTIFY], timeout=19, data=message)
    if rc == 1:
        state["issues"], state["boot_pending"], state["sent"] = previous
        attempt = state.get("retries", 0) + 1 if state.get("retry_key") == key else 1
        state.update(
            delivery="rejected",
            retry_key=key,
            retries=attempt,
            retry_at=now + (60, 300, 900)[min(attempt, 3) - 1],
        )
    else:
        state.update(delivery="sent" if rc == 0 else "unknown", retry_key="", retries=0)
    save(state)


def main():
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--prime", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    if MAINTENANCE.exists():
        print("maintenance")
        return
    if not args.check:
        OPS.mkdir(mode=0o700, exist_ok=True)
        with_lock = (OPS / "monitor.lock").open("a")
        try:
            fcntl.flock(with_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
    state = json_file(STATE) if STATE.exists() else {}
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    now = time.time()
    checks, status, cooldown = observe(state, now)
    print(json.dumps(checks, sort_keys=True), flush=True)
    if args.check:
        return
    if run(["systemctl", "is-system-running"])[1] not in ("running", "degraded"):
        return
    plan, event = decide(state, checks, status, now, boot, cooldown, args.prime)
    if MAINTENANCE.exists():
        return
    save(state)
    for action in ("start", "try-restart"):
        targets = [unit for op, unit in plan if op == action]
        if not targets:
            continue
        if MAINTENANCE.exists():
            return
        rc, _ = run(["systemctl", "--no-block", action, *targets], timeout=2)
        print("repair", action, *targets, rc, flush=True)
    if event and not MAINTENANCE.exists():
        deliver(state, event, now)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001 - never log private paths or output
        print("monitor failed", type(exc).__name__, file=sys.stderr)
        sys.exit(1)
