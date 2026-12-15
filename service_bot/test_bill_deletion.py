"""Soft deletion across the panel, Telegram payment views and cash reports."""

import asyncio
import json
from datetime import date, timedelta
from uuid import uuid4

import pytest

from test_admin import EMPTY, sign_in
from test_finance import BILL, DAY, PERIOD, operation, record, report

pytest_plugins = ("test_admin",)
pytestmark = pytest.mark.asyncio

BILLS = "/api/bills"
DETAIL = BILLS + "/1"


async def listing(client, status="", **filters):
    result = await client.get(BILLS, params=dict(status=status, **filters))
    assert result.status_code == 200, result.text
    return result.json()


async def change(client, action, version, path=DETAIL):
    response = await client.post(f"{path}/{action}", json={"version": version})
    assert response.status_code == 200, response.text
    bill = response.json()
    assert bill["version"] == version + 1 and bill["deleted"] is (action == "delete")
    return bill


async def test_visibility_auth_input_and_concurrent_revisions(site):
    client, _db, pw = site
    for action in ("delete", "restore"):
        assert (
            await client.post(f"{DETAIL}/{action}", json={"version": 1})
        ).status_code == 401
    await sign_in(client, pw)
    for version, action in enumerate(("delete", "restore"), 1):
        path = f"{DETAIL}/{action}"
        request = {"version": version}
        for headers in ({"X-CSRF-Token": ""}, {"Origin": "https://other.test"}):
            assert (
                await client.post(path, json=request, headers=headers)
            ).status_code == 403
        for invalid in (
            {},
            {"version": True},
            {"version": 0},
            dict(request, admin_id=1),
        ):
            assert (await client.post(path, json=invalid)).status_code == 422
        assert (
            await client.post(f"{BILLS}/999/{action}", json=request)
        ).status_code == 404
        replies = await asyncio.gather(
            *(client.post(path, json=request) for _ in range(2))
        )
        assert sorted(response.status_code for response in replies) == [200, 409]
        assert (await client.post(path, json=request)).status_code == 409
    history = (await client.get(DETAIL + "/history")).json()["items"]
    assert [
        (item["version"], item["visibility_action"], item["actor"]) for item in history
    ] == [(3, "restore", "operator"), (2, "delete", "operator"), (1, None, "Telegram")]


async def test_manual_and_cancelled_can_be_removed_and_restored_independently(site):
    client, db, pw = site
    await sign_in(client, pw)
    db.execute("UPDATE orders SET state='cancelled' WHERE id=1")
    original = db.execute("SELECT * FROM orders").fetchall()
    created = await client.post(
        BILLS,
        json=dict(
            EMPTY, request_id=str(uuid4()), user_id=111, service="claude", paid_on=DAY
        ),
    )
    manual_id = created.json()["id"]
    path = f"{BILLS}/{manual_id}"
    assert (await report(client))["debt"]["unrecorded"] == 1
    await change(client, "delete", 1, path)
    assert (await listing(client, "cancelled"))["total"] == 1
    assert (await report(client))["debt"]["unrecorded"] == 0
    await change(client, "delete", 1)
    assert (await listing(client, "cancelled"))["total"] == 0
    assert (await listing(client))["total"] == 0
    deleted = await listing(client, "deleted")
    assert deleted["total"] == 2 and all(b["deleted"] for b in deleted["items"])
    for query, service, ids in (
        ("@anya", "vpn", [1]),
        ("alex", "claude", [manual_id]),
        ("@anya", "claude", []),
    ):
        matches = await listing(client, "deleted", q=query, service=service)
        assert [bill["id"] for bill in matches["items"]] == ids
    restored = await change(client, "restore", 2, path)
    assert restored["paid_on"] == DAY and restored["order_id"] is None
    assert (await listing(client, "paid"))["total"] == 1
    assert (await listing(client, "deleted"))["total"] == 1
    await change(client, "restore", 2)
    assert (await listing(client, "cancelled"))["total"] == 1
    assert (await listing(client, "deleted"))["total"] == 0
    assert db.execute("SELECT * FROM orders").fetchall() == original


async def test_issued_order_needs_explicit_confirmation_and_restores_its_term(site):
    client, db, pw = site
    await sign_in(client, pw)
    db.execute(
        """INSERT INTO order_tariffs SELECT 1,id,version FROM current_tariffs
        WHERE service='vpn' AND duration_months=1"""
    )
    db.execute(
        "UPDATE orders SET state='fulfilled',resolved_at=now(),resolved_by=111 WHERE id=1"
    )
    original = db.execute(
        "SELECT expires_at,blocks_purchase FROM order_access"
    ).fetchone()
    assert original[0] and original[1]
    request = {"version": 1, "order_state": "fulfilled"}
    for data in (
        request,
        dict(request, order_state="requested", confirm_fulfilled=True),
    ):
        assert (await client.post(DETAIL + "/delete", json=data)).status_code == 409
    approved = await client.post(
        DETAIL + "/delete", json=dict(request, confirm_fulfilled=True)
    )
    assert approved.status_code == 200 and approved.json()["deleted"]
    assert not db.execute("SELECT 1 FROM order_access").fetchone()
    await change(client, "restore", 2)
    assert (
        db.execute("SELECT expires_at,blocks_purchase FROM order_access").fetchone()
        == original
    )


@pytest.mark.parametrize("paid", [35, 100])
async def test_deleted_bill_freezes_writes_and_debt_but_not_cash_history(site, paid):
    client, db, pw = site
    await sign_in(client, pw)
    dates = dict(EMPTY, due_on="2024-02-01", promised_on="2040-01-01")
    assert (await client.put(DETAIL, json=dict(dates, version=1))).status_code == 200
    bill = await record(client, operation("payment", paid, 2, expected_minor=100))
    before = await report(client, **PERIOD)
    assert before["debt"]["amount"] == before["debt"]["overdue"] == 100 - paid
    entries = await report(client, "entries", bill_id=1)
    original = db.execute("SELECT * FROM orders").fetchall()
    deleted = await change(client, "delete", 3)
    assert deleted == dict(bill, version=4, deleted=True)
    details = (await client.get(DETAIL)).json()
    assert details["deleted"] and details["balance"] == bill["balance"]
    assert (await client.put(DETAIL, json=dict(EMPTY, version=4))).status_code == 409
    for kind in ("payment", "refund", "quote"):
        assert (await client.post(BILL, json=operation(kind, 1, 4))).status_code == 409
    void = f"{BILL}/entries/{bill['balance']['last_entry_id']}/void"
    assert (await client.post(void, json={"version": 4})).status_code == 409
    for status in ("", "paid", "unpaid", "promised", "overdue", "cancelled"):
        result = await listing(client, status)
        assert result["total"] == 0 and not any(result["stats"].values())
    summary = await report(client, **PERIOD)
    assert not any(summary["debt"].values())
    assert (
        summary["totals"] == before["totals"] and summary["totals"]["payments"] == paid
    )
    assert (await report(client, "debts"))["total"] == 0
    assert await report(client, "entries", bill_id=1) == entries
    restored = await change(client, "restore", 4)
    assert restored == dict(bill, version=5, deleted=False)
    assert await report(client, **PERIOD) == before
    assert db.execute("SELECT * FROM orders").fetchall() == original
    await record(client, operation("refund", 1, 5))
    assert (await report(client, **PERIOD))["totals"]["refunds"] == 1


async def test_deleted_bill_invalidates_telegram_confirmation_even_after_restore(site):
    client, db, pw = site
    await sign_in(client, pw)
    day = date.fromisoformat((await listing(client))["today"]) + timedelta(days=1)
    customer = 4444444444

    def confirm(version):
        key = f"psave:1:{version}:{day:%Y%m%d}"
        db.execute(
            """INSERT INTO outbox(destination,payload,keyboard,sent_id)
            VALUES(%s,'Подтвердите дату',%s,%s)""",
            (customer, json.dumps([["OK", key]]), version),
        )

    def save(version):
        return db.execute(
            "SELECT promise_payment(%s,1,%s,%s,%s,'Europe/Amsterdam')",
            (customer, version, day, version),
        ).fetchone()[0]

    confirm(1)
    await change(client, "delete", 1)
    assert (
        db.execute("SELECT id FROM customer_payments(%s)", (customer,)).fetchall() == []
    )
    assert db.execute("SELECT order_id FROM order_payments").fetchall() == []
    assert (await report(client))["debt"]["unknown"] == 0
    assert save(1) == "stale"
    # Even a matching keyboard for the hidden revision must not authorize a write.
    confirm(2)
    assert save(2) == "stale"
    await change(client, "restore", 2)
    assert db.execute(
        "SELECT id FROM customer_payments(%s)", (customer,)
    ).fetchall() == [(1,)]
    assert db.execute("SELECT order_id FROM order_payments").fetchall() == [(1,)]
    assert save(1) == "stale"
    confirm(3)
    # A new revision also needs a fresh staff approval for the calendar.
    assert save(3) == "stale"
    assert (await client.get(DETAIL)).json()["promised_on"] is None
