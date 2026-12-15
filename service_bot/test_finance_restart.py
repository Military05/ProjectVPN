"""Recovery tests. Start only a new socket-only PostgreSQL cluster on this Mac.

No live credentials, Telegram calls, production data or TEST_DATABASE_URL are used.
"""

import asyncio
import json
import os
import pwd
import re
import secrets
import subprocess
import tempfile
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import psycopg
import pytest
from psycopg.rows import dict_row

from admin import finance
from admin.accounts import manage
from admin.app import create_app
from admin.settings import Settings
from cycle_model import advance, period_amounts, upcoming
from migrate import migrate
from storage import database
from telegram_input import handle
from test_admin import ORIGIN, sign_in
from test_bot import cfg, event, prepare_checkout

BIN = (
    Path(__file__).parent
    / ".runtime/node_modules/@embedded-postgres/darwin-x64/native/bin"
)
OWNER, PANEL, BOT = "svc_migrate", "svc_panel", "svc_bot"


class PrivateCluster:
    def __init__(self, tmp):
        self.tmp = tmp
        self.data = tmp / "data"
        self.socket = tmp / "socket"
        self.socket.mkdir(mode=0o700)

    def run(self, tool, *args):
        subprocess.run(
            [BIN / tool, "-D", self.data, *args],
            env={"HOME": str(self.tmp), "PATH": "/usr/bin:/bin"},
            cwd=self.tmp,
            check=True,
            timeout=40,
            capture_output=True,
        )

    def dsn(self, role=OWNER):
        return f"host={self.socket} port=53992 user={role} dbname=postgres connect_timeout=4"

    def start(self):
        self.run("pg_ctl", "start", "-w", "-l", self.tmp / "pg.log")
        with psycopg.connect(self.dsn("fixture")) as db:
            assert db.info.server_version // 10000 == 17
            assert db.execute("SHOW listen_addresses").fetchone() == ("",)
            assert Path(db.execute("SHOW data_directory").fetchone()[0]).samefile(
                self.data
            )
            for key in (
                "fsync",
                "synchronous_commit",
                "full_page_writes",
                "data_checksums",
            ):
                assert db.execute("SHOW " + key).fetchone() == ("on",)

    def stop(self, mode):
        self.run("pg_ctl", "stop", "-m", mode, "-w")


@pytest.fixture
def private_pg():
    if not (BIN / "initdb").is_file() or not os.getuid():
        pytest.skip("Local unprivileged embedded PostgreSQL 17 required")
    user = pwd.getpwuid(os.getuid()).pw_name
    assert re.fullmatch(r"[A-Za-z0-9._-]+", user)
    with tempfile.TemporaryDirectory(prefix="family-pg-", dir="/tmp") as tmp:
        pg = PrivateCluster(Path(tmp))
        pg.run(
            "initdb",
            "-U",
            "fixture",
            "--locale=C",
            "--encoding=UTF8",
            "--auth-local=peer",
            "--auth-host=reject",
            "--data-checksums",
        )
        with (pg.data / "postgresql.conf").open("a") as config:
            config.write(
                f"\nlisten_addresses=''\nport=53992\nunix_socket_directories='{pg.socket}'\n"
                "unix_socket_permissions=0700\nshared_buffers='32MB'\nmax_connections=30\n"
            )
        (pg.data / "pg_hba.conf").write_text("local postgres all peer map=fixture\n")
        (pg.data / "pg_ident.conf").write_text(
            "".join(
                f"fixture {user} {role}\n" for role in ("fixture", OWNER, PANEL, BOT)
            )
        )
        try:
            pg.start()
            with psycopg.connect(pg.dsn("fixture")) as db:
                db.execute(
                    "CREATE ROLE svc_migrate LOGIN; CREATE ROLE svc_panel LOGIN; CREATE ROLE svc_bot LOGIN; ALTER DATABASE postgres OWNER TO svc_migrate"
                )
            with psycopg.connect(pg.dsn(), autocommit=True) as db:
                db.execute("SET search_path TO public, pg_temp")
                migrate(db, grants=True)
            yield pg
        finally:
            if (pg.data / "postmaster.pid").exists():
                pg.stop("fast")


@asynccontextmanager
async def panel(pg, password):
    app = create_app(Settings(pg.dsn(PANEL), ORIGIN, cfg.billing_timezone))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=ORIGIN,
            headers={"Origin": ORIGIN},
        ) as client,
    ):
        await sign_in(client, password)
        yield client


def amount_request(amount, version, today):
    return {
        "request_id": str(uuid4()),
        "kind": "payment",
        "amount_minor": amount,
        "currency": "RUB",
        "version": version,
        "day": str(today),
    }


@pytest.mark.asyncio
async def test_committed_payment_and_update_replay_after_pg_crash(private_pg):
    pg = private_pg
    password = secrets.token_urlsafe(24)
    with psycopg.connect(pg.dsn()) as db:
        manage(db, "create", "operator", password)
    today = datetime.now(cfg.billing_timezone).date()
    due = upcoming(today)
    payload = {
        "request_id": str(uuid4()),
        "customer": 111,
        "service": "claude",
        "start_on": str(due),
        "first_due": str(due),
        "monthly_minor": 10001,
        "payments": [],
    }
    support = event(2001, uid=111, action="support:chatgpt")
    question = event(2002, uid=111, text="Synthetic request")
    async with database(pg.dsn(BOT)) as store:
        await store.lock_poller()
        await handle(store, cfg, support)
        await handle(store, cfg, question)
    first = amount_request(3501, 1, today)
    second = amount_request(6500, 2, today)
    async with panel(pg, password) as client:
        response = await client.post("/api/cycles/confirm", json=payload)
        assert response.status_code == 200, response.text
        bill = response.json()["bill_id"]
        url = f"/api/finance/bills/{bill}"
        assert (await client.post(url, json=first)).status_code == 200

    # Use the actual write handler. Stop the independent database after both
    # the payment and revision are inserted, before the enclosing commit.
    tx = await psycopg.AsyncConnection.connect(pg.dsn(PANEL), row_factory=dict_row)

    @asynccontextmanager
    async def uncommitted():
        yield tx

    req = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                pool=SimpleNamespace(connection=uncommitted),
                settings=SimpleNamespace(timezone=cfg.billing_timezone),
            )
        )
    )
    try:
        pending = await finance.record(
            bill, finance.BillOperation(**second), req, SimpleNamespace(admin_id=1)
        )
        assert pending["balance"]["remaining_minor"] == 0
        pg.stop("immediate")
    finally:
        await tx.close()
    pg.start()
    async with database(pg.dsn(BOT)) as store:
        await store.lock_poller()
        await handle(store, cfg, support)
        await handle(store, cfg, question)
    with psycopg.connect(pg.dsn()) as db:
        assert db.execute("SELECT count(*) FROM messages").fetchone() == (1,)
        assert db.execute("SELECT count(*) FROM tickets").fetchone() == (1,)
        assert db.execute("SELECT count(*) FROM billing_notices").fetchone() == (2,)
        assert db.execute("SELECT count(*) FROM finance_entries").fetchone() == (1,)
        assert db.execute(
            "SELECT version,payments,remaining_minor FROM finance_balances"
        ).fetchone() == (2, 3501, 6500)
    async with panel(pg, password) as client:
        assert (
            await client.post("/api/cycles/confirm", json=payload)
        ).status_code == 409
        assert (await client.post(url, json=first)).status_code == 200
        retries = await asyncio.gather(
            *(client.post(url, json=second) for _ in range(2))
        )
        assert all(r.status_code == 200 and r.json()["version"] == 3 for r in retries)
        assert (
            await client.post(url, json=dict(second, amount_minor=17))
        ).status_code == 409
    with psycopg.connect(pg.dsn()) as db:
        assert db.execute("SELECT count(*) FROM billing_series").fetchone() == (1,)
        assert db.execute("SELECT count(*) FROM billing_notices").fetchone() == (3,)
        assert db.execute(
            "SELECT count(*),sum(amount_minor) FROM finance_entries"
        ).fetchone() == (2, 10001)
        assert db.execute(
            "SELECT version,paid_on,remaining_minor FROM finance_balances"
        ).fetchone() == (3, today, 0)

    # Only the clock source is replaced inside this disposable fixture.
    # The original application code, real server and machine clock are untouched.
    with psycopg.connect(pg.dsn()) as db:
        source = db.execute(
            "SELECT pg_get_functiondef('issue_monthly_bills(text)'::regprocedure)"
        ).fetchone()[0]
        assert source.count("CURRENT_TIMESTAMP") == 1
        virtual_day = advance(due, 3) - timedelta(days=3)
        db.execute(
            source.replace(
                "CURRENT_TIMESTAMP", f"TIMESTAMPTZ '{virtual_day} 11:00:00+00'"
            )
        )

    async def issue():
        async with await psycopg.AsyncConnection.connect(pg.dsn(BOT)) as worker:
            cur = await worker.execute(
                "SELECT issue_monthly_bills(%s)", (cfg.billing_timezone.key,)
            )
            return (await cur.fetchone())[0]

    count = 0
    for _ in range(5):
        count += sum(await asyncio.gather(issue(), issue()))
    assert count == 3
    pg.stop("immediate")
    pg.start()
    assert await issue() == 0
    with psycopg.connect(pg.dsn()) as db:
        assert db.execute(
            "SELECT cycle_on FROM series_bills ORDER BY cycle_on"
        ).fetchall() == [(advance(due, i),) for i in range(4)]
        assert db.execute(
            "SELECT count(*),sum(remaining_minor) FROM finance_balances"
        ).fetchone() == (4, 30003)


def test_integer_proration_half_up_and_calendar():
    from datetime import date

    start = date(2028, 1, 31)
    assert advance(start, 1) == date(2028, 2, 29)
    assert advance(start, 2) == date(2028, 3, 31)
    for rate in (1, 10001, 9999999999):
        # April has 30 days. A half-cent must be rounded up exactly once.
        assert (
            period_amounts(date(2028, 4, 1), date(2028, 4, 16), rate)[-1]
            == (rate + 1) // 2
        )


def ledger_snapshot(pg):
    tables = (
        "orders",
        "cart_items",
        "bills",
        "bill_versions",
        "finance_operations",
        "finance_entries",
        "installment_requests",
        "installment_parts",
        "payment_shifts",
        "outbox",
    )
    with psycopg.connect(pg.dsn()) as db:
        return {
            table: db.execute(f"SELECT * FROM {table} ORDER BY 1,2").fetchall()
            for table in tables
        }


@pytest.mark.asyncio
async def test_checkout_installments_and_deferral_survive_restart(private_pg):
    pg = private_pg
    password = secrets.token_urlsafe(24)
    with psycopg.connect(pg.dsn()) as db:
        manage(db, "create", "operator", password)
    today = datetime.now(cfg.billing_timezone).date()
    later = today + timedelta(days=3)
    replay = []
    async with database(pg.dsn(BOT)) as store:
        for uid, start in [(601, 10), (602, 20)]:
            click = await prepare_checkout(store, "chatgpt", start, uid)
            replay.append(event(start + 3, uid, **click))
            await handle(store, cfg, replay[-1])
    async with panel(pg, password) as client:
        for bill in (1, 2):
            quote = {**amount_request(10101, 1, today), "kind": "quote"}
            response = await client.post(f"/api/finance/bills/{bill}", json=quote)
            assert response.status_code == 200, response.text
        dates = {
            "version": 2,
            "due_on": str(today),
            "promised_on": str(later),
            "paid_on": None,
        }
        assert (await client.put("/api/bills/2", json=dates)).status_code == 200
        proposal = {"version": 3, "chosen": str(later), "extend": False}
        preview = await client.post("/api/shifts/2/preview", json=proposal)
        assert preview.status_code == 200, preview.text
        confirm = {**proposal, "stamp": preview.json()["stamp"]}
        assert (
            await client.post("/api/shifts/2/confirm", json=confirm)
        ).status_code == 200

    async with database(pg.dsn(BOT)) as store:
        await handle(store, cfg, event(30, 601, text="/payments"))
        cur = await store.db.execute(
            """UPDATE outbox SET sent_id=200000+id
               WHERE id=(SELECT max(id) FROM outbox WHERE destination=601)
               RETURNING sent_id,keyboard"""
        )
        message = await cur.fetchone()
        (key,) = [
            key
            for _, key in json.loads(message["keyboard"])
            if key.startswith("isplit:")
        ]
        replay.append(event(31, 601, action=key, ref=message["sent_id"]))
        await handle(store, cfg, replay[-1])

    plan = {
        "version": 2,
        "deny": False,
        "parts": [
            {"day": str(today), "amount": 5051},
            {"day": str(later), "amount": 5050},
        ],
    }
    url = "/api/cycles/installments/1"
    paid = amount_request(5051, 2, today)
    async with panel(pg, password) as client:
        decision = await client.post(url, json=plan)
        assert decision.status_code == 200, decision.text
        assert (await client.post("/api/finance/bills/1", json=paid)).status_code == 200
        # A payment above the remaining debt must not leave a partial entry.
        assert (
            await client.post(
                "/api/finance/bills/1", json=amount_request(5051, 3, today)
            )
        ).status_code == 422
    before = ledger_snapshot(pg)
    assert len(before["orders"]) == len(before["bills"]) == 2
    assert not before["cart_items"]
    assert len(before["finance_entries"]) == len(before["payment_shifts"]) == 1
    assert len(before["finance_operations"]) == 3
    pg.stop("immediate")
    pg.start()
    async with database(pg.dsn(BOT)) as store:
        for update in replay:
            await handle(store, cfg, update)
    async with panel(pg, password) as client:
        assert (await client.post(url, json=plan)).status_code == 409
        assert (
            await client.post("/api/shifts/2/confirm", json=confirm)
        ).status_code == 409
        assert (await client.post("/api/finance/bills/1", json=paid)).status_code == 200
    assert ledger_snapshot(pg) == before
    with psycopg.connect(pg.dsn()) as db:
        assert db.execute(
            "SELECT outstanding FROM installment_balances ORDER BY part"
        ).fetchall() == [(0,), (5050,)]
        assert db.execute(
            "SELECT promised_on FROM bill_versions WHERE bill_id=2 AND version=3"
        ).fetchone() == (later,)
        assert db.execute(
            "SELECT deadline, amount_minor FROM collection_dates ORDER BY bill_id"
        ).fetchall() == [(later, 5050), (later, 10101)]
