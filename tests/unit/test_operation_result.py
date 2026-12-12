from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from shop_bot.application.job_names import JobName
from shop_bot.application.operation_result import OperationResult, OperationState
from shop_bot.apps.worker import main as worker


@pytest.mark.parametrize(("job", "status", "state"), [
    (JobName.PROCESS_PAYMENT_EVENT, "processed", OperationState.CONFIRMED),
    (JobName.PROCESS_PAYMENT_EVENT, "rejected", OperationState.REJECTED),
    (JobName.PROVISION_SUBSCRIPTION, "queued", OperationState.ACCEPTED),
    (JobName.PROVISION_SUBSCRIPTION, "waiting_for_node_capacity", OperationState.IN_PROGRESS),
    (JobName.REVOKE_VPN_CONFIGURATION, "skipped_current_access", OperationState.REJECTED),
    (JobName.DISPATCH_VPN_EXPIRY, "succeeded", OperationState.CONFIRMED),
    (JobName.DISPATCH_VPN_EXPIRY, "failed", OperationState.NEEDS_REVIEW),
    (JobName.DISPATCH_VPN_EXPIRY, "retry_scheduled", OperationState.IN_PROGRESS),
    (JobName.DISPATCH_NODE_TASK, "already_exists", OperationState.CONFIRMED),
    (JobName.DISPATCH_NODE_TASK, "lease_lost", OperationState.NEEDS_REVIEW),
    (JobName.DISPATCH_PANEL_PROVISION_TASK, "failed", OperationState.NEEDS_REVIEW),
    (JobName.DISPATCH_PANEL_PROVISION_TASK, "retry_scheduled", OperationState.IN_PROGRESS),
    (JobName.DISPATCH_PANEL_REVOKE_TASK, "succeeded", OperationState.CONFIRMED),
    (JobName.DISPATCH_PANEL_REVOKE_TASK, "stale_attempt", OperationState.NEEDS_REVIEW),
    (JobName.PROCESS_PAYMENT_EVENT, "unexpected", OperationState.NEEDS_REVIEW),
    (JobName.PROCESS_PAYMENT_EVENT, "provisioned", OperationState.NEEDS_REVIEW),
])
def test_operation_result_preserves_original_response(job, status, state) -> None:
    payload = {"status": status, "optional": None, "some_id": 41}
    result = OperationResult.from_response(job, payload)
    assert result.job is job and result.state is state
    assert result.as_legacy() == payload
    assert result.as_legacy() is not payload


@pytest.mark.asyncio
async def test_worker_preserves_delayed_and_repeated_reply(delayed_reply, caplog) -> None:
    delayed_reply.response = {"status": "processed", "subscription_id": None}
    service = SimpleNamespace(execute=delayed_reply.send)
    ctx = {"container": SimpleNamespace(applications=SimpleNamespace(process_payment=service))}
    with caplog.at_level("INFO", logger=worker.__name__):
        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            first = group.create_task(worker.process_payment_event_job(ctx, 10))
            await delayed_reply.started.wait()
            assert not first.done()
            delayed_reply.release.set()
        assert first.result() == await worker.process_payment_event_job(ctx, 10) == delayed_reply.response
    assert delayed_reply.calls == 2
    assert "job=process_payment_event state=confirmed" in caplog.text


@pytest.mark.asyncio
async def test_missing_status_is_not_success(caplog) -> None:
    service = SimpleNamespace(execute=AsyncMock(return_value={"node_task_id": 4}))
    ctx = {"container": SimpleNamespace(applications=SimpleNamespace(dispatch_node_task=service))}
    assert await worker.dispatch_node_task_job(ctx, 4) == {"node_task_id": 4}
    assert "job=dispatch_node_task state=needs_review" in caplog.text
