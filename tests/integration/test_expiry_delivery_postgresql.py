"""Real payment, ARQ handlers, PostgreSQL and agent. Simulate only Redis delivery and XUI."""
from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import text

from shop_bot.application.job_names import JobName
from shop_bot.apps.api.routes.bot_queries import dashboard_endpoint
from shop_bot.apps.bot.handlers import _home_screen, _my_vpn_screen
from shop_bot.apps.node_agent import main as agent
from shop_bot.apps.worker.main import WorkerSettings, run_startup_recovery
from shop_bot.bootstrap import container as bootstrap
from shop_bot.core.config import Settings
from shop_bot.infrastructure import xui
from shop_bot.infrastructure.nodes import client as node_client
from shop_bot.infrastructure.panel.adapter import XuiPanelAdapter
from shop_bot.infrastructure.persistence.sqlalchemy.uow import SqlAlchemyUnitOfWork
from expiry_lab import PanelModel, TELEGRAM_ID, _local_http, _seed

pytestmark = [pytest.mark.postgresql, pytest.mark.asyncio]
START = datetime(2027, 1, 1, 0, 0, 0, 123987, tzinfo=UTC)
MONTH = timedelta(days=30)


class Queue:
    def __init__(self):
        self.items = []
        self.offline = False

    async def enqueue(self, name, *args):
        if self.offline:
            raise ConnectionError("simulated broker outage")
        self.items.append((name, args))

    async def drain(self, container):
        handlers = {item.name: item.coroutine for item in WorkerSettings.functions if hasattr(item, "coroutine")}
        count = 0
        while self.items:
            count += 1
            assert count < 35
            name, args = self.items.pop(0)
            response = await handlers[name]({"container": container}, *args)
            assert response["status"] not in ("failed", "missing", "credential_missing"), (name, response)


@pytest_asyncio.fixture
async def issued(request, engine, customer_factory, checkout_factory, test_clock, tmp_path, monkeypatch):
    via_agent = getattr(request, "param", False)
    test_clock.now = START
    settings = Settings(
        _env_file=None, app_env="dev", panel_mode="xui", node_agent_runtime_mode="xui",
        node_agent_inbound_id="1", node_agent_public_host="example.invalid", node_agent_shared_secret=uuid4().hex,
        node_agent_idempotency_db_path=str(tmp_path / "expiry.db"), xui_base_url="https://panel.invalid",
        xui_username="test", xui_password=uuid4().hex, xui_inbound_id=1,
        vpn_expiry_mode="repair", vpn_expiry_direct=not via_agent, vpn_expiry_node_ids=[1] if via_agent else [],
        bot_support_username="fixture_support",
    )
    panel = PanelModel(test_clock, False)
    _local_http(xui, httpx.MockTransport(panel.handle), monkeypatch)
    monkeypatch.setattr(bootstrap, "utcnow", test_clock)
    user_id = await customer_factory()
    tariff_id = await _seed(engine, settings, via_agent, user_id)
    queue = Queue()
    services, queries = bootstrap._build_application_services(
        settings=settings, engine=engine, payment_registry=None,
        panel_adapter=XuiPanelAdapter(settings), job_queue=queue,
    )
    container = SimpleNamespace(
        engine=engine, uow=lambda: SqlAlchemyUnitOfWork(engine), applications=services,
        queries=queries, job_queue=queue, settings=settings,
    )

    async def dashboard():
        return await dashboard_endpoint(TELEGRAM_ID, container)

    async def buy(*, manual=False, user=user_id):
        paid = await checkout_factory(user_id=user, tariff_id=tariff_id)
        if manual:
            result = await services.admin.mark_payment_order_paid(paid["payment_order_id"])
            assert result["status"] == "paid"
        else:
            result = await services.process_payment.execute(payment_event_id=paid["payment_event_id"])
            assert result["status"] == "processed"
        return paid

    async def refund(paid, amount=9900):
        async with container.uow() as uow:
            event = await uow.payments.create_payment_event(
                payment_order_id=paid["payment_order_id"], payment_attempt_id=paid["payment_attempt_id"],
                provider="first", provider_payment_id=paid["provider_payment_id"],
                event_type="refund.succeeded", event_key="refund-" + uuid4().hex,
                status="received", payload={}, occurred_at=test_clock(), amount_minor=amount, currency="RUB",
            )
        assert (await services.process_payment.execute(payment_event_id=event["payment_event_id"]))["status"] == "processed"

    async def drain():
        await queue.drain(container)

    async def state():
        async with container.uow() as uow:
            return await uow.expiry.get_state(1)

    async def due():
        async with container.uow() as uow:
            return await uow.expiry.list_due_task_ids(test_clock())

    async with AsyncExitStack() as stack:
        if via_agent:
            monkeypatch.setattr(agent, "get_settings", lambda: settings)
            for name in ("configure_logging", "setup_tracing", "setup_sentry", "instrument_fastapi"):
                monkeypatch.setattr(agent, name, lambda *args, **kwargs: None)
            app = agent.create_app()
            await stack.enter_async_context(app.router.lifespan_context(app))
            _local_http(node_client, httpx.ASGITransport(app=app), monkeypatch)
            assert (await services.sync_node_status.execute(node_id=1))["synced"] == 1
        first = await buy()
        await drain()
        assert (await state()).status == "confirmed"
        assert (await state()).desired_expires_at == START + MONTH
        assert (await state()).observed_expires_at == (START + MONTH).replace(microsecond=123000)
        assert [row["action"] for row in panel.writes] == ["create"]
        test_clock.advance(seconds=1)
        yield SimpleNamespace(
            panel=panel, services=services, queue=queue, clock=test_clock, first=first,
            via_agent=via_agent, container=container, buy=buy, refund=refund, state=state,
            drain=drain, due=due, dashboard=dashboard, engine=engine,
        )
        assert not panel.unexpected


@pytest.mark.parametrize("issued", [False, True], indirect=True, ids=["direct", "node"])
async def test_two_extensions_partial_then_full_refunds_and_journal_retirement(issued):
    shop = issued
    original = (await shop.dashboard()).vpn_configuration
    second = await shop.buy()
    pending = await shop.dashboard()
    assert pending.expiry_sync.status == "pending" and pending.vpn_configuration.uri == original.uri
    for screen in (_home_screen, _my_vpn_screen):
        message, buttons = screen(pending)
        assert "Оплата подтверждена" in message and "Повторно платить не нужно" in message
        assert "02.03.2027" in message and "31.01.2027" in message
        assert any(b.url == "https://t.me/fixture_support" for row in buttons.inline_keyboard for b in row)
    await shop.drain()
    shop.clock.advance(seconds=1)
    third = await shop.buy(manual=True)
    await shop.drain()
    assert (await shop.state()).desired_expires_at == START + 3 * MONTH
    assert (await shop.dashboard()).expiry_sync.status == "confirmed"
    assert (await shop.dashboard()).vpn_configuration.uri == original.uri
    await shop.refund(third, 2000)
    assert not await shop.due()
    shop.clock.advance(seconds=1)
    await shop.refund(third, 7900)
    await shop.drain()
    assert (await shop.state()).desired_expires_at == START + 2 * MONTH
    shop.clock.advance(seconds=1)
    await shop.refund(second)
    await shop.drain()
    assert (await shop.state()).observed_expires_at == (START + MONTH).replace(microsecond=123000)
    assert (await shop.dashboard()).vpn_configuration.client_uuid == original.client_uuid
    shop.clock.advance(seconds=1)
    await shop.refund(shop.first)
    await shop.drain()
    assert not shop.panel.clients
    assert (await shop.dashboard()).subscription is None
    assert [row["action"] for row in shop.panel.writes] == ["create"] + ["update"] * 4 + ["revoke"]
    assert {row["id"] for row in shop.panel.writes} == {original.client_uuid}
    retirement = shop.services.retire_node_journal_records
    assert (await retirement.execute(expiry=True))["marked"] == (5 if shop.via_agent else 0)
    assert (await retirement.execute(expiry=True))["selected"] == 0


async def test_redis_outage_and_expired_lease_are_recovered_on_startup(issued):
    shop = issued
    shop.queue.offline = True
    await shop.buy()
    assert not shop.queue.items
    task_id, = await shop.due()
    async with shop.container.uow() as uow:
        lost = await uow.expiry.claim(task_id, now=shop.clock(), lease_seconds=4)
    assert lost.lease_token
    shop.clock.advance(seconds=5)
    shop.queue.offline = False
    result = await run_startup_recovery(shop.container)
    assert result["stale_vpn_expiry"]["queued"] == 1
    await shop.drain()
    assert (await shop.state()).status == "confirmed"
    assert len(shop.panel.writes) == 2
    assert not await shop.due()


async def test_temporary_error_keeps_read_then_missing_client_requires_review(issued):
    shop = issued
    await shop.buy()
    task_id, = await shop.due()
    sync = shop.services.sync_vpn_expiry
    shop.panel.offline = True
    result = await sync.execute(task_id=task_id)
    assert result["status"] == "retry_scheduled"
    assert (await shop.state()).observed_expires_at == (START + MONTH).replace(microsecond=123000)
    shop.panel.offline = False
    shop.panel.clients.clear()
    shop.clock.advance(seconds=sync.retry_seconds)
    result = await sync.execute(task_id=task_id)
    assert result["status"] == "failed" and result["error"] == "expiry_client_missing"
    assert not await shop.due() and len(shop.panel.writes) == 1
    assert (await shop.dashboard()).expiry_sync.status == "needs_review"
    assert (await shop.state()).observed_at == START


async def test_refund_while_update_is_in_flight_converges_without_open_transaction(issued):
    shop = issued
    paid = await shop.buy()
    task_id, = await shop.due()
    sync = shop.services.sync_vpn_expiry
    shop.panel.resume_update.clear()
    inflight = asyncio.create_task(sync.execute(task_id=task_id))
    try:
        await asyncio.wait_for(shop.panel.updating.wait(), 3)
        async with shop.engine.connect() as conn:
            await conn.execute(text("SELECT * FROM vpn_configurations FOR UPDATE NOWAIT"))
        shop.clock.advance(seconds=1)
        await asyncio.wait_for(shop.refund(paid), 3)
        newer, = await shop.due()
        assert (await sync.execute(task_id=newer))["status"] == "pending"
    finally:
        shop.panel.resume_update.set()
    assert (await inflight)["status"] == "stale_attempt"
    await shop.drain()
    assert (await shop.state()).status == "confirmed"
    assert (await shop.state()).desired_expires_at == START + MONTH
    assert [item["action"] for item in shop.panel.writes] == ["create", "update", "update"]


async def test_expired_right_before_dispatch_skips_write_and_revokes(issued):
    shop = issued
    await shop.buy()
    task_id, = await shop.due()
    shop.clock.advance(days=61)
    assert (await shop.services.sync_vpn_expiry.execute(task_id=task_id))["status"] == "cancelled"
    await shop.drain()
    assert not shop.panel.clients
    assert [item["action"] for item in shop.panel.writes] == ["create", "revoke"]


async def test_payment_and_intent_roll_back_together(issued, monkeypatch):
    from shop_bot.infrastructure.persistence.repositories.vpn_expiry import VpnExpiryRepository

    original = VpnExpiryRepository.plan

    async def fail_after_planning(self, *args, **kwargs):
        assert await original(self, *args, **kwargs)
        raise RuntimeError("local rollback")

    with monkeypatch.context() as patch:
        patch.setattr(VpnExpiryRepository, "plan", fail_after_planning)
        with pytest.raises(RuntimeError, match="local rollback"):
            await issued.buy()
    assert not await issued.due() and not issued.queue.items
    async with issued.engine.connect() as conn:
        assert await conn.scalar(text("select count(*) from subscription_periods where is_paid")) == 1
        event_id = await conn.scalar(text("select payment_event_id from payment_events where status='received'"))
    assert event_id
    await issued.services.process_payment.execute(payment_event_id=event_id)
    await issued.drain()
    assert (await issued.state()).status == "confirmed"


async def test_same_clock_tick_and_duplicate_worker_have_one_effect(issued):
    issued.clock.now = START
    await issued.buy()
    task, = await issued.due()
    results = await asyncio.gather(*[
        issued.services.sync_vpn_expiry.execute(task_id=task) for _ in range(5)
    ])
    assert sum("outcome" in item for item in results) == 1
    assert (await issued.state()).status == "confirmed" and len(issued.panel.writes) == 2


async def test_full_refund_fences_inflight_write_until_deletion(issued):
    paid = await issued.buy()
    task, = await issued.due()
    issued.panel.resume_update.clear()
    inflight = asyncio.create_task(issued.services.sync_vpn_expiry.execute(task_id=task))
    try:
        await asyncio.wait_for(issued.panel.updating.wait(), 3)
        issued.clock.advance(seconds=1)
        await issued.refund(paid)
        await issued.refund(issued.first)
        await issued.drain()
        assert (await issued.dashboard()).subscription is None
    finally:
        issued.panel.resume_update.set()
    assert (await inflight)["status"] == "stale_attempt"
    await run_startup_recovery(issued.container)
    await issued.drain()
    assert not issued.panel.clients
    assert (await issued.services.sync_vpn_expiry.execute(task_id=task))["status"] == "cancelled"
    assert [row["action"] for row in issued.panel.writes] == ["create", "update", "revoke"]
