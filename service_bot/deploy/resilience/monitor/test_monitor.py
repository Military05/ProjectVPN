"""Local fakes except one isolated-schema integration test. Never call host services."""

import asyncio
import json
import os
import time
from pathlib import Path

import pytest

from deploy.resilience.monitor import monitor as m

NOW = 1797163200


@pytest.fixture(autouse=True)
def local(monkeypatch, tmp_path):
    def forbidden(*_args, **_kwargs):
        pytest.fail("No real subprocesses in host-monitor tests")

    monkeypatch.setattr(m, "run", forbidden)
    for key, value in {
        "STATE": tmp_path / "monitor.json",
        "OPS": tmp_path,
        "ROOT": tmp_path,
        "MAINTENANCE": tmp_path / "maintenance",
        "HEARTBEAT": tmp_path / "bot.json",
        "BACKUPS": tmp_path,
    }.items():
        monkeypatch.setattr(m, key, value)


def units():
    return {
        key: {"MainPID": "100", "ActiveState": "active", "UnitFileState": "enabled"}
        for key in [
            m.BOT,
            m.DB,
            m.PANEL,
            m.SOCKET,
            m.TIMER,
            m.VERIFY_TIMER,
            m.OFFSITE_TIMER,
            *m.VPN,
        ]
    }


def heartbeat():
    return {
        "pid": 100,
        "state": "running",
        "timestamp": NOW,
        "poll": NOW,
        "payments_ok": NOW,
        "workers": dict.fromkeys(m.WORKERS, NOW),
    }


def health():
    return dict.fromkeys(m.LABELS, True)


def test_query():
    from storage import database, queue
    from test_bot import bot_test_database

    async def check():
        async with bot_test_database() as dsn, database(dsn) as store:

            async def snapshot():
                sql = m.SQL.replace("a.usename='svc_bot'", "a.usename=current_user")
                cursor = await store.db.execute(sql)
                return (await cursor.fetchone())["json_build_object"]

            assert (await snapshot())["locks"] == 0
            await store.lock_poller()
            before = await snapshot()
            assert before["locks"] == 1 and before["ledger"]
            assert before["uncertain"] == 0 and before["head"] is None
            assert isinstance(before["durable"], bool)
            await queue(store.db, 123456, "offline test")
            pending = await snapshot()
            assert pending["head"] and not pending["stale_news"]
            assert "offline test" not in json.dumps(pending)
            await store.db.execute("UPDATE outbox SET failed='ReminderUnconfirmed'")
            uncertain = await snapshot()
            assert uncertain["head"] is None and uncertain["uncertain"] == 1

    asyncio.run(check())


def test_read_only_psql(monkeypatch):
    def fake(cmd, **kw):
        assert "default_transaction_read_only=on" in " ".join(cmd)
        assert cmd[-1] == m.SQL and kw["timeout"] <= 7
        return 0, '{"locks":1}'

    monkeypatch.setattr(m, "run", fake)
    assert m.postgres() == {"locks": 1}


def test_heartbeat():
    status, hb = units(), heartbeat()
    assert all(m.bot_checks(status, hb, NOW, True)[0].values())
    assert m.bot_checks(status, hb, NOW, False)[0]["payments"] is None
    hb.update(poll=NOW - 200, telegram_retry_until=NOW + 100)
    hb["workers"]["cleanup"] = NOW - 181
    checks, cooldown = m.bot_checks(status, hb, NOW, True)
    assert cooldown and not checks["poll"] and not checks["workers"]
    hb.update(worker_retry_until={"cleanup": NOW + 1}, update=NOW)
    assert all(m.bot_checks(status, hb, NOW, True)[0].values())
    hb["payments_ok"] = 0
    assert not m.bot_checks(status, hb, NOW, True)[0]["payments"]
    for field, value in [
        ("pid", 200),
        ("state", "retry"),
        ("timestamp", NOW - 26),
        ("workers", []),
    ]:
        assert not m.bot_checks(status, dict(hb, **{field: value}), NOW, True)[0]["bot"]


def test_probes(monkeypatch):
    def fake(cmd, **_kw):
        if cmd[0] == "ss":
            return (
                0,
                "LISTEN 0 100 *:443 *:*\nLISTEN 0 100 [::]:24443 [::]:*\nLISTEN 0 80 0.0.0.0:9443 *:*",
            )
        assert cmd[0] == "curl" and "-k" not in cmd and "--noproxy" in cmd
        if cmd[-1].endswith("/api/healthz"):
            return 0, '{"ok":true}'
        assert "--connect-to" in cmd and cmd[cmd.index("--connect-to") + 1].endswith(
            ":127.0.0.1:9443"
        )
        return 0, "404"

    monkeypatch.setattr(m, "run", fake)
    assert m.http_checks() == (True, True)
    assert m.vpn_listeners() == {443, 24443, 9443}
    monkeypatch.setattr(m, "run", lambda *_: (0, "unexpected"))
    assert m.http_checks() == (False, False)


def test_backup_age(tmp_path):
    backup = tmp_path / "service-test.dump"
    backup.write_bytes(b"not PG")
    now = time.time()
    assert not m.recent_file(backup, now, 30 * m.HOUR, dump=True)
    backup.write_bytes(b"PGDMP...")
    assert m.recent_file(backup, now, 30 * m.HOUR, dump=True)
    assert not m.recent_file(backup, now + 31 * m.HOUR, 30 * m.HOUR, dump=True)
    target = tmp_path / "target"
    target.symlink_to(backup)
    assert not m.recent_file(target, now, 30 * m.HOUR, dump=True)
    with pytest.raises(OSError):
        m.json_file(target)


def test_verified_restore(tmp_path):
    marker = tmp_path / "verified.json"
    marker.write_text('{"orphan_count": 1}')
    now = time.time()
    assert not m.verified_restore(now)
    marker.write_text('{"orphan_count": 0}')
    assert m.verified_restore(now)
    assert not m.verified_restore(now + 9 * 24 * m.HOUR + 1)


def test_queue_stuck(monkeypatch):
    db = {"head": "a", "locks": 1, "uncertain": 0, "ledger": True, "durable": True}
    monkeypatch.setattr(m, "units", units)
    monkeypatch.setattr(m, "postgres", lambda: db)
    monkeypatch.setattr(m.os.path, "ismount", lambda _: True)
    monkeypatch.setattr(m, "space", lambda _: True)
    monkeypatch.setattr(m, "http_checks", lambda: (True, True))
    monkeypatch.setattr(m, "vpn_listeners", lambda: set(m.VPN.values()))
    monkeypatch.setattr(m, "recent_file", lambda *_a, **_k: True)
    m.HEARTBEAT.write_text(json.dumps(heartbeat()))
    (m.OPS / "verified.json").write_text('{"orphan_count": 0}')
    (m.BACKUPS / "service-test.dump").touch()
    state = {}
    assert all(v is not False for v in m.observe(state, NOW)[0].values())
    assert m.observe(state, NOW + 599)[0]["queue"]
    assert not m.observe(state, NOW + 600)[0]["queue"]
    db["head"] = "b"
    assert m.observe(state, NOW + 601)[0]["queue"]
    db.update(uncertain=1, locks=0)
    checks = m.observe(state, NOW + 602)[0]
    assert not checks["review"] and not checks["lock"]


def test_repair_bounded_and_specific():
    status = units()
    failed = next(iter(m.VPN))
    status[failed]["ActiveState"] = "failed"
    checks = dict(health(), vpn=False, panel=False)
    state = {}

    def plan(t):
        return m.decide(state, checks, status, NOW + t, "boot", False)[0]

    assert not plan(0)
    assert not plan(60)
    assert set(plan(120)) == {("start", failed), ("try-restart", m.PANEL)}
    assert not plan(1019)
    assert len(plan(1020)) == 2
    assert not plan(2000)
    status[failed]["ActiveState"] = "active"
    assert plan(22000) == [("try-restart", m.PANEL)]
    checks.update(db=False)
    assert not any(plan(23000 + 60 * i) for i in range(3))
    status[m.DB]["ActiveState"] = "failed"
    assert plan(24000) == [("start", m.DB)]


def test_telegram_outage_not_restarted():
    status = units()
    checks = dict(health(), poll=False)
    state = {}
    for n in range(4):
        assert m.decide(state, checks, status, NOW + n * 60, "boot", True) == ([], None)
    for n in range(4, 7):
        plan, event = m.decide(state, checks, status, NOW + n * 60, "boot", False)
        assert not plan
    assert event[1] == ["poll"]
    checks["workers"] = False
    for n in range(7, 10):
        plan, _ = m.decide(state, checks, status, NOW + n * 60, "boot", False)
    assert plan == [("try-restart", m.BOT)]


def test_prime_boot_alert_recovery(monkeypatch):
    status = units()
    checks = dict(health(), payments=None)
    state = {}
    delivered = []

    def notify(cmd, *, timeout, data):
        assert cmd[-1] == m.NOTIFY and timeout < 20
        assert m.json_file(m.STATE)["delivery"] == "unknown"
        delivered.append(data)
        return 0, ""

    monkeypatch.setattr(m, "run", notify)

    def once(n, boot="new", prime=False):
        _, ev = m.decide(state, checks, status, NOW + 60 * n, boot, False, prime)
        if ev:
            m.deliver(state, ev, NOW + 60 * n)

    once(0, "first", True)
    once(1, "first")
    once(2, "first")
    once(3)
    assert not delivered
    once(4)
    once(5)
    assert len(delivered) == 1 and "Сервер восстановлен" in delivered[0]
    assert "неизвестна" in delivered[0] and "вне окна" in delivered[0]
    assert m.LABELS["review"] not in delivered[0]
    checks["vpn"] = False
    for i in range(6, 13):
        once(i)
    assert len(delivered) == 2 and "VPN" in delivered[-1]
    checks["vpn"] = True
    once(13)
    assert len(delivered) == 2
    once(14)
    once(15)
    assert len(delivered) == 3 and "снова проходят" in delivered[-1]


@pytest.mark.parametrize("rc,calls", [(2, 1), (-1, 1), (1, 3)])
def test_ambiguous_never_retried(monkeypatch, rc, calls):
    seen = []

    def reject(*_a, **_kw):
        seen.append(rc)
        return rc, ""

    monkeypatch.setattr(m, "run", reject)
    state = {}
    for i in range(25):
        now = NOW + 60 * i
        _, event = m.decide(
            state, dict(health(), restore=False), units(), now, "boot", False
        )
        if event:
            m.deliver(state, event, now)
            state = m.json_file(m.STATE)
    assert len(seen) == calls


def test_maintenance_and_read_only(monkeypatch):
    monkeypatch.setattr(m.sys, "argv", ["monitor"])
    original = os.umask(0o077)
    try:
        m.MAINTENANCE.touch()
        m.main()
        m.MAINTENANCE.unlink()
        monkeypatch.setattr(m.sys, "argv", ["monitor", "--check"])
        monkeypatch.setattr(Path, "read_text", lambda _: "id")
        monkeypatch.setattr(m, "observe", lambda *_: (health(), units(), False))
        m.main()
        assert not m.STATE.exists() and not (m.OPS / "monitor.lock").exists()
    finally:
        os.umask(original)
