"""SUB-03. Durable expiry plans and fenced observations, without a remote adapter."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import text

from shop_bot.application.use_cases.provision_vpn import ProvisionVpn
from shop_bot.domain.services.vpn_provisioning import VpnProvisioningService
from shop_bot.domain.vpn.builder import VlessUriBuilder
from shop_bot.infrastructure.persistence.sqlalchemy.uow import SqlAlchemyUnitOfWork

pytestmark = [pytest.mark.postgresql, pytest.mark.asyncio]
START = datetime(2027, 1, 1, tzinfo=UTC)
NOW = START + timedelta(days=20)
TERM = timedelta(days=30)
SECOND = timedelta(seconds=1)
ORIGINAL = START + TERM
RENEWED = ORIGINAL + TERM


@pytest_asyncio.fixture
async def profile(engine, customer_factory, request):
    uid = await customer_factory()
    async with SqlAlchemyUnitOfWork(engine) as uow:
        tariff = await uow.admin.create_tariff("30 days", 9900, "RUB", 30, None)
        sid = await uow.subscriptions.create_subscription(uid, tariff["tariff_id"], "active", START)
        for start, paid_at in ((START, START), (ORIGINAL, NOW)):
            await uow.subscriptions.create_period(
                sid, start, start + TERM, is_paid=True, created_at=paid_at,
            )
        server = await uow.servers.create_server("test", "example.invalid")
        # A different endpoint is first in the catalogue. Never reselect on renewal.
        await uow.servers.create_server_endpoint(
            server_id=server["server_id"], protocol="vless", port=443,
        )
        node_id = None
        if getattr(request, "param", "panel") == "node":
            node = await uow.nodes.create_node(
                node_key="test", display_name="Test", api_base_url="https://node.invalid",
            )
            node_id = node["node_id"]
        endpoint = await uow.servers.create_server_endpoint(
            server_id=server["server_id"], protocol="vless", port=8443, node_id=node_id,
        )
        cid = await uow.vpn.create_configuration(
            sid, endpoint["server_endpoint_id"], uuid4(), "client", "active", generation=7,
        )
        return await uow.vpn.get_entity(cid)


async def _complete(expiry, attempt, now):
    return await expiry.complete(
        attempt.id, lease_token=attempt.lease_token, observed_expires_at=attempt.desired_expires_at,
        observed_at=now, now=now,
    )


async def _observe(expiry, task, deadline, at):
    return await expiry.observe(
        task.vpn_configuration_id, vpn_generation=task.vpn_generation,
        server_endpoint_id=task.server_endpoint_id, expiry_revision=task.expiry_revision,
        observed_expires_at=deadline, observed_at=at,
    )


async def test_rollback_then_two_concurrent_first_plans_and_redelivery(engine, profile):
    async with SqlAlchemyUnitOfWork(engine) as uow:
        task = await uow.expiry.plan(profile.id, event_key="renew", now=NOW)
        assert task is not None
        await uow.rollback()

    barrier = asyncio.Barrier(2)

    async def deliver():
        async with SqlAlchemyUnitOfWork(engine) as uow:
            assert await uow.expiry.get_state(profile.id) is None
            assert await uow.connection.scalar(text("SELECT count(*) FROM vpn_expiry_tasks")) == 0
            await barrier.wait()
            return await uow.expiry.plan(profile.id, event_key="renew", now=NOW)

    async with asyncio.timeout(10), asyncio.TaskGroup() as group:
        left, right = group.create_task(deliver()), group.create_task(deliver())
    first, second = left.result(), right.result()
    async with SqlAlchemyUnitOfWork(engine) as uow:
        replay = await uow.expiry.plan(profile.id, event_key="renew", now=NOW + SECOND)
        assert first.id == second.id == replay.id
        assert first.idempotency_key == second.idempotency_key == replay.idempotency_key
        assert await uow.connection.scalar(text("SELECT count(*) FROM vpn_expiry_tasks")) == 1
        state = await uow.expiry.get_state(profile.id)
        assert state.expiry_revision == first.expiry_revision == second.expiry_revision == 1
        assert state.desired_expires_at == first.desired_expires_at == RENEWED
        assert state.observed_at is state.observed_expires_at is None
        assert state.status == "pending"
        assert state.vpn_generation == profile.generation
        assert state.server_endpoint_id == profile.server_endpoint_id
        assert replay.event_key == "renew" and replay.attempts == 0


@pytest.mark.parametrize("profile", ["panel", "node"], indirect=True)
async def test_two_renewals_keep_profile_and_reject_superseded_results(engine, profile):
    async with SqlAlchemyUnitOfWork(engine) as uow:
        first = await uow.expiry.plan(profile.id, event_key="renew", now=NOW)
        attempt = await uow.expiry.claim(first.id, now=NOW)
    async with SqlAlchemyUnitOfWork(engine) as uow:
        await uow.subscriptions.create_period(
            profile.subscription_id, RENEWED, RENEWED + TERM,
            is_paid=True, created_at=NOW + SECOND,
        )
        second = await uow.expiry.plan(profile.id, event_key="extend", now=NOW + SECOND)
        assert first.desired_expires_at == RENEWED
        assert second.desired_expires_at == RENEWED + TERM
        assert second.expiry_revision > first.expiry_revision
        assert second.idempotency_key != first.idempotency_key
        assert first.vpn_generation == second.vpn_generation == profile.generation
        assert first.server_endpoint_id == second.server_endpoint_id == profile.server_endpoint_id
    async with SqlAlchemyUnitOfWork(engine) as uow:
        late = NOW + 2 * SECOND
        assert not await _complete(uow.expiry, attempt, late)
        assert not await _observe(uow.expiry, first, RENEWED, late)
        replay = await uow.expiry.plan(profile.id, event_key="renew", now=late)
        assert replay.id == first.id
        state = await uow.expiry.get_state(profile.id)
        assert state.expiry_revision == second.expiry_revision
        assert state.desired_expires_at == second.desired_expires_at
        assert state.observed_expires_at is None
        assert (await uow.expiry.get_task(first.id)).status != "succeeded"
        assert (await uow.expiry.get_task(second.id)).status == "pending"
        assert await uow.vpn.get_entity(profile.id) == profile
        assert await uow.connection.scalar(text("SELECT count(*) FROM vpn_configurations")) == 1


async def test_correct_same_target_after_drift_and_keep_last_read_on_error(engine, profile):
    async with SqlAlchemyUnitOfWork(engine) as uow:
        task = await uow.expiry.plan(profile.id, event_key="renew", now=NOW)
        attempt = await uow.expiry.claim(task.id, now=NOW)
    async with SqlAlchemyUnitOfWork(engine) as uow:
        assert await _complete(uow.expiry, attempt, NOW + SECOND)
        assert (await uow.expiry.get_task(task.id)).status == "succeeded"
        await uow.expiry.plan(profile.id, event_key="check", now=NOW + 2 * SECOND)
        confirmed = await uow.expiry.get_state(profile.id)
        assert confirmed.status == "confirmed" and confirmed.expiry_revision == task.expiry_revision
        assert await uow.connection.scalar(text("SELECT count(*) FROM vpn_expiry_tasks")) == 1
    read_at = NOW + 4 * SECOND
    async with SqlAlchemyUnitOfWork(engine) as uow:
        assert await _observe(uow.expiry, task, ORIGINAL, read_at)
        assert not await _observe(uow.expiry, task, RENEWED, read_at - SECOND)
        assert (await uow.expiry.get_state(profile.id)).status == "mismatch"
        repair = await uow.expiry.plan(profile.id, event_key="drift", now=read_at)
        assert repair.desired_expires_at == task.desired_expires_at
        assert repair.expiry_revision > task.expiry_revision
        assert repair.idempotency_key != task.idempotency_key
        attempt = await uow.expiry.claim(repair.id, now=read_at)
    retry_at = read_at + 30 * SECOND
    async with SqlAlchemyUnitOfWork(engine) as uow:
        assert await uow.expiry.retry(
            repair.id, lease_token=attempt.lease_token, error="timeout",
            next_retry_at=retry_at, now=read_at + SECOND,
        )
    async with SqlAlchemyUnitOfWork(engine) as uow:
        state = await uow.expiry.get_state(profile.id)
        saved = await uow.expiry.get_task(repair.id)
        assert (state.observed_expires_at, state.observed_at) == (ORIGINAL, read_at)
        assert state.last_error == saved.last_error == "timeout"
        assert saved.next_retry_at == retry_at
        assert await uow.expiry.claim(repair.id, now=retry_at - SECOND) is None
        retry = await uow.expiry.claim(repair.id, now=retry_at)
        assert retry.idempotency_key == repair.idempotency_key
        assert retry.attempts == 2


async def test_expired_and_replaced_lease_cannot_confirm(engine, profile):
    async with SqlAlchemyUnitOfWork(engine) as uow:
        task = await uow.expiry.plan(profile.id, event_key="renew", now=NOW)
        old = await uow.expiry.claim(task.id, now=NOW, lease_seconds=10)
        assert old.lease_expires_at == NOW + 10 * SECOND
        assert await uow.expiry.claim(task.id, now=NOW + SECOND) is None
    async with SqlAlchemyUnitOfWork(engine) as uow:
        assert not await _complete(uow.expiry, old, old.lease_expires_at)
        new = await uow.expiry.claim(task.id, now=old.lease_expires_at)
        assert new.lease_token != old.lease_token
        assert new.attempts == 2 and new.idempotency_key == old.idempotency_key
    async with SqlAlchemyUnitOfWork(engine) as uow:
        late = old.lease_expires_at + SECOND
        assert not await _complete(uow.expiry, old, late)
        assert not await uow.expiry.retry(
            task.id, lease_token=old.lease_token, error="late",
            next_retry_at=late + SECOND, now=late,
        )
        assert (await uow.expiry.get_state(profile.id)).observed_at is None
        assert await _complete(uow.expiry, new, late)
        confirmed = await uow.expiry.get_state(profile.id)
        assert confirmed.status == "confirmed"
        assert (confirmed.observed_expires_at, confirmed.observed_at) == (RENEWED, late)


async def test_revoke_fences_results_from_previous_generation(engine, profile):
    async with SqlAlchemyUnitOfWork(engine) as uow:
        task = await uow.expiry.plan(profile.id, event_key="renew", now=NOW)
        attempt = await uow.expiry.claim(task.id, now=NOW)
    async with SqlAlchemyUnitOfWork(engine) as uow:
        current = await uow.vpn.get_entity(profile.id, for_update=True)
        current.begin_revoke()
        await uow.vpn.save_entity(current)
    async with SqlAlchemyUnitOfWork(engine) as uow:
        assert not await _complete(uow.expiry, attempt, NOW + SECOND)
        assert not await _observe(uow.expiry, task, RENEWED, NOW + SECOND)
        assert (await uow.expiry.get_task(task.id)).status != "succeeded"
        assert await uow.expiry.get_state(profile.id) is None
        state = await uow.expiry.refresh(profile.id, now=NOW + 2 * SECOND)
        assert state.vpn_generation == current.generation == profile.generation + 1
        assert state.status == "no_access" and state.desired_expires_at is None
        assert state.observed_at is state.observed_expires_at is None
        assert await uow.vpn.get_entity(profile.id) == current


async def test_refund_then_gap_never_grants_future_access(engine, profile):
    async with SqlAlchemyUnitOfWork(engine) as uow:
        task = await uow.expiry.plan(profile.id, event_key="renew", now=NOW)
        assert task.desired_expires_at == RENEWED
    async with SqlAlchemyUnitOfWork(engine) as uow:
        await uow.connection.execute(text(
            "UPDATE subscription_periods SET is_paid = false WHERE starts_at = :start"
        ), {"start": ORIGINAL})
        await uow.subscriptions.create_period(
            profile.subscription_id, RENEWED, RENEWED + TERM, is_paid=True, created_at=NOW,
        )
        shorter = await uow.expiry.plan(profile.id, event_key="refund", now=NOW + SECOND)
        assert shorter.desired_expires_at == ORIGINAL
        assert shorter.expiry_revision > task.expiry_revision
    async with SqlAlchemyUnitOfWork(engine) as uow:
        assert await uow.expiry.plan(profile.id, event_key="expired", now=ORIGINAL) is None
        state = await uow.expiry.get_state(profile.id)
        assert state.status == "no_access" and state.desired_expires_at is None
        assert await uow.expiry.claim(shorter.id, now=ORIGINAL) is None


async def test_refund_while_update_is_leased_needs_a_fresh_read(engine, profile):
    async with SqlAlchemyUnitOfWork(engine) as uow:
        await uow.connection.execute(text(
            "UPDATE subscription_periods SET is_paid = false WHERE starts_at = :start"
        ), {"start": ORIGINAL})
        initial = await uow.expiry.refresh(profile.id, now=NOW)
        assert initial.status == "unknown" and initial.desired_expires_at == ORIGINAL
        assert await _observe(uow.expiry, initial, ORIGINAL, NOW)
        await uow.connection.execute(text("UPDATE subscription_periods SET is_paid = true"))
        extension = await uow.expiry.plan(profile.id, event_key="extend", now=NOW + SECOND)
        assert await uow.expiry.list_due_task_ids(NOW + SECOND) == [extension.id]
        assert await uow.expiry.plan(profile.id, event_key="again", now=NOW + SECOND) is None
        attempt = await uow.expiry.claim(extension.id, now=NOW + SECOND)
        assert not await uow.expiry.retry(
            attempt.id, lease_token=attempt.lease_token, error="old",
            next_retry_at=NOW + SECOND, now=NOW,
        )
        assert await uow.expiry.list_due_task_ids(NOW + SECOND) == []
        assert await uow.expiry.list_stale_task_ids(attempt.lease_expires_at) == [extension.id]
    async with SqlAlchemyUnitOfWork(engine) as uow:
        await uow.connection.execute(text(
            "UPDATE subscription_periods SET is_paid = false WHERE starts_at = :start"
        ), {"start": ORIGINAL})
        refund = await uow.expiry.plan(profile.id, event_key="refund", now=NOW + 2 * SECOND)
        assert refund.expiry_revision > extension.expiry_revision
        assert refund.desired_expires_at == ORIGINAL
        assert not await _complete(uow.expiry, attempt, NOW + 3 * SECOND)
        state = await uow.expiry.get_state(profile.id)
        assert state.status == "pending" and state.observed_at == NOW
        assert state.observed_expires_at == ORIGINAL
        assert (await uow.expiry.get_task(extension.id)).status == "cancelled"


async def test_old_attempt_cannot_recompute_new_revision_across_a_gap(engine, profile):
    async with SqlAlchemyUnitOfWork(engine) as uow:
        await uow.subscriptions.create_period(
            profile.subscription_id, RENEWED + SECOND, RENEWED + TERM,
            is_paid=True, created_at=NOW,
        )
        old = await uow.expiry.plan(profile.id, event_key="old", now=RENEWED - SECOND)
        attempt = await uow.expiry.claim(old.id, now=RENEWED - SECOND)
    async with SqlAlchemyUnitOfWork(engine) as uow:
        new = await uow.expiry.plan(profile.id, event_key="next", now=RENEWED + SECOND)
        # Processing a pre-gap result was delayed by the newer transaction.
        assert not await _complete(uow.expiry, attempt, RENEWED)
        assert await uow.expiry.plan(profile.id, event_key="delayed", now=RENEWED) is None
        state = await uow.expiry.get_state(profile.id)
        assert state.status == "pending" and state.expiry_revision == new.expiry_revision
        assert state.desired_expires_at == RENEWED + TERM


async def test_mismatch_and_wrong_endpoint_never_confirm_an_update(engine, profile):
    async with SqlAlchemyUnitOfWork(engine) as uow:
        task = await uow.expiry.plan(profile.id, event_key="renew", now=NOW)
        attempt = await uow.expiry.claim(task.id, now=NOW)
        assert not await uow.expiry.complete(
            task.id, lease_token=attempt.lease_token, observed_expires_at=ORIGINAL,
            observed_at=NOW + SECOND, now=NOW + SECOND,
        )
        assert (await uow.expiry.get_task(task.id)).status == "failed"
        assert not await uow.expiry.observe(
            profile.id, vpn_generation=profile.generation, server_endpoint_id=999,
            expiry_revision=task.expiry_revision, observed_expires_at=RENEWED,
            observed_at=NOW + 2 * SECOND,
        )
        state = await uow.expiry.get_state(profile.id)
        assert state.status == "mismatch" and state.last_error == "expiry_mismatch"
        assert state.observed_expires_at == ORIGINAL


@pytest.mark.parametrize("profile", ["panel", "node"], indirect=True)
async def test_active_provision_records_paid_time_without_dispatch_or_confirmation(engine, profile):
    queue = AsyncMock()
    provision = ProvisionVpn(
        lambda: SqlAlchemyUnitOfWork(engine), VpnProvisioningService(VlessUriBuilder()), queue,
        display_name_prefix="test", node_inbound_id="1", node_task_max_attempts=5,
        panel_task_max_attempts=5, xui_inbound_id=1, clock=lambda: NOW,
    )
    for _ in range(2):
        assert await provision.execute(subscription_id=profile.subscription_id) == {
            "status": "active", "vpn_configuration_id": profile.id,
        }
    queue.enqueue.assert_not_awaited()
    async with SqlAlchemyUnitOfWork(engine) as uow:
        state = await uow.expiry.get_state(profile.id)
        assert state.desired_expires_at == RENEWED
        assert state.status == "unknown" and state.expiry_revision == 0
        assert state.observed_at is state.observed_expires_at is None
        assert await uow.connection.scalar(text("SELECT count(*) FROM vpn_expiry_tasks")) == 0
        assert await uow.vpn.get_entity(profile.id) == profile
