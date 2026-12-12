"""Critical sales invariants, with real PostgreSQL locks and a local invoice stub."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import text

from shop_bot.bootstrap import container as bootstrap
from shop_bot.core.config import Settings
from shop_bot.core.exceptions import CapacityUnavailable
from shop_bot.infrastructure.panel.adapter import StubPanelAdapter
from shop_bot.infrastructure.payments.dummy import DummyPaymentAdapter
from shop_bot.infrastructure.persistence.sqlalchemy.uow import SqlAlchemyUnitOfWork

pytestmark = [pytest.mark.postgresql, pytest.mark.asyncio]


@pytest_asyncio.fixture
async def store(engine, monkeypatch, test_clock):
    settings = Settings(_env_file=None, capacity_reservations_enabled=True, capacity_direct_quota=1,
                        capacity_managed_node_ids=[1], vpn_expiry_mode="repair",
                        vpn_expiry_direct=True, vpn_expiry_node_ids=[1])
    monkeypatch.setattr(bootstrap, "utcnow", test_clock)
    adapter = DummyPaymentAdapter(settings)
    adapter.create_payment = AsyncMock(wraps=adapter.create_payment)
    queue = AsyncMock()
    apps, _ = bootstrap._build_application_services(
        settings=settings, engine=engine, payment_registry=SimpleNamespace(get=lambda provider: adapter),
        job_queue=queue, panel_adapter=StubPanelAdapter(),
    )

    async def scalar(sql):
        async with engine.begin() as conn:
            return await conn.scalar(text(sql))

    async with SqlAlchemyUnitOfWork(engine) as uow:
        tariff = await uow.admin.create_tariff("30 days", 1000, "RUB", 30, None)
        for i in [101, 102, 103]:
            user = await uow.users.create_user("test")
            await uow.users.claim_telegram_id_contact(user, i)
        await uow.servers.create_server("Amsterdam", "server.invalid")

    async def buy(i=101, key=None, **options):
        return await apps.create_payment.execute(
            telegram_id=i, tariff_id=options.pop("tariff_id", tariff["tariff_id"]),
            idempotency_key=key or uuid4().hex, **options,
        )

    async def event(order, refund=False):
        async with SqlAlchemyUnitOfWork(engine) as uow:
            oid = order["payment_order_id"]
            attempt = await uow.payments.get_latest_attempt_entity(oid)
            row = await uow.payments.create_payment_event(
                payment_order_id=oid, payment_attempt_id=attempt.id, provider="dummy",
                provider_payment_id=order["provider_payment_id"],
                event_type="refund.succeeded" if refund else "payment.succeeded", event_key=uuid4().hex,
                status="received", payload={"provider_refund_id": uuid4().hex} if refund else {},
                occurred_at=test_clock(), payment_status=None if refund else "paid",
                amount_minor=order["amount_minor"], currency="RUB",
            )
        return await apps.process_payment.execute(payment_event_id=row["payment_event_id"])

    return SimpleNamespace(buy=buy, event=event, apps=apps, adapter=adapter, queue=queue, clock=test_clock,
                           scalar=scalar, uow=lambda: SqlAlchemyUnitOfWork(engine))


async def test_last_seat_two_addresses_one_hold_one_external_call_and_idempotent_retry(store):
    async with store.uow() as uow:
        node = await uow.nodes.create_node(node_key="test", display_name="Test", api_base_url="https://agent.invalid")
        for port in (443, 8443):
            await uow.servers.create_server_endpoint(server_id=1, protocol="vless", port=port, node_id=node["node_id"])
        await uow.connection.execute(text("""
            UPDATE node_status SET health_status='online', active_clients=0, max_clients=1, last_checked_at=:now
        """), {"now":store.clock()})
    results = await asyncio.gather(store.buy(101, "a"), store.buy(102, "b"), return_exceptions=True)
    assert sum(isinstance(x, CapacityUnavailable) for x in results) == 1, results
    winner = next(i for i, value in enumerate(results) if isinstance(value, dict))
    assert await store.buy(101 + winner, ("a", "b")[winner]) == results[winner]
    assert store.adapter.create_payment.await_count == 1
    assert await store.scalar("SELECT count(*) FROM payment_orders") == 1
    assert await store.scalar("SELECT count(*) FROM capacity_reservations WHERE status='held'") == 1
