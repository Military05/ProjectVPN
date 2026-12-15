"""SUB-02. Real PostgreSQL, synthetic settlements and a local panel adapter."""
from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError

from shop_bot.application.job_names import JobName
from shop_bot.apps.api.routes.bot_queries import dashboard_endpoint
from shop_bot.apps.bot.handlers import _home_screen, _my_vpn_screen
from shop_bot.bootstrap import container as bootstrap
from shop_bot.core.config import Settings
from shop_bot.infrastructure.panel.adapter import StubPanelAdapter
from shop_bot.infrastructure.persistence.repositories.subscriptions import ACCESS_BATCH_SIZE
from shop_bot.infrastructure.persistence.sqlalchemy.uow import SqlAlchemyUnitOfWork

pytestmark = [pytest.mark.postgresql, pytest.mark.asyncio]
START = datetime(2027, 1, 1, tzinfo=UTC)
DAY = timedelta(days=1)
TELEGRAM_ID = 700000102


@pytest_asyncio.fixture
async def shop(engine, customer_factory, checkout_factory, test_clock, monkeypatch):
    test_clock.now = START
    monkeypatch.setattr(bootstrap, "utcnow", test_clock)
    queue = AsyncMock()
    services, queries = bootstrap._build_application_services(
        settings=Settings(_env_file=None, app_env="dev", payment_default_provider="dummy",
                          panel_mode="stub", node_agent_runtime_mode="stub"),
        engine=engine, payment_registry=None, panel_adapter=StubPanelAdapter(), job_queue=queue,
    )
    uid = await customer_factory()
    async with SqlAlchemyUnitOfWork(engine) as uow:
        assert await uow.users.claim_telegram_id_contact(uid, TELEGRAM_ID)
        tariff = await uow.admin.create_tariff("30 days", 9900, "RUB", 30, None)
        server = await uow.servers.create_server("test", "example.invalid")
        await uow.servers.create_server_endpoint(
            server_id=server["server_id"], protocol="vless", port=443,
        )

    async def buy():
        paid = await checkout_factory(user_id=uid, tariff_id=tariff["tariff_id"])
        result = await services.process_payment.execute(payment_event_id=paid["payment_event_id"])
        assert result["status"] == "processed"
        return paid

    async def refund(paid):
        async with SqlAlchemyUnitOfWork(engine) as uow:
            refund = await uow.payments.create_payment_event(
                payment_order_id=paid["payment_order_id"], payment_attempt_id=paid["payment_attempt_id"],
                provider="first", provider_payment_id=paid["provider_payment_id"],
                event_type="refund.succeeded", event_key="refund-" + paid["event_key"],
                status="received", payload={}, occurred_at=test_clock(), amount_minor=9900, currency="RUB",
            )
        result = await services.process_payment.execute(payment_event_id=refund["payment_event_id"])
        assert result["status"] == "processed"

    async def dashboard():
        return await dashboard_endpoint(TELEGRAM_ID, SimpleNamespace(queries=queries))

    async def provision(sid):
        plan = await services.provision_vpn.execute(subscription_id=sid)
        result = await services.dispatch_panel_provision_task.execute(panel_task_id=plan["panel_task_id"])
        assert result["status"] == "succeeded"

    return SimpleNamespace(
        user_id=uid, tariff_id=tariff["tariff_id"], queue=queue, services=services, clock=test_clock,
        buy=buy, refund=refund, dashboard=dashboard, provision=provision,
        reconcile=services.reconcile_subscriptions.execute, admin=services.admin.list_subscriptions,
    )


async def test_expiry_waiting_on_renewal_rechecks_access_before_revoking(shop, engine, monkeypatch):
    from shop_bot.infrastructure.persistence.repositories.subscriptions import SubscriptionRepository

    await shop.buy()
    sid = (await shop.dashboard()).subscription.subscription_id
    await shop.provision(sid)
    config = (await shop.dashboard()).vpn_configuration
    shop.clock.advance(days=30)

    locked, proceed, revoke_started = asyncio.Event(), asyncio.Event(), asyncio.Event()
    add = SubscriptionRepository.add_period_entity
    read = SubscriptionRepository.get_entity

    async def hold_payment(repo, period):
        locked.set()
        await proceed.wait()
        return await add(repo, period)

    async def watch_expiration(repo, ident, *, for_update=False):
        if ident == sid and for_update and locked.is_set():
            revoke_started.set()
        return await read(repo, ident, for_update=for_update)

    monkeypatch.setattr(SubscriptionRepository, "add_period_entity", hold_payment)
    monkeypatch.setattr(SubscriptionRepository, "get_entity", watch_expiration)
    async with asyncio.timeout(10), asyncio.TaskGroup() as jobs:
        jobs.create_task(shop.buy())
        await locked.wait()
        revoke = jobs.create_task(shop.services.revoke_vpn.execute(
            vpn_configuration_id=config.vpn_configuration_id,
        ))
        await revoke_started.wait()
        assert not revoke.done()
        proceed.set()

    assert revoke.result()["status"] == "skipped_current_access"
    current = await shop.dashboard()
    assert current.vpn_configuration.client_uuid == config.client_uuid
    assert current.subscription.access_until == shop.clock() + 30 * DAY
    async with engine.connect() as conn:
        assert await conn.scalar(text("SELECT count(*) FROM panel_revoke_tasks")) == 0


async def test_two_orders_show_continuous_expiry_on_both_screens_and_admin(shop):
    await shop.buy()
    shop.clock.advance(days=20)
    await shop.buy()
    dashboard = await shop.dashboard()
    sub = dashboard.subscription
    assert sub.expires_at == START + 30 * DAY
    assert sub.access_until == START + 60 * DAY
    assert sub.access_until - shop.clock() == 40 * DAY and dashboard.next_starts_at is None
    for screen in (_home_screen, _my_vpn_screen):
        assert "02.03.2027" in screen(dashboard)[0]
    row, = await shop.admin()
    assert row["expires_at"] == sub.expires_at and row["access_until"] == sub.access_until
    shop.clock.advance(days=10)
    boundary = (await shop.dashboard()).subscription
    assert boundary.starts_at == sub.expires_at and boundary.expires_at == boundary.access_until == sub.access_until


async def test_refunded_tail_no_longer_postpones_next_renewal(shop, engine):
    await shop.buy()
    shop.clock.advance(days=20)
    renewal = await shop.buy()
    await shop.refund(renewal)
    sub = (await shop.dashboard()).subscription
    assert sub.access_until == START + 30 * DAY
    async with SqlAlchemyUnitOfWork(engine) as uow:
        legacy = await uow.subscriptions.lock_last_period(sub.subscription_id)
        assert legacy["expires_at"] == sub.access_until and legacy["is_paid"]
    await shop.buy()
    renewed = (await shop.dashboard()).subscription
    assert renewed.access_until == START + 60 * DAY
    async with engine.connect() as conn:
        rows = (await conn.execute(text("""
            SELECT starts_at, expires_at, is_paid FROM subscription_periods ORDER BY subscription_period_id
        """))).all()
        assert rows[1] == (START + DAY * 30, START + DAY * 60, False)
        assert rows[2] == (START + DAY * 30, START + DAY * 60, True)


async def test_refund_gap_revokes_current_key_and_reissues_only_at_future_start(shop, engine):
    first = await shop.buy()
    sid = (await shop.dashboard()).subscription.subscription_id
    await shop.provision(sid)
    config = (await shop.dashboard()).vpn_configuration
    shop.clock.advance(days=20)
    await shop.buy()
    await shop.refund(first)
    shop.queue.reset_mock()  # Lost first revoke notification. Reconciliation must recover it.
    for offset in (20, 29):
        shop.clock.now = START + DAY * offset
        gap = await shop.dashboard()
        assert gap.subscription is None and gap.vpn_configuration is None
        assert gap.next_starts_at == START + DAY * 30
        for screen in (_home_screen, _my_vpn_screen):
            message, _ = screen(gap)
            assert "запланирован" in message and "31.01.2027" in message
            assert "VPN активен" not in message and "vless://" not in message
        admin, = await shop.admin()
        assert admin["status"] == "active" and admin["access_status"] == "scheduled"
        assert admin["access_until"] is None and admin["next_starts_at"] == gap.next_starts_at
        result = await shop.reconcile()
        assert result["expired_subscriptions"] == result["subscriptions_to_provision"] == 0
        if offset == 20:
            shop.queue.enqueue.assert_awaited_once_with(
                JobName.REVOKE_VPN_CONFIGURATION, config.vpn_configuration_id, "expiration",
            )
            plan = await shop.services.revoke_vpn.execute(vpn_configuration_id=config.vpn_configuration_id)
            revoke = await shop.services.dispatch_panel_revoke_task.execute(
                panel_revoke_task_id=plan["panel_task_id"],
            )
            assert revoke["status"] == "succeeded"
        else:
            assert result["processed_anomalies"] == 0
    async with SqlAlchemyUnitOfWork(engine) as uow:
        assert await uow.subscriptions.get_current_access_for_user(shop.user_id, shop.clock()) is None
    shop.queue.reset_mock()
    shop.clock.now = START + 30 * DAY
    assert (await shop.reconcile())["subscriptions_to_provision"] == 1
    shop.queue.enqueue.assert_awaited_once_with(JobName.PROVISION_SUBSCRIPTION, sid)
    await shop.provision(sid)
    restored = await shop.dashboard()
    assert restored.subscription.subscription_id == sid and restored.next_starts_at is None
    assert restored.subscription.access_until == START + 60 * DAY
    assert restored.vpn_configuration is not None
    assert (await shop.reconcile())["processed_anomalies"] == 0
    shop.clock.now = START + 60 * DAY
    assert (await shop.reconcile())["expired_subscriptions"] == 1
    assert (await shop.reconcile())["expired_subscriptions"] == 0
    assert (await shop.dashboard()).subscription is None


async def test_long_chain_uses_one_snapshot_and_pages_subscriptions_before_join(
    shop, engine, customer_factory, tmp_path: Path,
):
    await shop.buy()
    sid = (await shop.dashboard()).subscription.subscription_id
    second_user = await customer_factory()
    count = ACCESS_BATCH_SIZE * 8 + 1
    end = START + (30 + count) * DAY
    async with SqlAlchemyUnitOfWork(engine) as uow:
        second = await uow.subscriptions.create_subscription(
            second_user, shop.tariff_id, "active", START + DAY,
        )
        # Different subscription, with enough historical rows to measure selectivity.
        await uow.connection.execute(text("""
            INSERT INTO subscription_periods (subscription_id, starts_at, expires_at, is_paid, created_at)
            SELECT :other, d, d + interval '1 day', true, d
            FROM generate_series(timestamptz '1999-01-01', timestamptz '2026-12-31', interval '1 day') AS d
        """), {"other": second})
        await uow.subscriptions.create_period(second, end, end + DAY, is_paid=True, created_at=START)
        await uow.connection.execute(text("""
            INSERT INTO subscription_periods (subscription_id, starts_at, expires_at, is_paid, created_at)
            SELECT :sid, d, d + interval '1 day', true, d
            FROM generate_series(timestamptz '2027-01-31', CAST(:last AS timestamptz), interval '1 day') AS d
        """), {"sid": sid, "last": end - DAY})
        await uow.subscriptions.create_period(sid, end + DAY, end + 2 * DAY, is_paid=True, created_at=START)
        await uow.connection.execute(text("ANALYZE subscription_periods"))

    calls = []

    def record(conn, cursor, statement, params, context, many):
        if "subscription_page" in statement:
            calls.append((statement, params))

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        async with SqlAlchemyUnitOfWork(engine) as uow:
            window = await uow.subscriptions.get_current_access_for_user(shop.user_id, START)
        assert window["expires_at"] == START + 30 * DAY
        assert window["access_until"] == end and window["next_starts_at"] == end + DAY
        assert len(calls) == 1
        rows = await shop.admin(limit=2)
        assert len(calls) == 2  # one query per page, independent of subscription count
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)
    assert [row["subscription_id"] for row in rows] == [second, sid]
    assert rows[0]["access_status"] == "scheduled" and rows[0]["access_until"] is None
    assert rows[0]["next_starts_at"] == end
    assert rows[1]["access_until"] == end
    assert await shop.admin(limit=1, offset=1) == rows[1:]
    assert await shop.admin(limit=1, offset=2) == []

    # Inspect the exact statements used above with the original bound parameters.
    async with SqlAlchemyUnitOfWork(engine) as uow:
        for index, (query, params) in enumerate(calls):
            explained = await uow.connection.exec_driver_sql(
                "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + query, params,
            )
            plan = explained.scalar_one()[0]
            assert plan["Plan"]["Actual Rows"] == count + 2 + index
            name = ("dashboard", "admin")[index]
            (tmp_path / f"sub02-{name}-plan.json").write_text(json.dumps(plan, indent=2) + "\n")


async def test_gap_between_two_paid_segments_is_not_bridged_by_refunded_month(shop):
    await shop.buy()
    middle = await shop.buy()
    await shop.buy()
    await shop.refund(middle)
    current = await shop.dashboard()
    assert current.subscription.access_until == START + DAY * 30
    assert current.next_starts_at == START + DAY * 60
    for screen in (_home_screen, _my_vpn_screen):
        message, _ = screen(current)
        assert "Оплачено до <b>31.01.2027" in message
        assert "Следующий период с <b>02.03.2027" in message
    shop.clock.advance(days=30)
    assert (await shop.dashboard()).subscription is None
    assert (await shop.reconcile())["processed_anomalies"] == 0
    shop.clock.advance(days=30)
    assert (await shop.dashboard()).subscription.access_until == START + DAY * 90
    assert (await shop.reconcile())["subscriptions_to_provision"] == 1


async def test_last_period_lock_selects_paid_row_and_leaves_refunded_tail_unlocked(shop, engine):
    first = await shop.buy()
    tail = await shop.buy()
    await shop.refund(tail)
    async with SqlAlchemyUnitOfWork(engine) as owner:
        sub = await owner.subscriptions.get_active_entity_for_user(shop.user_id, for_update=True)
        last = await owner.subscriptions.get_last_period_entity(sub.id, for_update=True)
        assert last.payment_order_id == first["payment_order_id"]
        async with engine.begin() as contender:
            query = text("""
                SELECT is_paid FROM subscription_periods WHERE payment_order_id = :id FOR UPDATE NOWAIT
            """)
            assert await contender.scalar(query, {"id": tail["payment_order_id"]}) is False
            with pytest.raises(DBAPIError) as locked:
                await contender.scalar(query, {"id": first["payment_order_id"]})
            assert locked.value.orig.sqlstate == "55P03"


async def test_paused_or_ended_subscription_does_not_expose_a_paid_period(shop, engine):
    await shop.buy()
    for status in ("paused", "cancelled", "ended"):
        async with engine.begin() as conn:
            await conn.execute(text("UPDATE subscriptions SET status = :status"), {"status": status})
        row, = await shop.admin()
        assert row["access_status"] == status and row["access_until"] is None
        dashboard = await shop.dashboard()
        assert dashboard.subscription is dashboard.next_starts_at is dashboard.vpn_configuration is None
        assert (await shop.reconcile())["subscriptions_to_provision"] == 0
