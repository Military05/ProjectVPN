"""Additional acceptance cases from the original CHANGE matrix, isolated per schema."""
from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from arq.connections import RedisSettings, create_pool
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from shop_bot.application.commands.recover_payment_events import recover_payment_events
from shop_bot.application.job_names import JobName
from shop_bot.application.use_cases.activate_subscription import ActivateSubscription
from shop_bot.application.use_cases.admin_operations import AdminOperations
from shop_bot.application.use_cases.dispatch_panel_provision_task import DispatchPanelProvisionTask
from shop_bot.application.use_cases.dispatch_panel_revoke_task import DispatchPanelRevokeTask
from shop_bot.application.use_cases.process_payment import ProcessPayment
from shop_bot.application.use_cases.provision_vpn import ProvisionVpn
from shop_bot.application.use_cases.revoke_vpn import RevokeVpn
from shop_bot.application.use_cases.sync_nodes import SyncNodeStatus
from shop_bot.application.use_cases.sync_subscriptions import ReconcileSubscriptions
from shop_bot.domain.node_health import NodeHealthSnapshot
from shop_bot.domain.services.subscription_policy import SubscriptionPolicy
from shop_bot.domain.services.vpn_provisioning import VpnProvisioningService
from shop_bot.domain.vpn.builder import VlessUriBuilder
from shop_bot.infrastructure.messaging.arq_queue import ArqJobQueue
from shop_bot.infrastructure.persistence.repositories.maintenance import MaintenanceRepository
from shop_bot.infrastructure.persistence.repositories.payments import PaymentRepository
from shop_bot.infrastructure.persistence.sqlalchemy.tables import node_status, nodes
from shop_bot.infrastructure.persistence.sqlalchemy.uow import SqlAlchemyUnitOfWork

DATABASE_URL = os.getenv("PROJECTVPN_ACCEPTANCE_TEST_DATABASE_URL")
pytestmark = [
    pytest.mark.postgresql,
    pytest.mark.asyncio,
    pytest.mark.skipif(not DATABASE_URL, reason="set PROJECTVPN_ACCEPTANCE_TEST_DATABASE_URL"),
]


async def _node(engine: AsyncEngine) -> int:
    async with SqlAlchemyUnitOfWork(engine) as uow:
        node = await uow.nodes.create_node(
            node_key="test", display_name="Test", api_base_url="https://node.example.test",
        )
        await uow.nodes.create_credential(node_id=node["node_id"], key_id="test", shared_secret="test")
        return node["node_id"]


async def test_probe_history_and_token_fencing(engine: AsyncEngine) -> None:
    node_id = await _node(engine)
    now = datetime.now(UTC)
    first = now
    snapshot = NodeHealthSnapshot.from_payload({
        "health": {"status": "ok", "agent_version": "1.2"},
        "capabilities": {"provision": True},
        "status": {"status": "online", "active_clients": 3, "max_clients": 10},
        "inbounds": [{"port": 443}],
    })
    gateway = AsyncMock()
    gateway.get_snapshot.side_effect = [snapshot, TimeoutError(), snapshot]
    sync = SyncNodeStatus(lambda: SqlAlchemyUnitOfWork(engine), gateway, lambda: now)
    assert (await sync.execute())["synced"] == 1
    now += timedelta(seconds=59)
    assert (await sync.execute())["synced"] == 0
    now += timedelta(seconds=1)
    assert (await sync.execute())["offline"] == 1
    failed = now
    async with engine.connect() as conn:
        for table in (node_status, nodes):
            row = (await conn.execute(select(table))).mappings().one()
            assert (row["last_seen_at"], row["last_failed_at"], row["last_checked_at"]) == (first, failed, failed)
        assert row["status"] == "offline"
        status = (await conn.execute(select(node_status))).mappings().one()
        assert status["metrics"]["active_clients"] == status["active_clients"] == 3
        assert status["max_clients"] == 10 and status["agent_version"] == "1.2"
        assert status["capabilities"] == snapshot.capabilities
        assert status["inbounds"] == list(snapshot.inbounds)

    now += timedelta(seconds=60)
    async with SqlAlchemyUnitOfWork(engine) as uow:
        old, = await uow.nodes.claim_due_probe_targets(now, now)
    assert (await sync.execute(node_id=node_id))["synced"] == 0
    now += timedelta(seconds=31)
    async with SqlAlchemyUnitOfWork(engine) as uow:
        new, = await uow.nodes.claim_due_probe_targets(now, now)
    assert old.lease_token != new.lease_token
    now += timedelta(seconds=31)
    # Expiry alone is not a fence: a late owner may finish until a successor claims.
    assert await sync._probe(new) == "online"
    gateway.get_snapshot.side_effect = TimeoutError("late")
    assert await sync._probe(old) is None
    async with engine.connect() as conn:
        for table in (node_status, nodes):
            row = (await conn.execute(select(table))).mappings().one()
            assert (row["last_seen_at"], row["last_failed_at"]) == (now, failed)
        assert row["status"] == "online" and row["last_error"] is None


async def test_hundred_node_batch_limits_concurrent_probes(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.execute(text("""
            INSERT INTO nodes (node_key, display_name, api_base_url)
            SELECT 'n' || i, 'test', 'https://node.example.test' FROM generate_series(1, 100) i
        """))
        await conn.execute(text("INSERT INTO node_status (node_id) SELECT node_id FROM nodes"))
        await conn.execute(text("""
            INSERT INTO node_credentials (node_id, key_id, shared_secret)
            SELECT node_id, 'test', 'test' FROM nodes
        """))
    active = peak = 0
    ten_started = asyncio.Event()

    async def probe(**kwargs):
        nonlocal active, peak
        active += 1
        peak = max(active, peak)
        if active == 10:
            ten_started.set()
        await asyncio.wait_for(ten_started.wait(), 10)
        await asyncio.sleep(0)
        active -= 1
        return NodeHealthSnapshot.from_payload({"health": {"status": "ok"}, "status": {"status": "online"}})

    use_case = SyncNodeStatus(
        lambda: SqlAlchemyUnitOfWork(engine), SimpleNamespace(get_snapshot=probe), lambda: datetime.now(UTC),
    )
    assert await use_case.execute() == {"status": "ok", "synced": 100, "offline": 0}
    assert peak == 10


def _event(key: str, **fields):
    return dict(
        payment_order_id=None, payment_attempt_id=None, provider="first", event_type="payment.failed",
        event_key=key, status="received", payload={}, occurred_at=datetime.now(UTC),
    ) | fields


async def test_same_event_key_is_scoped_to_provider(engine: AsyncEngine) -> None:
    async with SqlAlchemyUnitOfWork(engine) as uow:
        first = await uow.payments.create_payment_event(**_event("shared"))
        second = await uow.payments.create_payment_event(**_event("shared", provider="other"))
        duplicate = await uow.payments.create_payment_event(**_event("shared", provider="other"))
        assert first["payment_event_id"] != second["payment_event_id"]
        assert second["payment_event_id"] == duplicate["payment_event_id"]


async def _orders(engine: AsyncEngine, count: int) -> None:
    async with engine.begin() as conn:
        await conn.execute(text("INSERT INTO users (name_or_nick) VALUES ('customer')"))
        await conn.execute(text("INSERT INTO tariffs (tariff_name) VALUES ('month')"))
        await conn.execute(text("""
            INSERT INTO payment_orders (user_id, tariff_id, provider, status, amount_minor,
                                        currency, requested_period_days, idempotency_key)
            SELECT 1, 1, 'first', 'pending', 9900, 'RUB', 30, 'key-' || i
            FROM generate_series(1, :count) i
        """), {"count": count})


async def test_admin_can_page_through_150_simultaneous_orders(engine: AsyncEngine) -> None:
    await _orders(engine, 150)
    async with SqlAlchemyUnitOfWork(engine) as uow:
        ids = []
        for offset in range(0, 150, 50):
            window = await uow.payments.list_orders(limit=51, offset=offset)
            assert (len(window) > 50) == (offset < 100)
            ids.extend(row["payment_order_id"] for row in window[:50])
        assert ids == list(range(150, 0, -1))


@pytest.mark.parametrize("later", ["failed", "paid"])
async def test_two_workers_settle_once(engine: AsyncEngine, later: str) -> None:
    await _orders(engine, 1)
    async with SqlAlchemyUnitOfWork(engine) as uow:
        await uow.payments.create_attempt(
            payment_order_id=1, provider="first", provider_payment_id="invoice", status="pending",
            payment_url="https://pay.example.test", payload={},
        )
        for key, status in [("winner", "paid"), ("later", later)]:
            await uow.payments.create_payment_event(**_event(
                key, payment_order_id=1, payment_attempt_id=1, provider_payment_id="invoice",
                payment_status=status, event_type=f"payment.{status}", amount_minor=9900,
                currency="RUB", payload={"key": key},
            ))

    order_locked = asyncio.Event()
    contender_ready = asyncio.Event()

    class RacingPayments(PaymentRepository):
        async def get_order_entity(self, order_id, *, for_update=False):
            assert for_update
            if order_locked.is_set():
                contender_ready.set()
                return await super().get_order_entity(order_id, for_update=True)
            row = await super().get_order_entity(order_id, for_update=True)
            order_locked.set()
            await contender_ready.wait()
            return row

    class RacingUow(SqlAlchemyUnitOfWork):
        async def __aenter__(self):
            await super().__aenter__()
            self.payments = RacingPayments(self.connection)
            return self

    queue = AsyncMock()
    case = ProcessPayment(
        lambda: RacingUow(engine), ActivateSubscription(SubscriptionPolicy()), queue,
        lambda: datetime.now(UTC),
    )
    async with asyncio.timeout(10), asyncio.TaskGroup() as group:
        group.create_task(case.execute(payment_event_id=1))
        await order_locked.wait()
        contender = group.create_task(case.execute(payment_event_id=2))

    async with SqlAlchemyUnitOfWork(engine) as uow:
        order = await uow.payments.get_order_entity(1)
        attempt = await uow.payments.get_attempt_entity(1)
        assert order.status == attempt.status == "paid"
        assert attempt.payload == {"key": "winner"}
        assert attempt.provider_payment_id == "invoice" and attempt.payment_url == "https://pay.example.test"
        assert await uow.connection.scalar(text("SELECT count(*) FROM subscription_periods")) == 1
        if later == "failed":
            event = await uow.payments.get_event_entity(2)
            assert contender.result() == {"status": "ignored"}
            assert event.status == "ignored" and "stale" in event.error_message
    queue.enqueue.assert_awaited_once()


async def _seed_100k_subscriptions(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        for query in (
            "INSERT INTO users (name_or_nick) SELECT 'u-' || i FROM generate_series(1,100000) i",
            "INSERT INTO tariffs (tariff_name) VALUES ('month')",
            "INSERT INTO servers (server_name, host) VALUES ('test', 'example.test')",
            "INSERT INTO server_endpoints (server_id, protocol, port) VALUES (1, 'vless', 443)",
            """INSERT INTO subscriptions (user_id, tariff_id, status)
               SELECT user_id, 1, 'active' FROM users""",
            """INSERT INTO subscription_periods (subscription_id, starts_at, expires_at, is_paid)
               SELECT subscription_id, now(), now() + interval '30 days', true FROM subscriptions""",
            """INSERT INTO vpn_configurations
               (subscription_id, server_endpoint_id, client_uuid, display_name, status)
               SELECT subscription_id, 1, gen_random_uuid(), 'test', 'active' FROM subscriptions""",
        ):
            await conn.execute(text(query))
        assert await conn.scalar(text("SELECT count(*) FROM vpn_configurations")) == 100_000


async def test_expiry_scan_selects_only_due_rows_and_resumes_near_end_of_100k(engine: AsyncEngine) -> None:
    await _seed_100k_subscriptions(engine)
    async with engine.begin() as conn:
        now = await conn.scalar(text("select now()"))
        await conn.execute(text("""
            INSERT INTO vpn_expiry_states (
                vpn_configuration_id, server_endpoint_id, vpn_generation, status, desired_expires_at,
                observed_expires_at, observed_at, updated_at
            )
            SELECT vpn_configuration_id, server_endpoint_id, generation, 'confirmed',
                   now() + interval '30 days', now() + interval '30 days',
                   now() - interval '8 hours', now() - interval '8 hours'
            FROM vpn_configurations WHERE vpn_configuration_id <> 99998
        """))
        await conn.execute(text("""
            UPDATE vpn_expiry_states SET desired_expires_at = now() + interval '10 minutes',
                   observed_expires_at = now() + interval '10 minutes'
            WHERE vpn_configuration_id = 99999
        """))
        await conn.execute(text("""
            UPDATE vpn_expiry_states SET desired_expires_at = now() + interval '10 minutes',
                   status = 'pending', expiry_revision = 1 WHERE vpn_configuration_id = 100000
        """))
        await conn.execute(text("ANALYZE vpn_configurations"))
        await conn.execute(text("ANALYZE vpn_expiry_states"))
    async with SqlAlchemyUnitOfWork(engine) as uow:
        options = dict(node_ids=frozenset(), near=now + timedelta(days=1),
                       checked_before=now - timedelta(hours=6), limit=12)
        query = uow.expiry_scan.candidates
        assert await query(direct=False, priority=True, after_id=0, **options) == []
        assert await query(direct=True, priority=True, after_id=0, **options) == [99998, 99999]
        assert await query(direct=True, priority=False, after_id=99990, **options) == list(range(99991, 100000))
        assert await query(direct=True, priority=False, after_id=20000, **options) == list(range(20001, 20013))


async def test_two_reconcilers_on_100k_consistent_subscriptions(engine: AsyncEngine) -> None:
    await _seed_100k_subscriptions(engine)
    queue = AsyncMock()
    case = ReconcileSubscriptions(lambda: SqlAlchemyUnitOfWork(engine), queue, lambda: datetime.now(UTC))
    # Start a second actual worker while the first holds the durable maintenance lease.
    class Overlap(MaintenanceRepository):
        async def list_reconciliation_anomalies(self, **kwargs):
            assert await case.execute() == {"status": "already_running"}
            return await super().list_reconciliation_anomalies(**kwargs)

    class Leader(SqlAlchemyUnitOfWork):
        async def __aenter__(self):
            await super().__aenter__()
            self.maintenance = Overlap(self.connection)
            return self

    result = await ReconcileSubscriptions(lambda: Leader(engine), queue, lambda: datetime.now(UTC)).execute()
    assert result["status"] == "completed" and result["processed_anomalies"] == 0
    queue.enqueue.assert_not_awaited()


@pytest.mark.skipif(not os.getenv("REDIS_URL"), reason="set REDIS_URL for queue recovery")
async def test_lost_redis_delivery_recovers_from_postgresql(engine: AsyncEngine) -> None:
    async with SqlAlchemyUnitOfWork(engine) as uow:
        event = await uow.payments.create_payment_event(**_event("recover"))
    queue_name = f"acceptance-{uuid4().hex}"
    redis = await create_pool(RedisSettings.from_dsn(os.environ["REDIS_URL"]))
    container = SimpleNamespace(
        uow=lambda: SqlAlchemyUnitOfWork(engine),
        job_queue=ArqJobQueue(redis, queue_name=queue_name),
    )

    async def lose_test_queue():
        # Simulate lost Redis state without flushing any other queue in this database.
        ids = await redis.zrange(queue_name, 0, -1)
        await redis.delete(queue_name, *(b"arq:job:" + job_id for job_id in ids))

    try:
        assert await recover_payment_events(container) == {"enqueued": 1}
        await lose_test_queue()
        assert not await redis.queued_jobs(queue_name=queue_name)
        assert await recover_payment_events(container) == {"enqueued": 1}
        recovered, = await redis.queued_jobs(queue_name=queue_name)
        assert recovered.function == "process_payment_event"
        assert recovered.args == (event["payment_event_id"],)
    finally:
        await lose_test_queue()
        await redis.aclose()


@pytest.mark.parametrize("outage", [False, True], ids=["lost-hint", "queue-offline"])
async def test_recover_paid_order_without_profile_exactly_once(
    engine: AsyncEngine, checkout_factory, test_clock, delayed_reply, outage: bool,
) -> None:
    """A committed payment can outlive a lost provisioning job (B01-F01)."""
    event_id = (await checkout_factory())["payment_event_id"]
    async with engine.begin() as conn:
        await conn.execute(text("INSERT INTO servers (server_name, host) VALUES ('panel', 'example.invalid')"))
        await conn.execute(text("INSERT INTO server_endpoints (server_id, protocol, port) VALUES (1, 'vless', 443)"))

    def uow():
        return SqlAlchemyUnitOfWork(engine)

    clock = test_clock
    paid_at = clock()

    queue = AsyncMock()
    payment = ProcessPayment(uow, ActivateSubscription(SubscriptionPolicy()), queue, clock)
    if outage:
        queue.enqueue.side_effect = ConnectionError("queue offline after commit")
    paid = await payment.execute(payment_event_id=event_id)
    sub_id = paid["subscription_id"]
    queue.enqueue.assert_awaited_once_with(JobName.PROVISION_SUBSCRIPTION, sub_id)
    # Discard this first delivery. Another copy of the financial event must be a no-op.
    queue.reset_mock(side_effect=True)
    clock.advance(minutes=10)
    assert await payment.execute(payment_event_id=event_id) == {"status": "processed"}
    queue.enqueue.assert_not_awaited()
    reconcile = ReconcileSubscriptions(uow, queue, clock)
    assert (await reconcile.execute())["subscriptions_to_provision"] == 1
    queue.enqueue.assert_awaited_once_with(JobName.PROVISION_SUBSCRIPTION, sub_id)
    queue.reset_mock()

    provision = ProvisionVpn(
        uow, VpnProvisioningService(VlessUriBuilder()), queue, display_name_prefix="test",
        node_inbound_id="1", node_task_max_attempts=5, panel_task_max_attempts=5,
        xui_inbound_id=1, clock=clock,
    )
    if outage:
        queue.enqueue.side_effect = TimeoutError("delivery unknown")
    plan = await provision.execute(subscription_id=sub_id)
    task_id = plan["panel_task_id"]
    queue.enqueue.assert_awaited_once_with(JobName.DISPATCH_PANEL_PROVISION_TASK, task_id)
    gateway = AsyncMock()
    gateway.provision.side_effect = delayed_reply.send
    dispatch = DispatchPanelProvisionTask(uow, gateway, queue, retry_base_seconds=15, lease_seconds=60, clock=clock)
    assert await dispatch.dispatch_due() == (
        {"queued": 0, "enqueue_failures": 1} if outage else {"queued": 1}
    )
    queue.reset_mock(side_effect=True)
    assert await dispatch.dispatch_due() == {"queued": 1}
    queue.enqueue.assert_awaited_once_with(JobName.DISPATCH_PANEL_PROVISION_TASK, task_id)
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        first = group.create_task(dispatch.execute(panel_task_id=task_id))
        await delayed_reply.started.wait()
        assert (await dispatch.execute(panel_task_id=task_id))["status"] == "in_progress"
        delayed_reply.release.set()
    assert first.result()["status"] == "succeeded"
    assert (await dispatch.execute(panel_task_id=task_id))["status"] == "succeeded"
    gateway.provision.assert_awaited_once()
    assert gateway.provision.await_args.args[0]["expires_at"] == (paid_at + timedelta(days=30)).isoformat()
    queue.reset_mock()
    assert (await provision.execute(subscription_id=sub_id))["status"] == "active"
    assert (await reconcile.execute())["processed_anomalies"] == 0
    queue.enqueue.assert_not_awaited()
    async with engine.connect() as conn:
        assert (await conn.execute(text(
            "SELECT payment_order_id, starts_at, expires_at, is_paid FROM subscription_periods"
        ))).one() == (1, paid_at, paid_at + timedelta(days=30), True)
        assert (await conn.execute(text(
            "SELECT amount_minor FROM provider_transactions WHERE transaction_type='payment_paid'"
        ))).scalars().one() == 9900
        assert (await conn.execute(text("SELECT status FROM vpn_configurations"))).scalars().one() == "active"
        assert (await conn.execute(text("SELECT status, attempts FROM panel_provision_tasks"))).one() == ("succeeded", 1)


async def test_manual_revoke_survives_queue_outage(engine: AsyncEngine, checkout_factory, test_clock) -> None:
    def uow():
        return SqlAlchemyUnitOfWork(engine)

    queue = AsyncMock()
    event = await checkout_factory()
    payment = ProcessPayment(uow, ActivateSubscription(SubscriptionPolicy()), queue, test_clock)
    sub_id = (await payment.execute(payment_event_id=event["payment_event_id"]))["subscription_id"]
    async with engine.begin() as conn:
        await conn.execute(text("INSERT INTO servers (server_name, host) VALUES ('panel', 'example.invalid')"))
        await conn.execute(text("INSERT INTO server_endpoints (server_id, protocol, port) VALUES (1, 'vless', 443)"))
        config_id = await conn.scalar(text("""
            INSERT INTO vpn_configurations (subscription_id, server_endpoint_id, client_uuid, display_name, status, created_at)
            VALUES (:sub, 1, gen_random_uuid(), 'test', 'active', :created) RETURNING vpn_configuration_id
        """), {"sub": sub_id, "created": test_clock()})

    revoke = RevokeVpn(uow, queue, "1", 5, 5, 1, test_clock)
    admin = AdminOperations(uow, queue, ReconcileSubscriptions(uow, queue, test_clock), test_clock, revoke_vpn=revoke)
    queue.enqueue.side_effect = ConnectionError("queue down")
    gateway = AsyncMock()
    dispatch = DispatchPanelRevokeTask(uow, gateway, queue, 15, 60, test_clock)
    for _ in range(2):
        assert await admin.queue_revoke(config_id) == {"vpn_configuration_id": config_id, "status": "queued"}
    assert await dispatch.dispatch_due() == {"queued": 0, "enqueue_failures": 1}
    queue.reset_mock(side_effect=True)
    assert await dispatch.dispatch_due() == {"queued": 1}
    job, task_id = queue.enqueue.await_args.args
    assert job is JobName.DISPATCH_PANEL_REVOKE_TASK
    for _ in range(2):
        assert (await dispatch.execute(panel_revoke_task_id=task_id))["status"] == "succeeded"
    gateway.revoke.assert_awaited_once()
    async with engine.connect() as conn:
        assert (await conn.execute(text("SELECT status FROM vpn_configurations"))).scalar_one() == "revoked"
        assert (await conn.execute(text("SELECT status, attempts FROM panel_revoke_tasks"))).one() == ("succeeded", 1)


async def test_payment_rollback_then_retry_same_event(
    engine: AsyncEngine, checkout_factory, test_clock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    event_id = (await checkout_factory())["payment_event_id"]
    queue = AsyncMock()
    case = ProcessPayment(
        lambda: SqlAlchemyUnitOfWork(engine), ActivateSubscription(SubscriptionPolicy()), queue, test_clock,
    )
    original = PaymentRepository.save_event_entity

    async def fail_after_final_write(repo, event):
        await original(repo, event)
        assert event.status == "processed"
        raise RuntimeError("interrupt before commit")

    with monkeypatch.context() as patch:
        patch.setattr(PaymentRepository, "save_event_entity", fail_after_final_write)
        with pytest.raises(RuntimeError, match="interrupt before commit"):
            await case.execute(payment_event_id=event_id)
    queue.enqueue.assert_not_awaited()
    async with engine.connect() as conn:
        for table in ("subscriptions", "subscription_periods", "provider_transactions", "audit_events"):
            assert await conn.scalar(text(f"SELECT count(*) FROM {table}")) == 0
        for table, status in (("payment_orders", "pending"), ("payment_attempts", "pending"),
                              ("payment_events", "received")):
            assert (await conn.execute(text(f"SELECT status FROM {table}"))).scalar_one() == status

    async with asyncio.timeout(5):
        results = await asyncio.gather(*(case.execute(payment_event_id=event_id) for _ in range(2)))
    assert all(r["status"] == "processed" for r in results)
    assert sum("subscription_id" in r for r in results) == 1
    queue.enqueue.assert_awaited_once()
    async with engine.connect() as conn:
        assert await conn.scalar(text("SELECT count(*) FROM subscription_periods")) == 1
        assert await conn.scalar(text("SELECT count(*) FROM provider_transactions")) == 1


async def test_first_activation_locks_only_its_customer(engine: AsyncEngine, customer_factory) -> None:
    first, other = await customer_factory(), await customer_factory()
    async with SqlAlchemyUnitOfWork(engine) as owner:
        assert await owner.subscriptions.get_active_entity_for_user(first, for_update=True) is None
        async with engine.begin() as conn:
            lock = text("SELECT user_id FROM users WHERE user_id = :id FOR NO KEY UPDATE NOWAIT")
            assert await conn.scalar(lock, {"id": other}) == other
            with pytest.raises(DBAPIError) as error:
                await conn.scalar(lock, {"id": first})
            assert error.value.orig.sqlstate == "55P03"  # lock_not_available


async def test_two_first_purchases_serialize_for_one_customer(
    engine: AsyncEngine, customer_factory, checkout_factory, test_clock,
) -> None:
    user_id = await customer_factory()
    async with engine.begin() as conn:
        tariff_id = await conn.scalar(text("INSERT INTO tariffs (tariff_name) VALUES ('month') RETURNING tariff_id"))
    events = [await checkout_factory(user_id=user_id, tariff_id=tariff_id) for _ in range(2)]
    case = ProcessPayment(
        lambda: SqlAlchemyUnitOfWork(engine), ActivateSubscription(SubscriptionPolicy()), AsyncMock(), test_clock,
    )
    async with asyncio.timeout(5):
        results = await asyncio.gather(*(case.execute(payment_event_id=e["payment_event_id"]) for e in events))
    assert results[0]["subscription_id"] == results[1]["subscription_id"]
    async with engine.connect() as conn:
        assert await conn.scalar(text("SELECT count(*) FROM subscriptions WHERE status='active'")) == 1
        periods = (await conn.execute(text(
            "SELECT starts_at, expires_at FROM subscription_periods ORDER BY starts_at"
        ))).all()
        assert periods == [(test_clock(), test_clock() + timedelta(days=30)),
                           (test_clock() + timedelta(days=30), test_clock() + timedelta(days=60))]


async def test_nodes_lock_once_in_id_order(engine: AsyncEngine) -> None:
    async with SqlAlchemyUnitOfWork(engine) as owner:
        for key in ("first", "second"):
            await owner.nodes.create_node(node_key=key, display_name=key, api_base_url=f"https://{key}.invalid")
    async with SqlAlchemyUnitOfWork(engine) as owner:
        assert await owner.servers.lock_nodes_in_order((2, 1, 2, 404)) == (1, 2)
        async with engine.begin() as conn:
            assert not (await conn.execute(text("SELECT node_id FROM nodes FOR UPDATE SKIP LOCKED"))).all()
