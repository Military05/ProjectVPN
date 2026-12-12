"""Synthetic data builders for tests using an isolated PostgreSQL engine."""
from __future__ import annotations

import os
from collections.abc import AsyncIterator
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from shop_bot.infrastructure.persistence.sqlalchemy.tables import metadata
from shop_bot.infrastructure.persistence.sqlalchemy.uow import SqlAlchemyUnitOfWork


@pytest_asyncio.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    database_url = os.getenv("PROJECTVPN_ACCEPTANCE_TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("set PROJECTVPN_ACCEPTANCE_TEST_DATABASE_URL")
    schema = f"acceptance_{uuid4().hex}"
    db = create_async_engine(database_url, connect_args={"server_settings": {"search_path": schema}})
    try:
        async with db.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            await conn.run_sync(metadata.create_all)
        yield db
    finally:
        async with db.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await db.dispose()


@pytest.fixture
def customer_factory(engine: AsyncEngine):
    async def create(name: str = "Test customer") -> int:
        async with SqlAlchemyUnitOfWork(engine) as uow:
            return await uow.users.create_user(name)

    return create


@pytest.fixture
def checkout_factory(engine: AsyncEngine, customer_factory, test_clock):
    """Create an unpaid order, attempt and received event. Only the handler settles it."""
    async def create(*, user_id: int | None = None, tariff_id: int | None = None, days: int = 30):
        if user_id is None:
            user_id = await customer_factory()
        key = uuid4().hex
        async with SqlAlchemyUnitOfWork(engine) as uow:
            if tariff_id is None:
                tariff_id = await uow.connection.scalar(text(
                    "INSERT INTO tariffs (tariff_name) VALUES (:name) RETURNING tariff_id"
                ), {"name": f"test-{key}"})
            order = await uow.payments.create_order(
                user_id=user_id, tariff_id=tariff_id, provider="first", status="pending",
                amount_minor=9900, currency="RUB", requested_period_days=days,
                idempotency_key=key, metadata={},
            )
            attempt = await uow.payments.create_attempt(
                payment_order_id=order["payment_order_id"], provider="first", provider_payment_id=key,
                status="pending", payment_url="https://pay.example.invalid", payload={},
            )
            return await uow.payments.create_payment_event(
                payment_order_id=order["payment_order_id"], payment_attempt_id=attempt["payment_attempt_id"],
                provider="first", provider_payment_id=key, event_type="payment.paid", event_key=key,
                status="received", payload={}, occurred_at=test_clock(), payment_status="paid",
                amount_minor=9900, currency="RUB",
            )

    return create
