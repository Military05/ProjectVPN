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
from shop_bot.core.exceptions import CapacityUnavailable, ConflictError, NotFoundError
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


async def test_late_payment_keeps_all_thirty_days_and_renewal_uses_no_second_slot(store):
    async with store.uow() as uow:
        await uow.servers.create_server_endpoint(server_id=1, protocol="vless", port=443)
    original = await store.buy()
    store.clock.advance(minutes=15)
    await store.apps.capacity_control.run_due()
    store.clock.advance(minutes=1)
    await store.apps.capacity_control.run_due()
    winner = await store.buy(102)
    paid = await store.event(original)
    sid = paid["subscription_id"]
    assert (await store.apps.provision_vpn.execute(subscription_id=sid))["status"] == "waiting_for_node_capacity"
    assert await store.scalar("SELECT count(*) FROM subscription_periods") == 0
    assert (await store.apps.reconcile_subscriptions.execute())["expired_subscriptions"] == 0
    assert await store.scalar("SELECT status FROM subscriptions") == "active"
    store.clock.advance(hours=6)
    queued = await store.apps.provision_vpn.execute(subscription_id=sid)
    assert queued["status"] == "queued"
    assert (await store.apps.reconcile_subscriptions.execute())["vpn_to_revoke"] == 0
    assert await store.scalar("SELECT count(*) FROM subscription_periods") == 0
    store.clock.advance(seconds=20)
    dispatch = store.apps.dispatch_panel_provision_task
    assert (await dispatch.execute(panel_task_id=queued["panel_task_id"]))["status"] == "succeeded"
    await dispatch.execute(panel_task_id=queued["panel_task_id"])
    await store.apps.provision_vpn.execute(subscription_id=sid)
    assert await store.scalar("SELECT starts_at FROM subscription_periods") == store.clock()
    assert await store.scalar("SELECT expires_at-starts_at = interval '30 days' FROM subscription_periods")
    assert await store.scalar("SELECT count(*) FROM subscription_periods") == 1
    assert await store.scalar("SELECT count(*) FROM vpn_configurations WHERE status='active'") == 1
    renewal = await store.buy()
    assert renewal["purchase_kind"] == "renewal" and not renewal["reserved_until"]
    await store.event(renewal)
    assert await store.scalar("SELECT max(expires_at)-min(starts_at) = interval '60 days' FROM subscription_periods")
    assert await store.scalar("SELECT count(*) FROM capacity_reservations") == 2
    waiting = await store.event(winner)
    assert (await store.apps.provision_vpn.execute(subscription_id=waiting["subscription_id"]))["status"] == "waiting_for_node_capacity"
    await store.event(winner, refund=True)
    assert await store.scalar("SELECT count(*) FROM access_fulfillments WHERE status='cancelled'") == 1
    assert (await store.apps.provision_vpn.execute(subscription_id=waiting["subscription_id"]))["status"] == "ended"
    assert await store.scalar("SELECT count(*) FROM subscription_periods") == 2


async def test_full_refund_while_profile_is_queued_never_creates_a_client(store):
    async with store.uow() as uow:
        await uow.servers.create_server_endpoint(server_id=1, protocol="vless", port=443)
    checkout = await store.buy()
    paid = await store.event(checkout)
    queued = await store.apps.provision_vpn.execute(subscription_id=paid["subscription_id"])
    assert await store.scalar("SELECT status FROM capacity_reservations") == "consumed"
    control = store.apps.capacity_control
    control.notifications = True
    await control.subscribe(telegram_id=102, tariff_id=1, server_id=1)
    store.clock.advance(minutes=5)
    await control.run_due()
    assert await store.scalar("SELECT count(*) FROM payment_duty_alerts") == 1
    store.clock.advance(minutes=25)
    await control.run_due()
    sender = AsyncMock()
    await control.send_notices(sender)
    sender.assert_awaited_once_with(101, "delay", checkout["payment_order_id"])
    with pytest.raises(NotFoundError):
        await control.choose(telegram_id=102, order_id=checkout["payment_order_id"], choice="refund")
    await control.choose(telegram_id=101, order_id=checkout["payment_order_id"], choice="refund")
    assert await store.scalar("SELECT status FROM access_fulfillments") == "refund_requested"
    assert await store.scalar("SELECT count(*) FROM subscription_periods") == 0
    await store.event(checkout, refund=True)
    dispatch = store.apps.dispatch_panel_provision_task
    assert (await dispatch.execute(panel_task_id=queued["panel_task_id"]))["status"] == "cancelled"
    assert not dispatch.panel_gateway.clients
    assert await store.scalar("SELECT count(*) FROM subscription_periods") == 0


async def test_unreachable_before_first_attempt_returns_to_queue_without_double_delivery(store):
    async with store.uow() as uow:
        await uow.nodes.create_node(node_key="agent", display_name="Test", api_base_url="https://agent.invalid")
        await uow.nodes.create_credential(node_id=1, key_id="fixture", shared_secret=uuid4().hex)
        await uow.servers.create_server_endpoint(
            server_id=1, protocol="vless", port=443, node_id=1, local_inbound_id="1",
        )
        await uow.connection.execute(text("""
            UPDATE node_status SET health_status='online', active_clients=0, max_clients=1, last_checked_at=:now
        """), {"now": store.clock()})
    paid = await store.event(await store.buy())
    provision = store.apps.provision_vpn
    dispatch = store.apps.dispatch_node_task
    gateway = dispatch.node_gateway = AsyncMock()
    gateway.provision_client.return_value = {"status": "provisioned", "remote_client_ref": "fixture"}
    task = await provision.execute(subscription_id=paid["subscription_id"])
    store.clock.advance(minutes=5)
    assert (await dispatch.execute(node_task_id=task["node_task_id"]))["status"] == "reselect"
    gateway.provision_client.assert_not_called()
    assert await store.scalar("SELECT status FROM access_fulfillments") == "paid_waiting"
    async with store.uow() as uow:
        await uow.connection.execute(text("UPDATE node_status SET last_checked_at=:now"), {"now": store.clock()})
    await store.apps.capacity.run_due()
    task = await provision.execute(subscription_id=paid["subscription_id"])
    await dispatch.execute(node_task_id=task["node_task_id"])
    gateway.provision_client.assert_awaited_once()
    assert await store.scalar("SELECT starts_at FROM subscription_periods") == store.clock()
    assert await store.scalar("SELECT count(*) FROM vpn_configurations WHERE status='active'") == 1


async def test_legacy_loss_cannot_be_credited_twice_or_past_first_activation(store):
    async with store.uow() as uow:
        await uow.servers.create_server_endpoint(server_id=1, protocol="vless", port=443)
    store.apps.create_payment.capacity = None
    checkout = await store.buy()
    paid = await store.event(checkout)
    start = store.clock()
    store.clock.advance(hours=2)
    queued = await store.apps.provision_vpn.execute(subscription_id=paid["subscription_id"])
    await store.apps.dispatch_panel_provision_task.execute(panel_task_id=queued["panel_task_id"])
    loss = dict(incident_id=uuid4(), payment_order_id=checkout["payment_order_id"], lost_from=start,
                lost_until=store.clock(), operator="fixture", reason="verified delay")
    service = store.apps.capacity_control
    await service.compensate(**loss)
    assert (await service.compensate(**loss))["duplicate"]
    with pytest.raises(ConflictError):
        await service.compensate(**{**loss, "incident_id": uuid4()})
    store.clock.advance(minutes=2)
    with pytest.raises(ConflictError):
        await service.compensate(**{**loss, "incident_id": uuid4(), "lost_from": loss["lost_until"], "lost_until": store.clock()})
    assert await store.scalar("SELECT expires_at-starts_at = interval '30 days 2 hours' FROM subscription_periods")


async def _purchase_transition(store):
    async with store.uow() as uow:
        await uow.servers.create_server_endpoint(server_id=1, protocol="vless", port=443)
        await uow.admin.create_tariff("Next plan", 2000, "RUB", 30, None)
    old = await store.event(await store.buy())
    task = await store.apps.provision_vpn.execute(subscription_id=old["subscription_id"])
    await store.apps.dispatch_panel_provision_task.execute(panel_task_id=task["panel_task_id"])
    store.clock.advance(days=10)
    switch = store.apps.plan_switch
    quote = await switch.quote(telegram_id=101, tariff_id=2, server_id=1)
    assert quote["remaining_seconds"] == 20 * 86400 and quote["reuse"]
    checkout = await store.buy(tariff_id=2, server_id=1, transition_id=quote["transition_id"])
    await store.event(checkout)
    assert await store.scalar("SELECT tariff_id FROM subscriptions WHERE status='active'") == 1
    assert await store.scalar("SELECT count(*) FROM subscription_periods") == 1
    return checkout


async def test_switch_keeps_twenty_days_then_gives_thirty_and_reuses_one_profile_once(store):
    checkout = await _purchase_transition(store)
    switch = store.apps.plan_switch
    store.clock.advance(days=20)
    assert (await store.apps.reconcile_subscriptions.execute())["expired_subscriptions"] == 0
    results = await asyncio.gather(*(switch.reconcile(checkout["payment_order_id"], 1) for _ in range(2)))
    assert sorted(results) == ["applied", "stale"]
    assert await store.scalar("SELECT count(*) FROM subscriptions WHERE status='active'") == 1
    assert await store.scalar("SELECT tariff_id FROM subscriptions WHERE status='active'") == 2
    assert await store.scalar("SELECT count(*) FROM vpn_configurations") == 1
    assert await store.scalar("SELECT subscription_id FROM vpn_configurations") == 2
    assert await store.scalar("SELECT max(expires_at)-min(starts_at)=interval '60 days' FROM subscription_periods")


async def test_renewal_invalidates_old_transition_and_refund_preserves_current_access(store):
    checkout = await _purchase_transition(store)
    switch = store.apps.plan_switch
    oid = checkout["payment_order_id"]
    await store.event(await store.buy())
    assert await switch.reconcile(oid, 1) == "review"
    assert await switch.reconcile(oid, 1, telegram_id=101, action="agree") == "stale"
    assert await switch.reconcile(oid, 2, telegram_id=101, action="agree") == "scheduled"
    assert await store.scalar("SELECT switch_at=(SELECT max(expires_at) FROM subscription_periods) FROM tariff_transitions")
    assert await switch.reconcile(oid, 3, telegram_id=101, action="refund") == "refund_requested"
    await store.event(checkout, refund=True)
    store.clock.advance(days=20)
    assert await switch.reconcile(oid, 3) == "stale"
    assert await store.scalar("SELECT status FROM tariff_transitions") == "cancelled"
    assert await store.scalar("SELECT count(*) FROM subscription_periods WHERE is_paid") == 2
    assert await store.scalar("SELECT count(*) FROM vpn_configurations WHERE status='active'") == 1


async def test_location_switch_rejects_repriced_invoice_and_waits_for_confirmed_revoke(store):
    from dataclasses import replace

    capacity = store.apps.capacity
    capacity.policy = replace(capacity.policy, direct_quota=2)
    async with store.uow() as uow:
        await uow.servers.create_server("Berlin", "other.invalid")
        for sid in (1, 2):
            await uow.servers.create_server_endpoint(server_id=sid, protocol="vless", port=443)
        await uow.admin.create_tariff("New tariff", 1000, "RUB", 30, None)
    old = await store.event(await store.buy(server_id=1))
    task = await store.apps.provision_vpn.execute(subscription_id=old["subscription_id"])
    dispatch = store.apps.dispatch_panel_provision_task
    await dispatch.execute(panel_task_id=task["panel_task_id"])
    switch = store.apps.plan_switch
    stale = await switch.quote(telegram_id=101, tariff_id=2, server_id=2)
    await store.scalar("UPDATE tariff_specs SET price_minor=2500 WHERE tariff_id=2 RETURNING tariff_id")
    with pytest.raises(ConflictError):
        await store.buy(tariff_id=2, server_id=2, transition_id=stale["transition_id"])
    assert store.adapter.create_payment.await_count == 1
    quote = await switch.quote(telegram_id=101, tariff_id=2, server_id=2)
    assert quote["amount_minor"] == 2500 and not quote["reuse"]
    checkout = await store.buy(tariff_id=2, server_id=2, transition_id=quote["transition_id"])
    await store.event(checkout)
    status = await store.apps.check_order.execute(telegram_id=101, order_id=checkout["payment_order_id"], request_id="fixture")
    assert status["issuance"] == "scheduled" and status["plan_revision"] == 1
    store.clock.advance(days=30)
    assert (await switch.run_due()) == {"applied": 1}
    assert (await store.apps.provision_vpn.execute(subscription_id=2))["status"] == "waiting_for_node_capacity"
    assert await store.scalar("SELECT count(*) FROM vpn_configurations") == 1
    revoke = await store.apps.revoke_vpn.execute(vpn_configuration_id=task["vpn_configuration_id"])
    await store.apps.dispatch_panel_revoke_task.execute(panel_revoke_task_id=revoke["panel_task_id"])
    replacement = await store.apps.provision_vpn.execute(subscription_id=2)
    await dispatch.execute(panel_task_id=replacement["panel_task_id"])
    assert await store.scalar("SELECT count(*) FROM vpn_configurations WHERE status='active'") == 1
    assert await store.scalar("SELECT server_endpoint_id FROM vpn_configurations WHERE status='active'") == 2


async def test_order_trace_survives_agent_handoff_without_customer_data_or_secret_labels(store, tmp_path, monkeypatch):
    import json
    import socket

    import httpx

    from shop_bot.apps.node_agent import main as agent
    from shop_bot.apps.worker import main as worker
    from shop_bot.core.telemetry import history, observe
    from shop_bot.infrastructure.nodes.auth import build_signed_headers, json_bytes

    secret = uuid4().hex
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    settings = Settings(
        _env_file=None, ops_enabled=True, ops_log_path=str(tmp_path / "ops.sqlite3"),
        ops_worker_metrics_port=port, node_agent_idempotency_db_path=str(tmp_path / "agent.sqlite3"),
        node_agent_node_key="fixture", node_agent_key_id="fixture", node_agent_shared_secret=secret,
    )
    monkeypatch.setattr(agent, "get_settings", lambda: settings)
    app = agent.create_app()
    container = SimpleNamespace(applications=store.apps, settings=settings, uow=store.uow)
    ctx = {"container": container}
    async with store.uow() as uow:
        await uow.nodes.create_node(node_key="fixture", display_name="Test", api_base_url="https://agent.invalid")
        await uow.nodes.create_credential(node_id=1, key_id="fixture", shared_secret=secret)
        await uow.servers.create_server_endpoint(server_id=1, protocol="vless", port=443, node_id=1, local_inbound_id="1")
        await uow.connection.execute(text("""
            UPDATE node_status SET health_status='online', active_clients=0, max_clients=1, last_checked_at=:now
        """), {"now": store.clock()})
    async with observe(settings, "api", "checkout"):
        order = await store.buy()
    async with observe(settings, "worker", "process_payment_event"):
        paid = await store.event(order)
    queued = await worker.provision_subscription_job(ctx, paid["subscription_id"])
    path = "/agent/clients/provision"
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://agent.invalid",
    ) as client:
        async def send(*, node, credential, payload, idempotency_key):
            body = json_bytes(payload)
            headers = build_signed_headers(
                node_id="fixture", key_id="fixture", secret=secret, method="POST",
                path=path, body=body, idempotency_key=idempotency_key,
            )
            headers["Content-Type"] = "application/json"
            response = await client.post(path, headers=headers, content=body)
            response.raise_for_status()
            return response.json()

        dispatch = store.apps.dispatch_node_task
        dispatch.node_gateway = SimpleNamespace(provision_client=send)
        await worker.dispatch_node_task_job(ctx, queued["node_task_id"])
        await worker.metrics.snapshot(container)
        agent_metrics = (await client.get("/metrics")).text
        worker.metrics.start(ctx)
        try:
            async with httpx.AsyncClient(trust_env=False) as monitor:
                metrics = (await monitor.get(f"http://127.0.0.1:{port}/metrics")).text
        finally:
            await worker.metrics.stop(ctx)
    assert 'component="agent",operation="provision",result="ok"' in agent_metrics
    assert "projectvpn_waiting_orders 0.0" in metrics
    assert 'kind="issued"' in metrics
    rows = (await history(settings, order["payment_order_id"]))["records"]
    assert {row["component"] for row in rows} == {"api", "agent", "worker"}
    assert any(row.get("period_id") == 1 and row.get("configuration_id") == 1 for row in rows)
    private = await store.scalar("SELECT client_uuid::text FROM vpn_configurations")
    exposure = json.dumps(rows) + metrics + agent_metrics
    assert secret not in exposure and private not in exposure and order["provider_payment_id"] not in exposure
    assert all(f"{label}=" not in metrics for label in ("order_id", "client_uuid", "user_id", "event_id"))


async def test_shutdown_fences_unconfirmed_invoices_and_preserves_a_committed_result(store, monkeypatch):
    from dataclasses import replace

    import httpx

    from shop_bot.apps.api.main import create_app
    from shop_bot.application.use_cases.create_payment import CreatePayment

    app = create_app(Settings(_env_file=None))
    app.state.draining = True
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture.invalid") as client:
        assert (await client.get("/health/ready")).status_code == 503
        assert (await client.post("/bot/orders", json={})).status_code == 503
        assert (await client.get("/health/live")).status_code == 200
    store.adapter.create_payment.assert_not_awaited()
    async with store.uow() as uow:
        await uow.servers.create_server_endpoint(server_id=1, protocol="vless", port=443)
    store.apps.capacity.policy = replace(store.apps.capacity.policy, direct_quota=2)
    original = CreatePayment._finalize_owned_claim
    for buyer, committed in [(101, False), (102, True)]:
        reached = asyncio.Event()

        async def hold_finalization(self, **kw):
            if committed:
                await original(self, **kw)
            reached.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(CreatePayment, "_finalize_owned_claim", hold_finalization)
        key = uuid4().hex
        task = asyncio.create_task(store.buy(buyer, key))
        await asyncio.wait_for(reached.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        monkeypatch.setattr(CreatePayment, "_finalize_owned_claim", original)
        if not committed:
            assert await store.scalar("SELECT creation_lease_token IS NOT NULL FROM payment_attempts")
            assert await store.scalar("SELECT count(*) FROM payment_cases WHERE kind='invoice_uncertain'") == 1
        store.clock.advance(minutes=2)
        replay = await store.buy(buyer, key)
        assert bool(replay["provider_payment_id"]) == committed
    assert store.adapter.create_payment.await_count == 2
    assert await store.scalar("SELECT count(*) FROM payment_attempts") == 2
    assert await store.scalar("SELECT count(*) FROM provider_transactions WHERE transaction_type='invoice_created'") == 1
    assert await store.scalar("SELECT count(*) FROM payment_cases") == 1


async def test_two_confirmations_reject_stale_terms_and_keep_the_same_invoice(store):
    from shop_bot.apps.bot.account_views import parse_confirmation, payment_preview
    from shop_bot.core.exceptions import OfferChanged
    from shop_bot.schemas.bot import TariffResponse

    async def review():
        tariff = TariffResponse.model_validate((await store.apps.admin.list_tariffs())[0])
        _, keyboard = payment_preview(101, tariff, "FirstBuy_1", 1, "Amsterdam")
        data = keyboard.inline_keyboard[0][0].callback_data
        assert len(data.encode()) <= 64
        tariff_id, server, intent, tag = parse_confirmation(data)
        return dict(i=101, key=f"tg-ui2:101:{tariff_id}:{intent}", server_id=server, confirmed_offer=tag)

    async with store.uow() as uow:
        await uow.servers.create_server_endpoint(server_id=1, protocol="vless", port=443)
    first = await review()
    async with store.uow() as uow:
        await uow.connection.execute(text("UPDATE tariff_specs SET price_minor=1350,period_days=40"))
    with pytest.raises(OfferChanged):
        await store.buy(**first)
    assert store.adapter.create_payment.await_count == 0
    assert await store.scalar("SELECT count(*) FROM payment_orders") == 0
    current = await review()
    one, two = await asyncio.gather(store.buy(**current), store.buy(**current))
    assert one["payment_order_id"] == two["payment_order_id"]
    assert one["amount_minor"] == 1350 and two["period_days"] == 40
    assert store.adapter.create_payment.await_count == 1
    assert await store.scalar("SELECT count(*) FROM capacity_reservations") == 1
