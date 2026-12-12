from __future__ import annotations

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio

from payment_lab import PaymentLab
from shop_bot.apps.api.main import create_app

pytestmark = [pytest.mark.postgresql, pytest.mark.asyncio]


@pytest_asyncio.fixture
async def session(engine, test_clock, monkeypatch):
    lab = await PaymentLab(engine, test_clock, monkeypatch, payment_refund_scan_enabled=True).seed()
    await lab.pay()
    lab.queue.reset_mock()
    lab.requests.clear()
    app = create_app(lab.settings)
    app.state.container = SimpleNamespace(applications=lab.apps)
    request_id = str(uuid4())
    lab.register_url = f"/admin/payment-orders/{lab.order}/refund-requests"
    lab.check_url = f"/admin/refund-requests/{request_id}/check"
    lab.payload = {"request_id": request_id, "operator": "duty1", "amount_minor": 400, "reason": "customer request"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
        headers={"X-Admin-Token": lab.settings.admin_api_token},
    ) as api:
        yield lab, api


async def test_staff_request_is_not_a_refund_and_only_the_same_request_can_be_checked(session):
    lab, api = session
    assert (await api.post(lab.register_url, json=lab.payload, headers={"X-Admin-Token": ""})).status_code == 401
    first, duplicate = await asyncio.gather(*(api.post(lab.register_url, json=lab.payload) for _ in range(2)))
    assert first.status_code == duplicate.status_code == 200 and first.json() == duplicate.json()
    assert first.json()["status"] == "waiting"
    assert (await api.post(lab.register_url, json={**lab.payload, "request_id": str(uuid4())})).status_code == 409
    assert (await api.post(lab.register_url, json={**lab.payload, "amount_minor": 401})).status_code == 409
    assert await lab.scalar("SELECT count(*) FROM payment_effects") == 1
    assert await lab.scalar("SELECT count(*) FROM payment_refund_requests") == 1
    assert not lab.requests and not lab.queue.enqueue.await_count
    item = lab.refunds["items"][0]
    params = {"provider_refund_id": item["id"], "operator": "reviewer"}
    states = iter(["pending", "succeeded"])

    async def lookup(request):
        assert request.method == "GET" and request.url.path == "/v3/refunds/" + item["id"]
        return httpx.Response(200, json={**item, "status": next(states)})

    lab.handler = lookup
    assert (await api.post(lab.check_url, json=params)).json()["status"] == "waiting"
    assert (await api.post(lab.check_url, json={**params, "provider_refund_id": "different"})).status_code == 409
    assert (await api.post(lab.check_url, json=params)).json()["status"] == "waiting"
    assert await lab.scalar("SELECT count(*) FROM payment_effects") == 1
    lab.queue.enqueue.assert_awaited_once()
    await lab.process(lab.queue.enqueue.await_args.args[1])
    confirmed = (await api.post(lab.check_url, json=params)).json()
    assert confirmed["status"] == "confirmed" and confirmed["payment_event_id"]
    assert len(lab.requests) == 2
    assert await lab.scalar("SELECT count(*) FROM payment_cases WHERE status<>'closed'") == 0
    assert await lab.scalar("SELECT count(*) FROM payment_effects") == 2
    assert await lab.scalar("SELECT count(*) FROM audit_events WHERE event_name='refund_request_checked'") == 2
    assert (await api.post(lab.register_url, json={
        **lab.payload, "request_id": str(uuid4()), "amount_minor": 601,
    })).status_code == 409


async def test_unknown_wrong_and_cancelled_refund_leave_access_intact(session):
    lab, api = session
    item = lab.refunds["items"][0]
    assert (await api.post(lab.register_url, json={**lab.payload, "provider_refund_id": item["id"]})).is_success
    responses = iter([
        httpx.Response(404), httpx.Response(200, json={**item, "payment_id": "other"}),
        httpx.Response(200, json={**item, "amount": {"value": "3.00", "currency": "RUB"}}),
        httpx.Response(200, json={**item, "status": "canceled"}),
    ])

    async def lookup(request):
        assert request.method == "GET"
        return next(responses)

    lab.handler = lookup
    for issue in ("not_found", "wrong_operation", "wrong_amount"):
        row = (await api.post(lab.check_url, json={"operator": "reviewer"})).json()
        assert row["status"] == "waiting" and row["last_issue"] == issue
    assert (await api.post(lab.check_url, json={"operator": "reviewer"})).json()["status"] == "cancelled"
    assert await lab.scalar("SELECT is_paid FROM subscription_periods")
    assert await lab.scalar("SELECT count(*) FROM payment_effects") == 1
    assert await lab.scalar("SELECT count(*) FROM payment_cases WHERE status <> 'closed'") == 0
    assert (await api.post(lab.register_url, json={**lab.payload, "request_id": str(uuid4())})).is_success
    lab.queue.enqueue.assert_not_awaited()


async def test_refund_scan_matches_only_exact_registered_external_operation(session):
    lab, api = session
    item = lab.refunds["items"][0]
    await api.post(lab.register_url, json={**lab.payload, "provider_refund_id": item["id"]})
    refunds = (await lab.gateway.list_refunds()).refunds
    await lab.apply(refunds[1])
    assert await lab.scalar("SELECT status FROM payment_refund_requests") == "waiting"
    await lab.apply(refunds[0])
    assert await lab.scalar("SELECT status FROM payment_refund_requests") == "confirmed"
    assert await lab.scalar("SELECT is_paid FROM subscription_periods") is False
    assert await lab.scalar("SELECT count(*) FROM payment_cases WHERE status <> 'closed'") == 0
