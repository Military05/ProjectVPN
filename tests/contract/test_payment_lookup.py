from datetime import UTC, datetime, timedelta
from functools import partial
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from shop_bot.core.config import Settings
from shop_bot.domain.payments.models import LookupIssue, PaymentLookupError
from shop_bot.infrastructure.payments import yookassa
from shop_bot.infrastructure.payments.dummy import DummyPaymentAdapter

pytestmark = pytest.mark.asyncio
FIXTURES = Path(__file__).parents[1] / "fixtures/payments/yookassa"


def adapter(monkeypatch, fn):
    factory = partial(httpx.AsyncClient, transport=httpx.MockTransport(fn), trust_env=False)
    monkeypatch.setattr(yookassa, "httpx", SimpleNamespace(
        AsyncClient=factory, HTTPError=httpx.HTTPError, HTTPStatusError=httpx.HTTPStatusError,
    ))
    return yookassa.YooKassaAdapter(Settings(_env_file=None, yookassa_shop_id="test", yookassa_secret_key="fixture"))


async def test_payment_lookup_and_notification_verify_the_same_object_and_omit_private_data(monkeypatch):
    data = json.loads((FIXTURES / "authoritative_succeeded.json").read_text())
    data["description"] = "unneeded"
    data["payment_method"] = {"saved": True, "id": "private"}
    calls = []

    def serve(request):
        assert request.method == "GET" and request.url.path == "/v3/payments/" + data["id"]
        calls.append(request)
        return httpx.Response(200, json=data)

    gateway = adapter(monkeypatch, serve)
    lookup = await gateway.read_payment(data["id"])
    notification = await gateway.verify_and_normalize_webhook(
        raw_body=json.dumps({"event": "payment.succeeded", "object": {"id": data["id"]}}).encode(), headers={},
    )
    assert lookup == notification and len(calls) == 2
    assert lookup.payload == {"object": {"id": data["id"], "status": "succeeded"}}
    assert (lookup.status, lookup.payment_order_id, lookup.reported_provider) == ("paid", 22, "yookassa")
    assert lookup.occurred_at == datetime(2026, 8, 19, 9, 31, 12, 123000, tzinfo=UTC)


async def test_paginated_refunds_are_independent_and_scoped(monkeypatch):
    pages = json.loads((FIXTURES / "refunds.json").read_text())
    start = datetime(2026, 12, 12, tzinfo=UTC)

    def serve(request):
        assert request.method == "GET" and request.url.path == "/v3/refunds"
        query = dict(request.url.params)
        assert query["payment_id"] == "test-payment-1000" and query["status"] == "succeeded"
        assert query["created_at.gte"] == "2026-12-12T00:00:00.000Z"
        assert query["created_at.lt"] == "2026-12-13T00:00:00.000Z"
        assert query["limit"] == "2"
        if "cursor" in query:
            assert query["cursor"] == "page-two"
            return httpx.Response(200, json={"items": []})
        return httpx.Response(200, json=pages)

    gateway = adapter(monkeypatch, serve)
    options = dict(provider_payment_id="test-payment-1000", created_from=start,
                   created_to=start + timedelta(days=1), limit=2)
    result = await gateway.list_refunds(**options)
    assert [(r.provider_refund_id, r.amount_minor, r.currency) for r in result.refunds] == [
        ("test-refund-400", 400, "RUB"), ("test-refund-600", 600, "RUB"),
    ]
    assert result.refunds[1].occurred_at.microsecond == 650000
    following = await gateway.list_refunds(cursor=result.next_cursor, **options)
    assert following.refunds == () and following.next_cursor is None


@pytest.mark.parametrize("code,issue", [
    (404, LookupIssue.NOT_FOUND), (429, LookupIssue.TEMPORARY), (503, LookupIssue.TEMPORARY),
    (401, LookupIssue.UNAVAILABLE), (200, LookupIssue.WRONG_ID),
])
async def test_lookup_distinguishes_errors(monkeypatch, code, issue):
    gateway = adapter(monkeypatch, lambda _: httpx.Response(code, json={"id": "other"}))
    with pytest.raises(PaymentLookupError) as error:
        await gateway.read_payment("payment-1")
    assert error.value.issue == issue


async def test_unsupported_gateway_and_invalid_or_looping_pages(monkeypatch):
    dummy = DummyPaymentAdapter(Settings(_env_file=None))
    for fn in (dummy.read_payment("id"), dummy.list_refunds()):
        with pytest.raises(PaymentLookupError, match="unsupported"):
            await fn
    gateway = adapter(monkeypatch, lambda _: httpx.Response(200, json={"items": [], "next_cursor": "stuck"}))
    with pytest.raises(PaymentLookupError, match="invalid_cursor"):
        await gateway.list_refunds(cursor="stuck")
    page = json.loads((FIXTURES / "refunds.json").read_text())
    gateway = adapter(monkeypatch, lambda _: httpx.Response(200, json=page))
    with pytest.raises(PaymentLookupError, match="wrong_operation"):
        await gateway.list_refunds(provider_payment_id="other-payment")
    page["items"][1]["amount"]["value"] = "0.001"
    with pytest.raises(PaymentLookupError, match="invalid_response"):
        await gateway.list_refunds()


@pytest.mark.parametrize("paid", [None, False, "true", 1])
async def test_successful_payment_must_explicitly_confirm_paid(monkeypatch, paid):
    data = json.loads((FIXTURES / "authoritative_succeeded.json").read_text())
    if paid is None:
        del data["paid"]
    else:
        data["paid"] = paid
    gateway = adapter(monkeypatch, lambda _: httpx.Response(200, json=data))
    with pytest.raises(PaymentLookupError) as error:
        await gateway.read_payment(data["id"])
    assert error.value.issue == LookupIssue.INVALID
