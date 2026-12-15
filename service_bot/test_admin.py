"""Full API and Telegram transaction tests on an isolated PostgreSQL schema."""

import asyncio
import os
import secrets
from datetime import date, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
import psycopg
import pytest
import pytest_asyncio
from psycopg import sql
from psycopg.conninfo import make_conninfo

from admin.accounts import manage
from admin.app import create_app
from admin.settings import Settings
from application import Event, dispatch
from migrate import migrate
from storage import database
from test_bot import cfg

pytestmark = pytest.mark.asyncio
ORIGIN = "https://panel.test"
EMPTY = {"due_on": None, "promised_on": None, "paid_on": None}


@pytest_asyncio.fixture
async def site():
    base = os.getenv("TEST_DATABASE_URL")
    if not base:
        pytest.skip("Set TEST_DATABASE_URL to use a test database")
    schema = "panel_" + uuid4().hex
    dsn = make_conninfo(base, options=f"-csearch_path={schema}")
    with psycopg.connect(base, autocommit=True) as db:
        db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            db.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
            migrate(db)
            migrate(db)
            pw = secrets.token_urlsafe(24)
            manage(db, "create", "operator", pw)
            app = create_app(Settings(dsn, ORIGIN, ZoneInfo("Europe/Amsterdam")))
            async with database(dsn) as store:
                await dispatch(
                    store,
                    cfg,
                    Event(
                        122,
                        4444444444,
                        "Анна",
                        4444444444,
                        True,
                        username="Anya",
                        text="/start",
                    ),
                )
                # Existing orders from before the catalog have no tariff revision.
                await store.db.execute(
                    "INSERT INTO orders(client,service) VALUES(4444444444,'vpn')"
                )
                await dispatch(
                    store, cfg, Event(123, 111, "Alex", 111, True, text="/start")
                )
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url=ORIGIN,
                    headers={"Origin": ORIGIN},
                ) as client,
            ):
                yield client, db, pw
        finally:
            db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


async def sign_in(client, pw):
    response = await client.post(
        "/api/login", json={"username": "operator", "password": pw}
    )
    assert response.status_code == 200, response.text
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie and "secure" in cookie
    client.headers["X-CSRF-Token"] = response.json()["csrf"]


async def test_login_and_logout(site):
    client, db, pw = site
    assert (await client.get("/api/users")).status_code == 401
    await sign_in(client, pw)
    result = await client.get("/api/session")
    assert result.json()["username"] == "operator"
    assert result.headers["cache-control"] == "no-store"
    assert (
        await client.post("/api/logout", json={}, headers={"X-CSRF-Token": ""})
    ).status_code == 403
    assert (
        await client.post(
            "/api/logout", json={}, headers={"origin": "https://other.test"}
        )
    ).status_code == 403
    assert (await client.post("/api/logout", json={})).status_code == 204
    assert db.execute("SELECT count(*) FROM admin_sessions").fetchone() == (0,)
    assert (await client.get("/api/session")).status_code == 401


async def test_expiry_and_account_disable(site):
    client, db, pw = site
    await sign_in(client, pw)
    db.execute("UPDATE admin_sessions SET last_seen=now()-interval '31 minutes'")
    assert (await client.get("/api/session")).status_code == 401
    await sign_in(client, pw)
    manage(db, "disable", "operator")
    assert (await client.get("/api/session")).status_code == 401


async def test_order_billing_and_dates(site):
    client, db, pw = site
    await sign_in(client, pw)
    users = (await client.get("/api/users")).json()
    assert users["total"] == 2
    day = date.fromisoformat(users["today"])
    assert (await client.get("/api/users?q=АННА")).json()["total"] == 1
    response = await client.get("/api/bills?q=@anya&service=vpn")
    assert response.status_code == 200, response.text
    bill = response.json()["items"][0]
    assert bill["user"]["id"] == 4444444444 and bill["order_id"] == 1
    assert bill["order_state"] == "requested" and bill["paid_on"] is None
    db.execute("UPDATE orders SET state='fulfilled'")
    change = {
        "due_on": str(day - timedelta(days=1)),
        "promised_on": str(day + timedelta(days=5)),
        "paid_on": None,
        "version": 1,
    }
    result = await client.put("/api/bills/1", json=change)
    assert result.status_code == 200, result.text
    assert result.json()["order_state"] == "fulfilled"
    stats = (await client.get("/api/bills?status=overdue")).json()["stats"]
    assert stats == {"total": 1, "paid": 0, "unpaid": 1, "overdue": 1, "promised": 1}
    result = await client.put(
        "/api/bills/1", json=dict(change, paid_on=str(day), version=2)
    )
    assert result.json()["promised_on"] == change["promised_on"]
    assert (await client.get("/api/bills?status=paid")).json()["total"] == 1
    assert (await client.get("/api/bills?status=unpaid")).json()["total"] == 0
    history = (await client.get("/api/bills/1/history")).json()["items"]
    assert [v["actor"] for v in history] == ["operator", "operator", "Telegram"]


async def test_manual_idempotency_and_conflict(site):
    client, _db, pw = site
    await sign_in(client, pw)
    payload = dict(EMPTY, request_id=str(uuid4()), user_id=111, service="claude")
    results = await asyncio.gather(
        *(client.post("/api/bills", json=payload) for _ in range(2))
    )
    assert all(r.status_code == 201 for r in results), [r.text for r in results]
    assert results[0].json()["id"] == results[1].json()["id"]
    assert (
        await client.post("/api/bills", json=dict(payload, service="vpn"))
    ).status_code == 409
    path = "/api/bills/" + str(results[0].json()["id"])
    edits = await asyncio.gather(
        *(
            client.put(path, json=dict(EMPTY, version=1, due_on=f"2028-04-{n}"))
            for n in (10, 11)
        )
    )
    assert sorted(e.status_code for e in edits) == [200, 409]
    assert len((await client.get(path + "/history")).json()["items"]) == 2
    assert (await client.get("/api/bills?limit=1&page=2")).json()["total"] == 2


async def test_cancelled_and_invalid_dates(site):
    client, db, pw = site
    await sign_in(client, pw)
    for invalid in ("9999-12-31", "2026-02-29", 0):
        response = await client.put(
            "/api/bills/1", json=dict(EMPTY, version=1, paid_on=invalid)
        )
        assert response.status_code == 422
    db.execute("UPDATE orders SET state='cancelled'")
    response = await client.put("/api/bills/1", json=dict(EMPTY, version=1))
    assert response.status_code == 409
    data = (await client.get("/api/bills?status=cancelled")).json()
    assert data["total"] == 1 and data["stats"]["total"] == 0


async def test_login_limit_and_reset(site):
    client, db, pw = site
    await sign_in(client, pw)
    manage(db, "reset", "operator", secrets.token_urlsafe(24))
    assert db.execute("SELECT count(*) FROM admin_sessions").fetchone() == (0,)
    assert (await client.get("/api/session")).status_code == 401
    from admin.auth import digest

    db.execute(
        "INSERT INTO login_windows VALUES(%s,now(),8)", (digest("account:operator"),)
    )
    limited = await client.post(
        "/api/login", json={"username": "operator", "password": pw}
    )
    assert limited.status_code == 429
    assert pw not in limited.text


async def test_local_origin_and_read_permissions(site):
    client, _db, pw = site
    with pytest.raises(ValueError):
        Settings("placeholder", "http://panel.example", ZoneInfo("UTC"))
    for path in ("/api/bills", "/api/bills/1/history", "/api/session", "/api/users"):
        assert (await client.get(path)).status_code == 401
    await sign_in(client, pw)
    invalid = await client.post(
        "/api/bills",
        json=dict(EMPTY, user_id=999, service="vpn", request_id=str(uuid4())),
    )
    assert invalid.status_code == 404
    assert "frame-ancestors 'none'" in invalid.headers["content-security-policy"]
