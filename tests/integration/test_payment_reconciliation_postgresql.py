from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest
import pytest_asyncio

from payment_lab import EXTERNAL, PaymentLab
from shop_bot.core.exceptions import ConflictError

pytestmark = [pytest.mark.postgresql, pytest.mark.asyncio]


@pytest_asyncio.fixture
async def lab(engine, test_clock, monkeypatch):
    return await PaymentLab(engine, test_clock, monkeypatch).seed()


async def test_notification_racing_lookup_and_other_delivery_grant_only_once(lab):
    payment = await lab.gateway.read_payment(EXTERNAL)
    first, webhook, other = await asyncio.gather(
        lab.save(payment), lab.notify(), lab.save(replace(payment, event_key="other-delivery")),
    )
    assert first == webhook["payment_event_id"] != other
    await asyncio.gather(lab.process(first), lab.process(first), lab.process(other))
    assert (await lab.notify())["duplicate"] is True
    assert await lab.scalar("SELECT count(*) FROM payment_events") == 2
    assert await lab.scalar("SELECT count(*) FROM webhook_inbox") == 1
    assert await lab.scalar("SELECT count(*) FROM provider_transactions") == 1
    assert await lab.scalar("SELECT count(*) FROM payment_effects") == 1
    assert await lab.scalar("SELECT count(*) FROM subscription_periods WHERE is_paid") == 1
    assert await lab.scalar("SELECT count(*) FROM payment_cases") == 0
    assert "omit me" not in repr(await lab.rows("SELECT headers,payload FROM webhook_inbox"))
    assert "omit me" not in repr(await lab.rows("SELECT payload FROM payment_events"))
    await lab.apply(replace(payment, amount_minor=2000))
    assert await lab.scalar("SELECT kind FROM payment_cases") == "event_conflict"
    assert await lab.scalar("SELECT sum(amount_minor) FROM provider_transactions") == 1000


@pytest.mark.parametrize("early", [True, False])
async def test_two_partial_refunds_concurrent_and_repeated_in_both_orders(lab, early):
    if not early:
        await lab.pay()
    first, second = (await lab.gateway.list_refunds(provider_payment_id=EXTERNAL)).refunds
    await asyncio.gather(lab.apply(first), lab.apply(second), lab.apply(replace(first, event_key="repeat")))
    await lab.apply(first)
    if early:
        assert await lab.scalar("SELECT kind FROM payment_cases WHERE status='open'") == "early_refund"
        with pytest.raises(ConflictError):
            await lab.apps.admin.mark_payment_order_paid(lab.order)
        await lab.pay()
        assert await lab.scalar("SELECT count(*) FROM subscription_periods") == 0
    else:
        assert await lab.scalar("SELECT count(*) FROM subscription_periods") == 1
    assert await lab.scalar("SELECT count(*) FROM subscription_periods WHERE is_paid") == 0
    assert await lab.scalar("SELECT count(*) FROM payment_cases WHERE status<>'closed'") == 0
    assert await lab.scalar("SELECT count(*) FROM provider_transactions") == 3
    assert await lab.scalar("SELECT sum(amount_minor) FROM provider_transactions "
                            "WHERE transaction_type='refund_succeeded'") == 1000
    assert await lab.scalar("SELECT count(*) FROM webhook_inbox") == 0
    assert await lab.scalar("SELECT count(*) FROM payment_effects WHERE kind='refund_succeeded'") == 2


async def test_changed_amount_on_duplicate_refund_and_excess_go_to_operator(lab):
    await lab.pay()
    first, second = (await lab.gateway.list_refunds(provider_payment_id=EXTERNAL)).refunds
    await lab.apply(first)
    await lab.apply(replace(first, amount_minor=600, event_key="conflict"))
    assert await lab.scalar("SELECT count(*) FROM payment_effects") == 2
    await lab.apply(replace(second, amount_minor=700))
    assert await lab.scalar("SELECT is_paid FROM subscription_periods") is True
    assert {row["kind"] for row in await lab.rows("SELECT kind FROM payment_cases")} == {
        "refund_excess", "settlement_mismatch",
    }


async def test_second_payment_and_its_refund_cannot_revoke_original_access(lab):
    await lab.pay()
    await lab.add_attempt("second")
    payment = await lab.gateway.read_payment(EXTERNAL)
    await lab.apply(replace(payment, provider_payment_id="second", event_key="second-payment"))
    first = (await lab.gateway.list_refunds(provider_payment_id=EXTERNAL)).refunds[0]
    await lab.apply(replace(first, provider_payment_id="second", amount_minor=1000))
    assert await lab.scalar("SELECT count(*) FROM subscription_periods WHERE is_paid") == 1
    assert {row["kind"] for row in await lab.rows("SELECT kind FROM payment_cases")} == {
        "extra_payment", "refund_wrong_attempt",
    }


@pytest.mark.parametrize("status", ["paid", "cancelled"])
async def test_wrong_order_amount_currency_and_metadata_never_change_state(lab, status):
    payment = await lab.gateway.read_payment(EXTERNAL)
    bad = replace(payment, payment_order_id=lab.order + 100, status=status,
                  reported_provider="other", currency="EUR", amount_minor=2000)
    assert (await lab.apply(bad))["status"] == "rejected"
    assert (await lab.apply(bad))["status"] == "rejected"
    assert await lab.scalar("SELECT status FROM payment_orders") == "pending"
    assert await lab.scalar("SELECT count(*) FROM subscription_periods") == 0
    assert await lab.scalar("SELECT count(*) FROM payment_effects") == 0
    case, = await lab.rows("SELECT * FROM payment_cases")
    assert set(case["details"]["fields"]) == {"payment_order_id", "amount_minor", "currency", "provider"}
    assert case["assignee"] == "duty" and case["payment_order_id"] == lab.order


async def test_early_webhook_requires_exact_attempt_and_recovers_after_link(engine, test_clock, monkeypatch):
    lab = await PaymentLab(engine, test_clock, monkeypatch).seed(linked=False)
    event = (await lab.notify())["payment_event_id"]
    assert (await lab.process(event))["status"] == "pending"
    assert await lab.scalar("SELECT count(*) FROM subscription_periods") == 0
    async with lab.uow() as uow:
        assert await uow.payments.list_received_payment_event_ids() == []
        attempt = await uow.payments.get_attempt_entity(lab.attempt, for_update=True)
        attempt.provider_payment_id = EXTERNAL
        await uow.payments.save_attempt_entity(attempt)
    async with lab.uow() as uow:
        assert await uow.payments.list_received_payment_event_ids() == [event]
    await asyncio.gather(lab.process(event), lab.process(event))
    assert await lab.scalar("SELECT count(*) FROM subscription_periods WHERE is_paid") == 1
    assert await lab.scalar("SELECT resolution FROM payment_cases") == "attempt_linked"
