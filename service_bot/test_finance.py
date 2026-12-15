"""Financial reports and the write ledger on the disposable panel schema."""

import asyncio
from datetime import date, timedelta
from uuid import uuid4

import httpx
import pytest

from admin.accounts import manage
from test_admin import EMPTY, ORIGIN, sign_in

pytest_plugins = ("test_admin",)
pytestmark = pytest.mark.asyncio

BASE = "/api/finance/"
BILL = BASE + "bills/1"
EXPENSES = BASE + "expenses"
DAY = "2024-02-29"
PERIOD = {"period": "custom", "start": DAY, "end": DAY}


def operation(kind, amount, version=1, **fields):
    return {
        "kind": kind,
        "version": version,
        "request_id": str(uuid4()),
        "day": DAY,
        "amount_minor": amount,
        "currency": "RUB",
        **fields,
    }


def expense(amount, **fields):
    return {
        "request_id": str(uuid4()),
        "amount_minor": amount,
        "currency": "RUB",
        "day": DAY,
        "service": None,
        "note": "Сервер",
        **fields,
    }


async def report(client, path="summary", **params):
    response = await client.get(BASE + path, params=params)
    assert response.status_code == 200, response.text
    return response.json()


async def record(client, payload, path=BILL):
    response = await client.post(path, json=payload)
    assert response.status_code == 200, response.text
    return response.json()


async def test_authentication_and_input_validation(site):
    client, _db, pw = site
    for path in ("summary", "entries", "debts"):
        assert (await client.get(BASE + path)).status_code == 401
    writes = [
        (BILL, operation("quote", 100)),
        (EXPENSES, expense(1)),
        (EXPENSES + "/1/void", {}),
        (BILL + "/entries/1/void", {"version": 1}),
    ]
    for path, data in writes:
        assert (await client.post(path, json=data)).status_code == 401
    await sign_in(client, pw)
    for path, data in writes:
        for headers in ({"X-CSRF-Token": ""}, {"Origin": "https://other.test"}):
            assert (
                await client.post(path, json=data, headers=headers)
            ).status_code == 403
    for path, data in writes[:2]:
        for key, invalid in {
            "amount_minor": [0, -1, True, 1.5, "23", 10_000_000_000],
            "currency": ["BTC", "usd"],
            "request_id": ["invalid"],
            "admin_id": [1],
            "day": ["1899-12-31", "2025-02-29", "9999-12-31", 0],
            "note": ["x" * 161, "a\0b"],
        }.items():
            for value in invalid:
                result = await client.post(path, json={**data, key: value})
                assert result.status_code == 422, (key, value, result.text)
    for data in (expense(100, note="   "), expense(100, service="other")):
        assert (await client.post(EXPENSES, json=data)).status_code == 422
    for data in (
        operation("payment", 1),
        operation("payment", 1, expected_minor=True),
        operation("quote", 100, version=True),
        operation("quote", 1, expected_minor=100),
    ):
        assert (await client.post(BILL, json=data)).status_code == 422
    for params in (
        {"period": "year"},
        {"period": "custom"},
        {"currency": "BTC"},
        {**PERIOD, "end": "2024-02-28"},
        {**PERIOD, "end": "2025-03-01"},
        {**PERIOD, "start": "9999-12-31", "end": "9999-12-31"},
    ):
        assert (await client.get(BASE + "summary", params=params)).status_code == 422
    assert (await report(client, "entries", **PERIOD))["total"] == 0
    assert (await report(client))["debt"]["unknown"] == 1
    leap_year = await report(
        client, period="custom", start="2024-01-01", end="2024-12-31"
    )
    assert len(leap_year["daily"]) == 366


async def test_partial_payment_debt_and_telegram_status(site):
    client, db, pw = site
    await sign_in(client, pw)
    initial = await report(client, "debts", status="unknown")
    assert initial["total"] == 1 and initial["items"][0]["bill_id"] == 1
    dates = dict(EMPTY, due_on="2024-02-28", promised_on="2040-01-01")
    response = await client.put("/api/bills/1", json=dict(dates, version=1))
    assert response.status_code == 200
    quote = await record(client, operation("quote", 10001, 2))
    assert quote["balance"]["expected_minor"] == 10001
    partial = await record(client, operation("payment", 10000, 3))
    assert partial["paid_on"] is None and partial["version"] == 4
    assert partial["balance"]["remaining_minor"] == 1
    assert (await report(client))["debt"] == {
        "amount": 1,
        "overdue": 1,
        "count": 1,
        "unknown": 0,
        "unrecorded": 0,
    }
    debt = await report(client, "debts", status="overdue")
    assert (
        debt["total"] == 1 and debt["items"][0]["promised_on"] == dates["promised_on"]
    )
    assert (await report(client, "debts", currency="EUR"))["total"] == 0
    assert (await report(client, service="claude"))["debt"]["amount"] == 0
    for invalid in (
        operation("payment", 2, 4),
        operation("refund", 10001, 4),
        operation("refund", 1, 4, day="2024-02-28"),
    ):
        assert (await client.post(BILL, json=invalid)).status_code == 422
    override = await client.put(
        "/api/bills/1", json=dict(dates, version=4, paid_on=DAY)
    )
    assert override.status_code == 409
    settled = await record(client, operation("payment", 1, 4))
    assert settled["paid_on"] == DAY and settled["balance"]["remaining_minor"] == 0
    assert db.execute(
        "SELECT paid_on FROM order_payments WHERE order_id=1"
    ).fetchone() == (date.fromisoformat(DAY),)
    assert (await report(client))["debt"]["count"] == 0
    # Two receipts for one bill count as one sale.
    assert (await report(client, **PERIOD))["totals"]["sales"] == 1
    refunded = await record(client, operation("refund", 123, 5, day="2024-03-01"))
    assert refunded["paid_on"] is None and refunded["balance"]["remaining_minor"] == 123
    assert db.execute(
        "SELECT paid_on FROM order_payments WHERE order_id=1"
    ).fetchone() == (None,)
    assert (await report(client, **PERIOD))["debt"]["amount"] == 123
    entries = await report(client, "entries", bill_id=1, currency="USD")
    assert entries["total"] == 3
    for entry in entries["items"]:
        response = await client.post(f"{EXPENSES}/{entry['id']}/void", json={})
        assert response.status_code == 404
    details = (await client.get("/api/bills/1")).json()
    assert details["balance"] == refunded["balance"] and details["version"] == 6
    listing = (await client.get("/api/bills?status=overdue")).json()
    assert listing["items"][0]["balance"] == refunded["balance"]


async def test_retries_and_admin_concurrency(site):
    client, db, pw = site
    await sign_in(client, pw)
    payload = operation("payment", 200, expected_minor=1000)
    first, retry = await asyncio.gather(*(record(client, payload) for _ in range(2)))
    assert (
        first == retry and first["version"] == 2 and first["balance"]["payments"] == 200
    )
    for change in ({"amount_minor": 201}, {"expected_minor": 2000}, {"note": "Правка"}):
        assert (await client.post(BILL, json={**payload, **change})).status_code == 409

    manage(db, "create", "colleague", pw)
    async with httpx.AsyncClient(
        transport=client._transport, base_url=ORIGIN, headers={"Origin": ORIGIN}
    ) as colleague:
        login = await colleague.post(
            "/api/login", json={"username": "colleague", "password": pw}
        )
        colleague.headers["X-CSRF-Token"] = login.json()["csrf"]
        assert (await colleague.post(BILL, json=payload)).status_code == 409
        edits = await asyncio.gather(
            *(
                actor.post(BILL, json=operation("payment", 100, 2))
                for actor in (client, colleague)
            )
        )
    assert sorted(edit.status_code for edit in edits) == [200, 409]
    current = await record(client, payload)
    assert current["version"] == 3 and current["balance"]["payments"] == 300
    assert (await report(client, "entries", bill_id=1))["total"] == 2


async def test_legacy_paid_order_requires_reconciliation_even_if_cancelled(site):
    client, db, pw = site
    await sign_in(client, pw)
    marked = await client.put("/api/bills/1", json=dict(EMPTY, version=1, paid_on=DAY))
    assert marked.status_code == 200
    db.execute("UPDATE orders SET state='cancelled' WHERE id=1")
    before = await report(client, **PERIOD)
    assert before["debt"]["unrecorded"] == 1 and before["totals"]["payments"] == 0
    assert (await report(client, "debts", status="unrecorded"))["total"] == 1
    for invalid in ({"amount_minor": 1}, {"day": "2024-03-01"}):
        data = operation("payment", 200, 2, expected_minor=200, **invalid)
        assert (await client.post(BILL, json=data)).status_code == 422
    await record(client, operation("payment", 200, 2, expected_minor=200))
    await record(client, operation("refund", 200, 3))
    rejected = await client.post(BILL, json=operation("payment", 1, 4))
    assert rejected.status_code == 409
    summary = await report(client, **PERIOD)
    assert summary["totals"]["payments"] == summary["totals"]["refunds"] == 200
    assert summary["debt"]["count"] == summary["debt"]["unrecorded"] == 0


async def test_tariff_snapshot_survives_repricing(site):
    client, db, pw = site
    await sign_in(client, pw)
    plan = {
        "title": "Семейный",
        "description": "",
        "active": True,
        "duration_months": 2,
        "currency": "EUR",
        "price_minor": 799,
    }
    created = await client.post(
        "/api/tariffs", json=dict(plan, service="claude", request_id=str(uuid4()))
    )
    tariff = created.json()["id"]
    (order,) = db.execute(
        "INSERT INTO orders(client,service) VALUES(111,'claude') RETURNING id"
    ).fetchone()
    db.execute("INSERT INTO order_tariffs VALUES(%s,%s,1)", (order, tariff))
    updated = await client.put(
        f"/api/tariffs/{tariff}",
        json=dict(plan, version=1, currency="USD", price_minor=999),
    )
    assert updated.status_code == 200
    debt = await report(client, "debts", currency="EUR")
    assert debt["total"] == 1 and debt["items"][0]["remaining_minor"] == 799
    path = BASE + "bills/" + str(debt["items"][0]["bill_id"])
    for invalid, status in (
        (operation("payment", 799, currency="USD"), 422),
        (operation("quote", 999, currency="EUR"), 409),
    ):
        assert (await client.post(path, json=invalid)).status_code == status
    await record(client, operation("payment", 799, currency="EUR"), path)
    assert (await report(client, **PERIOD, currency="EUR"))["totals"]["profit"] == 799
    assert (await report(client, **PERIOD, currency="USD"))["totals"]["profit"] == 0
    assert (await report(client, "entries", **PERIOD))["total"] == 0


async def test_expense_retries_and_void_are_auditable(site):
    client, _db, pw = site
    await sign_in(client, pw)
    data = expense(9_999_999_999)
    results = await asyncio.gather(
        *(client.post(EXPENSES, json=data) for _ in range(2))
    )
    assert all(r.status_code == 201 for r in results)
    expense_id = results[0].json()["id"]
    assert expense_id == results[1].json()["id"]
    assert (
        await client.post(EXPENSES, json=dict(data, service="vpn"))
    ).status_code == 409
    assert (await report(client, **PERIOD))["totals"]["profit"] == -9_999_999_999
    for _ in range(2):
        result = await client.post(f"{EXPENSES}/{expense_id}/void", json={})
        assert result.status_code == 200
    assert (await report(client, **PERIOD))["totals"]["expenses"] == 0
    history = await report(client, "entries", **PERIOD)
    assert history["total"] == 1
    entry = history["items"][0]
    assert (
        entry["voided"] and entry["actor"] == "operator" and entry["note"] == "Сервер"
    )


async def test_void_only_latest_movement_restores_payment_state_and_keeps_dates(site):
    client, _db, pw = site
    await sign_in(client, pw)
    await record(client, operation("quote", 100))
    paid = await record(client, operation("payment", 100, 2))
    refund = await record(client, operation("refund", 40, 3, day="2024-03-01"))
    payment_id = paid["balance"]["last_entry_id"]
    refund_id = refund["balance"]["last_entry_id"]
    void_payment = f"{BILL}/entries/{payment_id}/void"
    void_refund = f"{BILL}/entries/{refund_id}/void"
    dates = dict(EMPTY, due_on="2024-03-10", promised_on="2024-03-15", version=4)
    assert (await client.put("/api/bills/1", json=dates)).status_code == 200
    assert (await client.post(void_refund, json={"version": 4})).status_code == 409
    assert (await client.post(void_payment, json={"version": 5})).status_code == 409

    other = await client.post(
        "/api/bills",
        json=dict(EMPTY, request_id=str(uuid4()), user_id=111, service="chatgpt"),
    )
    wrong_bill = f"{BASE}bills/{other.json()['id']}/entries/{refund_id}/void"
    assert (await client.post(wrong_bill, json={"version": 1})).status_code == 404
    cost = await client.post(EXPENSES, json=expense(9, currency="USD"))
    wrong_kind = f"{BILL}/entries/{cost.json()['id']}/void"
    assert (await client.post(wrong_kind, json={"version": 5})).status_code == 404

    restored = await record(client, {"version": 5}, void_refund)
    assert restored["paid_on"] == DAY
    assert restored["balance"] == dict(paid["balance"], entry_count=2)
    assert restored["version"] == 6
    assert await record(client, {"version": 5}, void_refund) == restored
    unpaid = await record(client, {"version": 6}, void_payment)
    assert unpaid["paid_on"] is None and unpaid["balance"]["last_entry_id"] is None
    assert unpaid["balance"]["remaining_minor"] == 100
    for key in ("due_on", "promised_on"):
        assert restored[key] == unpaid[key] == dates[key]
    summary = await report(client, period="custom", start=DAY, end="2024-03-01")
    assert not any(summary["totals"].values())
    assert summary["debt"]["amount"] == 100


async def test_void_reconciliation_restores_legacy_mark_and_original_currency(site):
    client, _db, pw = site
    await sign_in(client, pw)
    marked = await client.put("/api/bills/1", json=dict(EMPTY, version=1, paid_on=DAY))
    assert marked.status_code == 200
    paid = await record(client, operation("payment", 900, 2, expected_minor=900))
    entry_id = paid["balance"]["last_entry_id"]
    undone = await record(client, {"version": 3}, f"{BILL}/entries/{entry_id}/void")
    assert undone["paid_on"] == DAY and undone["balance"]["expected_minor"] is None
    assert (await report(client))["debt"]["unrecorded"] == 1
    await record(client, operation("payment", 75, 4, expected_minor=75, currency="EUR"))
    history = await report(client, "entries", bill_id=1)
    assert [(row["currency"], row["voided"]) for row in history["items"]] == [
        ("EUR", False),
        ("RUB", True),
    ]
    assert (await report(client, **PERIOD))["totals"]["payments"] == 0
    assert (await report(client, **PERIOD, currency="EUR"))["totals"]["payments"] == 75


async def test_summary_periods_service_filters_and_pagination(site):
    client, _db, pw = site
    await sign_in(client, pw)
    today = date.fromisoformat((await report(client))["today"])
    for period, start in (
        ("day", today),
        ("week", today - timedelta(days=6)),
        ("month", today.replace(day=1)),
    ):
        summary = await report(client, period=period)
        assert summary["start"] == str(start) and summary["end"] == str(today)
        assert len(summary["daily"]) == (today - start).days + 1
    await record(client, operation("payment", 1000, expected_minor=1000))
    await record(client, operation("refund", 300, 2, day="2024-03-02"))
    for data in (
        expense(67),
        expense(1, service="vpn"),
        expense(100, service="claude"),
        expense(33, currency="USD"),
    ):
        assert (await client.post(EXPENSES, json=data)).status_code == 201
    period = dict(PERIOD, end="2024-03-02")
    summary = await report(client, **period)
    assert summary["totals"] == {
        "payments": 1000,
        "refunds": 300,
        "expenses": 168,
        "profit": 532,
        "sales": 1,
    }
    assert [row["profit"] for row in summary["daily"]] == [832, 0, -300]
    profits = {row["service"]: row["profit"] for row in summary["by_service"]}
    assert profits == {"vpn": 699, "claude": -100, "chatgpt": 0, None: -67}
    assert (await report(client, **period, service="vpn"))["totals"]["profit"] == 699
    assert (await report(client, **period, currency="USD"))["totals"]["profit"] == -33
    assert (await report(client, **PERIOD))["totals"]["refunds"] == 0
    rows = []
    for page in range(1, 4):
        history = await report(client, "entries", **period, page=page, limit=2)
        assert history["total"] == 5
        rows.extend(history["items"])
    assert len({row["id"] for row in rows}) == 5
    assert rows[0]["kind"] == "refund" and rows[0]["client"]
    assert (await report(client, "entries", **period, kind="expense", service="vpn"))[
        "total"
    ] == 1


async def test_manual_quote_can_change_only_before_receipt(site):
    client, _db, pw = site
    await sign_in(client, pw)
    manual = await client.post(
        "/api/bills",
        json=dict(EMPTY, request_id=str(uuid4()), user_id=111, service="chatgpt"),
    )
    bill_id = manual.json()["id"]
    path = BASE + f"bills/{bill_id}"
    await record(client, operation("quote", 100), path)
    corrected = await record(client, operation("quote", 200, 2, currency="USD"), path)
    assert corrected["balance"]["expected_minor"] == 200
    assert (await report(client, currency="USD"))["debt"]["amount"] == 200
    assert (await report(client))["debt"]["amount"] == 0
    await record(client, operation("payment", 50, 3, currency="USD"), path)
    rejected = await client.post(path, json=operation("quote", 999, 4))
    assert rejected.status_code == 409
    entries = await report(client, "entries", bill_id=bill_id)
    assert entries["total"] == 1 and entries["items"][0]["currency"] == "USD"
    assert (await report(client, currency="USD"))["debt"]["amount"] == 150


async def test_cancellation_committed_while_receipt_waits_on_order_lock(site):
    client, db, pw = site
    await sign_in(client, pw)
    async with asyncio.TaskGroup() as tasks:
        with db.transaction():
            db.execute("UPDATE orders SET state='cancelled' WHERE id=1")
            receipt = tasks.create_task(
                client.post(BILL, json=operation("payment", 1, expected_minor=10))
            )
            # The order trigger holds this key until commit. Observe the waiter
            # so the test cannot pass just because one HTTP request started late.
            async with asyncio.timeout(3):
                while not db.execute(
                    """SELECT 1 FROM pg_locks WHERE locktype='advisory'
                    AND classid=0 AND objid=1 AND NOT granted
                    AND pg_backend_pid()=ANY(pg_blocking_pids(pid))"""
                ).fetchone():
                    assert not receipt.done()
                    await asyncio.sleep(0.01)
    assert receipt.result().status_code == 409
    assert (await report(client, "entries", bill_id=1))["total"] == 0
    bill = (await client.get("/api/bills/1")).json()
    assert bill["version"] == 1 and bill["balance"]["expected_minor"] is None
