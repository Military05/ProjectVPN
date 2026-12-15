"""Catalogue and invoice snapshots in a disposable PostgreSQL schema."""

import asyncio
from datetime import datetime
from uuid import uuid4

import pytest

from admin.accounts import manage
from test_admin import EMPTY, sign_in

pytest_plugins = ("test_admin",)
pytestmark = pytest.mark.asyncio

BASE = "/api/tariffs"
OFFER = {
    "title": "Семейный",
    "description": "На два устройства.\nПоддержка включена.",
    "duration_months": 6,
    "price_minor": 125099,
    "currency": "RUB",
    "active": True,
}


def new(**overrides):
    return {**OFFER, "service": "claude", "request_id": str(uuid4()), **overrides}


async def test_permissions_and_initial_catalogue(site):
    client, _db, pw = site
    revision = dict(OFFER, version=1)
    assert (await client.get(BASE)).status_code == 401
    assert (await client.post(BASE, json=new())).status_code == 401
    assert (await client.put(BASE + "/1", json=revision)).status_code == 401
    await sign_in(client, pw)
    for headers in ({"X-CSRF-Token": ""}, {"Origin": "https://other.test"}):
        assert (await client.post(BASE, json=new(), headers=headers)).status_code == 403
        assert (
            await client.put(BASE + "/1", json=revision, headers=headers)
        ).status_code == 403
    result = await client.get(BASE)
    assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
    catalogue = result.json()
    assert len(catalogue["items"]) == catalogue["total"] == 5
    assert [
        (item["service"], item["duration_months"]) for item in catalogue["items"]
    ] == [("claude", 1), ("chatgpt", 1), ("vpn", 1), ("vpn", 3), ("vpn", 12)]
    for item in catalogue["items"]:
        assert set(item) == set(OFFER) | {"id", "version", "service", "changed_at"}
        assert item["active"] and item["price_minor"] is None and item["version"] == 1
        assert datetime.fromisoformat(item["changed_at"]).tzinfo


async def test_input_validation(site):
    client, _db, pw = site
    await sign_in(client, pw)
    for key, values in {
        "request_id": ["invalid"],
        "service": ["other"],
        "admin_id": [1],
        "title": ["  ", "x" * 49, "a\nb", "a\tb", "a\u2028b", "a\x7fb"],
        "description": ["x" * 361, "a\0b", "a\x85b", None],
        "duration_months": [0, 121, True, 1.5, "12"],
        "price_minor": [0, -1, 10_000_000_000, 1.5, "123", True],
        "currency": ["BTC", "rub"],
        "active": ["true", 1],
    }.items():
        for invalid in values:
            response = await client.post(BASE, json=new(**{key: invalid}))
            assert response.status_code == 422, (key, invalid, response.text)
    assert (await client.get(BASE)).json()["total"] == 5
    for months, amount in [(1, 1), (120, 9_999_999_999)]:
        data = new(
            title="  " + "🐈" * 48 + " ",
            description="🎈" * 360,
            duration_months=months,
            price_minor=amount,
            currency="USD",
        )
        response = await client.post(BASE, json=data)
        assert response.status_code == 201, response.text
        assert response.json()["title"] == data["title"].strip()
        assert response.json()["price_minor"] == amount
    revision = dict(OFFER, version=1)
    path = BASE + "/1"
    for extra in (
        {"service": "vpn"},
        {"request_id": str(uuid4())},
        {"version": True},
        {"version": 0},
    ):
        assert (await client.put(path, json={**revision, **extra})).status_code == 422
    assert (await client.put(BASE + "/2147483648", json=revision)).status_code == 422
    assert (await client.put(BASE + "/2147483647", json=revision)).status_code == 404


async def test_retries_match_original_fields_and_admin(site):
    client, db, pw = site
    await sign_in(client, pw)
    data = new(price_minor=None, description="")
    replies = await asyncio.gather(*(client.post(BASE, json=data) for _ in range(2)))
    assert all(r.status_code == 201 for r in replies)
    plan = replies[0].json()
    assert plan == replies[1].json()
    assert plan["version"] == 1 and plan["price_minor"] is None
    changed = await client.put(f"{BASE}/{plan['id']}", json=dict(OFFER, version=1))
    assert changed.status_code == 200 and changed.json()["version"] == 2
    retry = await client.post(BASE, json=data)
    assert retry.status_code == 201 and retry.json() == changed.json()
    for key, value in {
        "service": "vpn",
        "title": "Другой",
        "description": OFFER["description"],
        "price_minor": OFFER["price_minor"],
        "duration_months": 12,
        "currency": "EUR",
        "active": False,
    }.items():
        assert (await client.post(BASE, json={**data, key: value})).status_code == 409
    manage(db, "create", "colleague", pw)
    login = await client.post(
        "/api/login", json={"username": "colleague", "password": pw}
    )
    client.headers["X-CSRF-Token"] = login.json()["csrf"]
    assert (await client.post(BASE, json=data)).status_code == 409
    assert (await client.get(BASE)).json()["total"] == 6


async def test_concurrent_edits_append_one_revision(site):
    client, db, pw = site
    await sign_in(client, pw)
    initial = (await client.get(BASE)).json()["items"][0]
    path = f"{BASE}/{initial['id']}"
    edits = await asyncio.gather(
        *(
            client.put(path, json=dict(OFFER, version=1, title=title, active=False))
            for title in ("Первый", "Второй")
        )
    )
    assert sorted(response.status_code for response in edits) == [200, 409]
    updated = next(response.json() for response in edits if response.status_code == 200)
    assert updated["version"] == 2 and not updated["active"]
    assert updated in (await client.get(BASE)).json()["items"]
    assert db.execute(
        """SELECT v.version,v.title,a.username FROM tariff_versions v
        LEFT JOIN admins a ON a.id=v.admin_id WHERE v.tariff_id=%s ORDER BY version""",
        (initial["id"],),
    ).fetchall() == [(1, initial["title"], None), (2, updated["title"], "operator")]


async def test_edit_reads_version_only_after_acquiring_the_checkout_lock(site):
    client, db, pw = site
    await sign_in(client, pw)
    plan = (await client.post(BASE, json=new())).json()
    tariff_id = plan["id"]
    async with asyncio.TaskGroup() as tasks:
        with db.transaction():
            db.execute("SELECT pg_advisory_xact_lock(7419,%s::integer)", (tariff_id,))
            update = tasks.create_task(
                client.put(
                    f"{BASE}/{tariff_id}", json=dict(OFFER, version=1, title="Правка")
                )
            )
            # Wait for the database to confirm contention, independent of HTTP timing.
            async with asyncio.timeout(3):
                while not db.execute(
                    """SELECT 1 FROM pg_locks WHERE locktype='advisory'
                    AND classid=7419 AND objid=%s AND NOT granted
                    AND pg_backend_pid()=ANY(pg_blocking_pids(pid))""",
                    (tariff_id,),
                ).fetchone():
                    assert not update.done()
                    await asyncio.sleep(0.01)
            db.execute(
                """INSERT INTO tariff_versions(tariff_id,version,title,duration_months,admin_id)
                SELECT id,version+1,title,duration_months,admin_id
                FROM current_tariffs WHERE id=%s""",
                (tariff_id,),
            )
    assert update.result().status_code == 409


async def test_bills_keep_ordered_terms_when_tariff_changes(site):
    client, db, pw = site
    await sign_in(client, pw)
    plan = (await client.post(BASE, json=new())).json()
    (order_id,) = db.execute(
        "INSERT INTO orders(client,service) VALUES(111,'claude') RETURNING id"
    ).fetchone()
    db.execute(
        "INSERT INTO order_tariffs(order_id,tariff_id,version) VALUES(%s,%s,1)",
        (order_id, plan["id"]),
    )
    db.execute(
        "INSERT INTO orders(client,service,state) VALUES(111,'chatgpt','fulfilled')"
    )
    manual = await client.post(
        "/api/bills",
        json=dict(EMPTY, request_id=str(uuid4()), user_id=111, service="claude"),
    )
    assert manual.json()["tariff"] is None
    changed = await client.put(
        f"{BASE}/{plan['id']}",
        json=dict(
            OFFER,
            version=1,
            title="Базовый",
            duration_months=2,
            price_minor=None,
            currency="EUR",
            active=False,
        ),
    )
    assert changed.status_code == 200
    invoices = (await client.get("/api/bills?q=Alex")).json()
    assert invoices["total"] == 3
    (invoice,) = (item for item in invoices["items"] if item["order_id"] == order_id)
    snapshot = {
        key: OFFER[key]
        for key in ("title", "duration_months", "price_minor", "currency")
    }
    assert invoice["tariff"] == snapshot
    assert all(
        item["tariff"] is None
        for item in invoices["items"]
        if item["order_id"] != order_id
    )
    edited = await client.put(
        f"/api/bills/{invoice['id']}", json=dict(EMPTY, version=1, due_on="2030-03-05")
    )
    assert edited.json()["tariff"] == snapshot
