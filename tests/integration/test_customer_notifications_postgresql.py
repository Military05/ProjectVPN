"""Critical boundaries only. Telegram is never contacted."""
import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text

from payment_lab import EXTERNAL, TELEGRAM, PaymentLab
from shop_bot.application.job_names import JobName
from shop_bot.application.use_cases.notifications import payment_notice
from shop_bot.domain.services.notifications import DeliveryResult


pytestmark = [pytest.mark.postgresql, pytest.mark.asyncio]


async def test_payment_commit_and_lost_delivery_ack_are_fenced(engine, test_clock, monkeypatch):
    lab = await PaymentLab(engine, test_clock, monkeypatch, customer_messages_enabled=True).seed()
    service = lab.apps.notifications
    with pytest.raises(RuntimeError, match="abort"):
        async with service.uow_factory() as uow:
            await payment_notice(uow, await uow.payments.get_order_entity(lab.order), test_clock())
            raise RuntimeError("abort")
    assert await lab.scalar("SELECT count(*) FROM notification_deliveries") == 0
    event = await lab.save(await lab.gateway.read_payment(EXTERNAL))
    await asyncio.gather(lab.process(event), lab.process(event))
    assert await lab.scalar("SELECT count(*) FROM notification_deliveries") == 2
    assert await lab.scalar("SELECT count(*) FROM subscription_periods") == 1
    paid = await lab.scalar("SELECT delivery_id FROM notification_deliveries WHERE kind='paid'")
    lab.queue.reset_mock()
    test_clock.advance(seconds=20)
    lab.queue.enqueue.side_effect = ConnectionError("isolated cache unavailable")
    assert (await service.dispatch())["enqueue_failures"] == 2
    lab.queue.enqueue.side_effect = None
    test_clock.advance(seconds=46)
    assert (await service.dispatch())["queued"] == 2
    for call in lab.queue.enqueue.await_args_list:
        job, ident = call.args
        assert job == JobName.DELIVER_NOTIFICATION and isinstance(ident, int)

    sender = AsyncMock(side_effect=TimeoutError("no response after send"))
    results = await asyncio.gather(service.deliver(paid, sender), service.deliver(paid, sender))
    assert sorted(results) == ["skipped", "uncertain"]
    assert sender.await_count == 1 and sender.await_args.args[0] == TELEGRAM
    assert str(lab.order) in sender.await_args.args[1].body
    assert EXTERNAL not in str(sender.await_args.args[1])
    test_clock.advance(minutes=2)
    assert await service.deliver(paid, sender) == "skipped"
    assert await lab.scalar("SELECT outcome FROM notification_attempts") == "uncertain"
    assert await lab.scalar("SELECT status FROM payment_orders") == "paid"
    first, second = (await lab.gateway.list_refunds(provider_payment_id=EXTERNAL)).refunds
    await lab.apply(first)
    await lab.apply(second)
    refunds = await lab.rows("SELECT delivery_id FROM notification_deliveries WHERE kind='refund' ORDER BY delivery_id")
    sender.side_effect = None
    sender.return_value = DeliveryResult("temporary", "rate_limit", 42)
    assert await service.deliver(refunds[0]["delivery_id"], sender) == "suppressed"
    assert await service.deliver(refunds[1]["delivery_id"], sender) == "pending"
    test_clock.advance(seconds=40)
    assert await service.deliver(refunds[1]["delivery_id"], sender) == "skipped"
    sender.return_value = DeliveryResult("sent", "accepted")
    test_clock.advance(seconds=3)
    assert await service.deliver(refunds[1]["delivery_id"], sender) == "sent"
    assert "10.00 RUB" in sender.await_args.args[1].body
    assert await lab.scalar("SELECT count(*) FROM notification_attempts") == 3
    assert await lab.scalar("SELECT count(*) FROM subscription_periods WHERE is_paid") == 0


async def test_confirmed_access_wins_and_extension_invalidates_old_reminders(engine, test_clock, monkeypatch):
    lab = await PaymentLab(engine, test_clock, monkeypatch, customer_messages_enabled=True).seed()
    service = lab.apps.notifications
    await service.settings(TELEGRAM, {"reminders": True, "timezone": "Europe/Moscow"})
    await lab.pay()
    await service.dispatch()
    sid = await lab.scalar("SELECT subscription_id FROM subscriptions")
    old_end = await lab.scalar("SELECT expires_at FROM subscription_periods")
    async with service.uow_factory() as uow:
        await uow.connection.exec_driver_sql("INSERT INTO servers(server_name,host) VALUES('fixture','fixture.invalid')")
        await uow.connection.exec_driver_sql(
            "INSERT INTO server_endpoints(server_id,protocol,port) VALUES(1,'vless',443)"
        )
        await uow.connection.execute(text("""
            INSERT INTO vpn_configurations(subscription_id,server_endpoint_id,client_uuid,display_name,status)
            VALUES(:sid,1,gen_random_uuid(),'fixture','active')
        """), {"sid": sid})
        state = await uow.expiry.refresh(1, now=test_clock())
        assert await uow.expiry.observe(
            1, vpn_generation=1, server_endpoint_id=1, expiry_revision=state.expiry_revision,
            observed_expires_at=old_end, observed_at=test_clock(),
        )
    test_clock.advance(seconds=12)
    sender = AsyncMock(return_value=DeliveryResult("sent", "accepted"))
    ready = await lab.scalar("SELECT delivery_id FROM notification_deliveries WHERE kind='ready'")
    paid = await lab.scalar("SELECT delivery_id FROM notification_deliveries WHERE kind='paid'")
    assert await service.deliver(paid, sender) == "suppressed"
    assert await service.deliver(ready, sender) == "sent"
    assert sender.await_args.args[1].callback == "ui2:v" and "Europe/Moscow" in sender.await_args.args[1].body
    old = await lab.scalar("SELECT delivery_id FROM notification_deliveries WHERE kind='days1'")
    async with service.uow_factory() as uow:
        await uow.subscriptions.create_period(sid, old_end, old_end + timedelta(days=30),
                                              is_paid=True, created_at=test_clock())
    test_clock.advance(days=29)
    assert await service.deliver(old, sender) == "suppressed"
    await service.dispatch()
    assert await lab.scalar("SELECT count(*) FROM notification_deliveries WHERE target_at=:t AND status='pending'",
                            t=old_end + timedelta(days=30)) == 4
    test_clock.advance(days=30)
    for kind in ("days7", "days3"):
        ident = await lab.scalar("SELECT max(delivery_id) FROM notification_deliveries WHERE kind=:k", k=kind)
        assert await service.deliver(ident, sender) == "suppressed"
    last = await lab.scalar("SELECT max(delivery_id) FROM notification_deliveries WHERE kind='days1'")
    assert await service.deliver(last, sender) == "sent"
    assert sender.await_count == 2
