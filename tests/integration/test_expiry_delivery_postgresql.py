"""Real payment, ARQ handlers, PostgreSQL and agent. Simulate only Redis delivery and XUI."""
from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import text

from shop_bot.application.job_names import JobName
from shop_bot.apps.api.main import create_app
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
        bot_support_username="fixture_support", admin_api_token=uuid4().hex,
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


def shift_panel(shop, days):
    client, = shop.panel.clients.values()
    client["expiryTime"] += days * 86_400_000


@pytest.mark.parametrize("issued", [False, True], indirect=True, ids=["direct", "node"])
@pytest.mark.parametrize("days", [-3, 5])
async def test_report_then_repair_drift_once_and_ignore_healthy_client(issued, days):
    shop = issued
    scanner = shop.services.reconcile_vpn_expiry
    repair_policy = scanner.sync.policy
    scanner.sync.policy = replace(repair_policy, mode="report")
    shop.clock.advance(hours=7)
    shift_panel(shop, days)
    report = await scanner.execute()
    assert report["mismatch"] == 1
    assert (await scanner.metrics())["mismatches"] == 1
    assert len(shop.panel.writes) == 1 and not await shop.due()
    assert await scanner.check(1, repair=True, reason="report-only") == "disabled"
    shop.clock.advance(minutes=6)
    scanner.sync.policy = repair_policy
    result = await scanner.execute()
    assert result["queued"] == 1
    assert await scanner.check(1, repair=True) == "pending"
    assert len(await shop.due()) == 1
    await shop.drain()
    assert (await shop.state()).status == "confirmed"
    assert len(shop.panel.writes) == 2 and (await scanner.metrics())["mismatches"] == 0
    shop.clock.advance(hours=7)
    assert (await scanner.execute())["confirmed"] == 1
    assert not await shop.due() and len(shop.panel.writes) == 2


async def test_outage_and_two_missing_reads_precede_normal_recovery(issued):
    shop = issued
    scanner = shop.services.reconcile_vpn_expiry
    old = (await shop.dashboard()).vpn_configuration
    last = await shop.state()
    shop.panel.offline = True
    assert await scanner.check(1, repair=True) == "expiry_unavailable"
    assert (await shop.state()).observed_at == last.observed_at
    shop.panel.offline = False
    shop.panel.clients.clear()
    shop.clock.advance(seconds=1)
    assert await scanner.check(1, repair=True) == "expiry_client_missing"
    assert not shop.queue.items and not await shop.due()
    shop.clock.advance(seconds=1)
    assert await scanner.check(1, repair=True) == "cleanup_required"
    assert (await shop.dashboard()).vpn_configuration is None
    assert [item[0] for item in shop.queue.items] == [JobName.DISPATCH_PANEL_REVOKE_TASK]
    await shop.drain()
    async with shop.engine.connect() as conn:
        assert await conn.scalar(text("select status from vpn_configurations")) == "revoked"
    await shop.services.reconcile_subscriptions.execute()
    await shop.drain()
    new = (await shop.dashboard()).vpn_configuration
    assert new.client_uuid != old.client_uuid
    assert set(shop.panel.clients) == {new.client_uuid}


async def test_persistent_sweep_and_independent_budgets_survive_restart(issued, customer_factory):
    shop = issued
    scanner = shop.services.reconcile_vpn_expiry
    for _ in range(3):
        await shop.buy(user=await customer_factory())
        await shop.drain()
    assert len(shop.panel.clients) == 4
    for item in shop.panel.clients.values():
        item["expiryTime"] -= 86400000
    shop.clock.advance(hours=7)
    scanner.reads_per_minute, scanner.repairs_per_minute = 2, 1
    before = shop.panel.reads
    result = await scanner.execute()
    assert result["queued"] == result["repair_limit"] == 1 and shop.panel.reads == before + 2
    async with shop.container.uow() as uow:
        assert await uow.expiry_scan.cursor() == 2
    restart = replace(scanner)
    assert (await restart.execute())["read_limit"] == 1
    assert shop.panel.reads == before + 2
    shop.clock.advance(minutes=1)
    result = await restart.execute()
    assert result["queued"] == result["repair_limit"] == 1
    async with shop.container.uow() as uow:
        assert await uow.expiry_scan.cursor() == 4
        assert (await uow.expiry.get_state(4)).status == "mismatch"
    assert len(await shop.due()) == 2
    await shop.drain()
    shop.clock.advance(minutes=6)
    restart.repairs_per_minute = 2
    assert (await restart.execute())["queued"] == 2
    await shop.drain()
    assert (await scanner.metrics())["mismatches"] == 0
    assert len(shop.panel.writes) == 8


async def test_changed_profile_precedes_sweep_and_wrong_inbound_stops_before_io(issued, customer_factory):
    shop = issued
    scanner = shop.services.reconcile_vpn_expiry
    await shop.buy(user=await customer_factory())
    await shop.drain()
    shop.clock.advance(minutes=10)
    async with shop.container.uow() as uow:
        state = await uow.expiry.get_state(2)
        assert await uow.expiry.require_read(state, reason="manual_check", now=shop.clock())
    shop.clock.advance(minutes=6)
    assert (await scanner.execute())["confirmed"] == 1
    assert (await shop.state()).observed_at == START
    async with shop.engine.begin() as conn:
        await conn.execute(text("update server_endpoints set local_inbound_id='2'"))
    before = shop.panel.reads
    assert await scanner.check(1, repair=True) == "expiry_wrong_endpoint"
    assert shop.panel.reads == before and not await shop.due()


async def test_operator_actions_require_reason_have_audit_and_are_read_only_until_retry(issued):
    shop = issued
    shift_panel(shop, -1)
    app = create_app(shop.container.settings)
    app.state.container = shop.container
    base = "/admin/vpn-configurations/1/expiry/"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://admin.invalid",
        headers={"X-Admin-Token": shop.container.settings.admin_api_token},
    ) as api:
        assert (await api.post(base+"check", json={"reason": "  "})).status_code == 422
        assert (await api.post(base+"check", json={"reason": "Сверка продления"})).json() == {"status": "mismatch"}
        assert not await shop.due() and len(shop.panel.writes) == 1
        profile, = (await api.get("/admin/vpn-configurations")).json()
        assert profile["expiry"]["status"] == "mismatch" and profile["expiry"]["can_repair"]
        assert profile["expiry"]["paid_until"] != profile["expiry"]["server_until"]
        assert "generation" not in profile and "lease_token" not in profile
        shop.clock.advance(seconds=1)
        assert (await api.post(base+"retry", json={"reason": "Обращение клиента"})).json() == {"status": "queued"}
        metrics = (await api.get("/admin/vpn-expiry/metrics")).json()
        assert metrics["queued"] == 1 and metrics["mismatches"] == 1
        await shop.drain()
        assert (await api.get("/admin/vpn-expiry/metrics")).json()["queued"] == 0
    async with shop.engine.connect() as conn:
        records = (await conn.execute(text("""
            SELECT event_name, payload->>'reason' FROM audit_events
            WHERE event_name LIKE 'vpn_expiry_%' ORDER BY created_at
        """))).all()
        assert records == [("vpn_expiry_check_requested", "Сверка продления"),
                           ("vpn_expiry_retry_requested", "Обращение клиента")]


@pytest.mark.parametrize("finish_first", [False, True], ids=["reading", "confirmed"])
async def test_late_write_after_lease_loss_forces_fresh_read(issued, monkeypatch, finish_first):
    """The newer worker may have already read the right value when an old write arrives."""
    shop = issued
    sync = shop.services.sync_vpn_expiry
    old_started, release_old = asyncio.Event(), asyncio.Event()
    new_read, release_new = asyncio.Event(), asyncio.Event()
    send = XuiPanelAdapter.update_client

    async def delayed(self, change):
        if change.client.expiry_revision == 2:
            old_started.set()
            await release_old.wait()
        result = await send(self, change)
        if change.client.expiry_revision == 3:
            new_read.set()
            await release_new.wait()
        return result

    monkeypatch.setattr(XuiPanelAdapter, "update_client", delayed)
    await shop.buy()
    older, = await shop.due()
    first = asyncio.create_task(sync.execute(task_id=older))
    try:
        await asyncio.wait_for(old_started.wait(), 3)
        shop.clock.advance(seconds=sync.lease_seconds + 1)
        await shop.buy()
        newer, = await shop.due()
        second = asyncio.create_task(sync.execute(task_id=newer))
        await asyncio.wait_for(new_read.wait(), 3)
        if finish_first:
            release_new.set()
            assert (await second)["status"] == "succeeded"
        release_old.set()
        assert (await first)["status"] == "stale_attempt"
    finally:
        release_new.set()
        release_old.set()
    if not finish_first:
        assert (await second)["status"] == "stale_attempt"
    await shop.drain()
    final = await shop.state()
    assert final.status == "confirmed" and final.expiry_revision == 4
    expected = (START + MONTH * 3).replace(microsecond=123000)
    assert final.observed_expires_at == expected
    client, = shop.panel.clients.values()
    assert client["expiryTime"] == xui._expiry_milliseconds(expected)
    assert not await shop.due()


@pytest.mark.parametrize("missing", [False, True])
async def test_remapped_inbound_during_read_cannot_confirm_or_trigger_cleanup(issued, monkeypatch, missing):
    shop = issued
    scanner = shop.services.reconcile_vpn_expiry
    read = XuiPanelAdapter.read_expiry
    if missing:
        shop.panel.clients.clear()
    else:
        shift_panel(shop, 3)

    async def remap(self, client):
        async with shop.engine.begin() as conn:
            await conn.execute(text("update server_endpoints set local_inbound_id='2'"))
        return await read(self, client)

    monkeypatch.setattr(XuiPanelAdapter, "read_expiry", remap)
    assert await asyncio.wait_for(scanner.check(1, repair=True), 3) == "stale"
    assert (await shop.state()).last_error == "expiry_wrong_endpoint"
    assert (await shop.state()).observed_at == START
    assert not shop.queue.items and not await shop.due()
    async with shop.engine.begin() as conn:
        await conn.execute(text("update server_endpoints set local_inbound_id='1'"))
    monkeypatch.setattr(XuiPanelAdapter, "read_expiry", read)
    if missing:
        shop.clock.advance(seconds=1)
        assert await scanner.check(1, repair=True) == "expiry_client_missing"
        assert not shop.queue.items
        assert (await shop.dashboard()).vpn_configuration is not None


async def test_empty_first_page_without_read_slots_still_advances_on_restart(issued, customer_factory):
    shop = issued
    scanner = shop.services.reconcile_vpn_expiry
    await shop.buy(user=await customer_factory())
    await shop.drain()
    shop.clock.advance(hours=7)
    async with shop.engine.begin() as conn:
        await conn.execute(text("update subscription_periods set is_paid=false where subscription_id=1"))
    scanner.scan_size = 1
    before = shop.panel.reads
    assert (await scanner.execute())["no_access"] == 1
    assert shop.panel.reads == before
    async with shop.container.uow() as uow:
        assert await uow.expiry_scan.cursor() == 1
    restart = replace(scanner)
    assert (await restart.execute())["confirmed"] == 1
    assert shop.panel.reads == before + 1
    async with shop.container.uow() as uow:
        assert await uow.expiry_scan.cursor() == 2
    assert not await shop.due()


@pytest.mark.parametrize("issued", [True], indirect=True, ids=["node"])
@pytest.mark.parametrize("mode,allowed", [("off", True), ("report", True), ("repair", False)])
async def test_paused_or_excluded_node_retains_work_and_journal(issued, mode, allowed):
    shop = issued
    await shop.buy()
    task_id, = await shop.due()
    settings = shop.container.settings.model_copy(update={
        "vpn_expiry_mode": mode, "vpn_expiry_node_ids": [1] if allowed else [2],
    })
    paused, _ = bootstrap._build_application_services(
        settings=settings, engine=shop.engine, payment_registry=None,
        panel_adapter=XuiPanelAdapter(settings), job_queue=shop.queue,
    )
    before = shop.panel.reads
    sync = paused.sync_vpn_expiry
    assert (await sync.execute(task_id=task_id))["status"] == "disabled"
    assert (await sync.recover(stale=False))["queued"] == 0
    assert (await paused.retire_node_journal_records.execute(expiry=True))["selected"] == 0
    assert (await paused.reconcile_vpn_expiry.check(1, repair=True)) == "disabled"
    assert await shop.due() == [task_id]
    assert shop.panel.reads == before and len(shop.panel.writes) == 1
    await shop.drain()
    assert (await shop.state()).status == "confirmed"
    assert (await shop.services.retire_node_journal_records.execute(expiry=True))["marked"] == 2


async def test_two_workers_share_fixed_budgets_even_across_a_clock_rollback(issued):
    shop = issued
    now = shop.clock()

    async def take(when, repair):
        async with shop.container.uow() as uow:
            return await uow.expiry_scan.reserve(now=when, repair=repair, limit=1 if repair else 3)

    attempts = await asyncio.gather(*(take(now, False) for _ in range(9)))
    assert sum(attempts) == 3
    assert sum(await asyncio.gather(*(take(now, True) for _ in range(4)))) == 1
    assert await take(now + timedelta(minutes=1), False)
    assert not await take(now, False)
    assert not await take(now, True)
    assert await take(now + timedelta(minutes=1), True)


@pytest.mark.parametrize("issued", [False, True], indirect=True, ids=["direct", "node"])
async def test_refund_second_of_three_periods_shortens_panel_and_preserves_third(issued):
    shop = issued
    second = await shop.buy()
    await shop.drain()
    shop.clock.advance(seconds=1)
    third = await shop.buy()
    await shop.drain()
    assert (await shop.state()).desired_expires_at == START + 3 * MONTH
    shop.clock.advance(seconds=1)
    await shop.refund(second)
    await shop.drain()
    assert (await shop.state()).desired_expires_at == START + MONTH
    assert (await shop.state()).observed_expires_at == (START + MONTH).replace(microsecond=123000)
    assert (await shop.dashboard()).subscription.access_until == START + MONTH
    async with shop.container.uow() as uow:
        for paid, expected in [(shop.first, True), (second, False), (third, True)]:
            period = await uow.subscriptions.get_period_by_payment_order_id(paid["payment_order_id"])
            assert period.is_paid is expected
    shop.clock.now = START + 2 * MONTH
    assert (await shop.dashboard()).subscription.access_until == START + 3 * MONTH
