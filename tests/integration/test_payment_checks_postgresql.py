from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import call

import httpx
import pytest
import pytest_asyncio

from payment_lab import EXTERNAL, TELEGRAM, PaymentLab
from shop_bot.application.commands.recover_payment_events import recover_payment_events
from shop_bot.application.job_names import JobName
from shop_bot.apps.worker.main import WorkerSettings, reconcile_payments_job

pytestmark = [pytest.mark.postgresql, pytest.mark.asyncio]


@pytest_asyncio.fixture
async def lab(engine, test_clock, monkeypatch):
    return await PaymentLab(engine, test_clock, monkeypatch, payment_reconciliation_enabled=True).seed()


async def test_lookup_rebuilds_an_entirely_missing_notification_and_survives_queue_loss(lab):
    assert any(job.coroutine == reconcile_payments_job and job.run_at_startup for job in WorkerSettings.cron_jobs)
    lab.queue.enqueue.side_effect = ConnectionError("broker unavailable")
    result = await reconcile_payments_job({"container": SimpleNamespace(applications=lab.apps)})
    assert result["outcomes"] == {"done": 1}
    assert await lab.scalar("SELECT count(*) FROM webhook_inbox") == 0
    assert await lab.scalar("SELECT status FROM payment_events") == "received"
    assert await lab.scalar("SELECT status FROM payment_orders") == "pending"
    lab.queue.enqueue.side_effect = None
    container = SimpleNamespace(uow=lab.uow, job_queue=lab.queue)
    assert (await recover_payment_events(container))["enqueued"] == 1
    event_id = await lab.scalar("SELECT payment_event_id FROM payment_events")
    await asyncio.gather(lab.process(event_id), lab.process(event_id))
    assert await lab.scalar("SELECT count(*) FROM subscription_periods WHERE is_paid") == 1
    assert len(lab.requests) == 1
    assert (await lab.apps.reconcile_payments.execute())["checked"] == 0


async def test_lease_fences_late_worker_and_second_check_is_coalesced(lab):
    started, release = asyncio.Event(), asyncio.Event()

    async def hold(request):
        started.set()
        await release.wait()
        return httpx.Response(200, json={**lab.payment, "status": "canceled", "paid": False})

    lab.handler = hold
    service = lab.apps.reconcile_payments
    first = asyncio.create_task(service.execute(order_id=lab.order))
    try:
        await asyncio.wait_for(started.wait(), 4)
        assert (await service.execute())["checked"] == 0
        assert (await service.execute(order_id=lab.order))["checked"] == 0
        assert len(lab.requests) == 1
        lab.clock.advance(seconds=90)
        lab.handler = lab.serve
        assert (await service.execute())["outcomes"] == {"done": 1}
    finally:
        release.set()
    assert (await first)["outcomes"] == {"stale": 1}
    assert await lab.scalar("SELECT count(*) FROM payment_events") == 1
    assert await lab.scalar("SELECT payment_status FROM payment_events") == "paid"
    await lab.process(await lab.scalar("SELECT payment_event_id FROM payment_events"))
    assert await lab.scalar("SELECT status FROM payment_orders") == "paid"
    assert await lab.scalar("SELECT attempts FROM payment_checks") == 2


async def test_temporary_not_found_and_pending_backoff_escalate_without_cancelling(lab):
    service = lab.apps.reconcile_payments
    service.max_attempts = 3
    responses = iter([503, 404, 200])

    async def handler(request):
        return httpx.Response(next(responses), json={**lab.payment, "status": "pending", "paid": False})

    lab.handler = handler
    for reason, seconds in [("temporary", 60), ("not_found", 120), ("pending", None)]:
        now = lab.clock()
        assert (await service.execute())["checked"] == 1
        check, = await lab.rows("SELECT * FROM payment_checks")
        assert check["last_checked_at"] == now and check["last_reason"] == reason
        assert check["lease_token"] is None
        if seconds:
            assert check["next_check_at"] == now + timedelta(seconds=seconds)
            lab.clock.advance(seconds=seconds - 1)
            assert (await service.execute())["checked"] == 0
            lab.clock.advance(seconds=1)
    assert check["status"] == "review" and check["next_check_at"] is None
    case, = await lab.rows("SELECT * FROM payment_cases")
    assert case["details"]["waiting_seconds"] == 180 and case["assignee"] == "duty"
    assert case["payment_order_id"] == lab.order
    assert await lab.scalar("SELECT status FROM payment_orders") == "pending"
    assert await lab.scalar("SELECT count(*) FROM payment_effects") == 0
    assert len(lab.requests) == 3


async def test_batch_and_concurrency_limits_shared_between_workers(lab):
    async with lab.uow() as uow:
        for i in range(56):
            order = await uow.payments.create_order(
                user_id=lab.user, tariff_id=lab.tariff, provider="yookassa", status="pending",
                amount_minor=1000, currency="RUB", requested_period_days=30, idempotency_key=str(i), metadata={},
            )
            order_id = order["payment_order_id"]
            attempt = await uow.payments.create_attempt(
                payment_order_id=order_id, provider="yookassa", provider_payment_id=f"p-{order_id}",
                status="pending", payment_url=None, payload={},
            )
            await uow.checks.schedule(order_id, attempt["payment_attempt_id"], now=lab.clock(), due=lab.clock())
    full, release = asyncio.Event(), asyncio.Event()
    active = peak = 0

    async def handler(request):
        nonlocal active, peak
        active += 1
        peak = max(active, peak)
        if active == 5:
            full.set()
        try:
            await release.wait()
            return httpx.Response(503)
        finally:
            active -= 1

    lab.handler = handler
    worker = lab.apps.reconcile_payments
    task = asyncio.create_task(worker.execute(limit=1000))
    try:
        await asyncio.wait_for(full.wait(), 5)
        assert (await worker.execute())["checked"] == 0
    finally:
        release.set()
    assert (await task)["checked"] == 50
    assert (await worker.execute())["checked"] == 7
    assert peak == 5 and len(lab.requests) == 57
    assert await lab.scalar("SELECT count(*) FROM payment_checks WHERE attempts=1") == 57


async def lost_invoice(lab):
    async def lose(request):
        assert request.method == "POST"
        raise httpx.ReadTimeout("response lost")

    lab.handler = lose
    params = dict(telegram_id=TELEGRAM, tariff_id=lab.tariff, provider="yookassa", idempotency_key="same-key")
    with pytest.raises(httpx.ReadTimeout):
        await lab.apps.create_payment.execute(**params)
    order_id = await lab.scalar("SELECT payment_order_id FROM payment_orders WHERE idempotency_key='same-key'")
    lab.clock.advance(seconds=31)
    return params, order_id


async def test_lost_create_response_replays_identical_request_then_checks_external_id(lab):
    lab.apps.reconcile_payments.replay_enabled = True
    params, order_id = await lost_invoice(lab)
    lab.payment["metadata"]["payment_order_id"] = order_id
    lab.payment["id"] = "recovered"

    async def replay(request):
        if request.method == "POST":
            assert request.headers["Idempotence-Key"] == lab.requests[0].headers["Idempotence-Key"] == "same-key"
            assert request.content == lab.requests[0].content
            assert json.loads(request.content)["metadata"]["payment_order_id"] == order_id
            return httpx.Response(200, json={**lab.payment, "status": "pending", "paid": False})
        return await lab.serve(request)

    lab.handler = replay
    assert (await lab.apps.reconcile_payments.execute(order_id=order_id))["outcomes"] == {"done": 1}
    assert [r.method for r in lab.requests] == ["POST", "POST", "GET"]
    await lab.process(await lab.scalar("SELECT payment_event_id FROM payment_events"))
    result = await lab.apps.create_payment.execute(**params)
    assert result["status"] == "paid" and result["provider_payment_id"] == "recovered"
    assert await lab.scalar("SELECT count(*) FROM payment_attempts WHERE payment_order_id=:id", id=order_id) == 1
    assert len(lab.requests) == 3


@pytest.mark.parametrize("reason", ["disabled", "too_late", "changed_shop", "changed_url", "missing_proof"])
async def test_ambiguous_creation_never_creates_a_second_invoice(lab, reason):
    params, order_id = await lost_invoice(lab)
    lab.apps.reconcile_payments.replay_enabled = reason != "disabled"
    if reason == "too_late":
        lab.clock.advance(hours=23)
    if reason == "changed_shop":
        lab.settings.yookassa_shop_id = "different"
    if reason == "changed_url":
        lab.settings.yookassa_return_url = "https://changed.invalid"
    if reason == "missing_proof":
        await lab.scalar("UPDATE payment_attempts SET payload='{}' WHERE payment_order_id=:id RETURNING 1", id=order_id)
    assert (await lab.apps.reconcile_payments.execute(order_id=order_id))["outcomes"] == {"review": 1}
    if reason != "disabled":
        assert (await lab.apps.create_payment.execute(**params))["provider_payment_id"] is None
    assert len(lab.requests) == 1
    assert await lab.scalar("SELECT count(*) FROM payment_cases WHERE kind='invoice_uncertain'") == 1
    assert await lab.scalar("SELECT status FROM payment_orders WHERE payment_order_id=:id", id=order_id) == "pending"


async def test_finalizing_invoice_wakes_early_verified_event_after_commit(lab):
    closed, release = asyncio.Event(), asyncio.Event()
    lab.payment["id"] = "early"

    async def handler(request):
        if request.method == "POST":
            lab.payment["metadata"] = json.loads(request.content)["metadata"]
            closed.set()
            await release.wait()
            return httpx.Response(200, json={**lab.payment, "status": "pending", "paid": False})
        return await lab.serve(request)

    lab.handler = handler
    task = asyncio.create_task(lab.apps.create_payment.execute(
        telegram_id=TELEGRAM, tariff_id=lab.tariff, provider="yookassa", idempotency_key="early",
    ))
    try:
        await asyncio.wait_for(closed.wait(), 5)
        event_id = await lab.save(await lab.gateway.read_payment("early"))
        assert (await lab.process(event_id))["status"] == "pending"
        lab.queue.enqueue.reset_mock()
    finally:
        release.set()
    await task
    assert lab.queue.enqueue.await_args_list == [call(JobName.PROCESS_PAYMENT_EVENT, event_id)]
    await lab.process(event_id)
    assert await lab.scalar("SELECT count(*) FROM subscription_periods WHERE is_paid") == 1
    assert await lab.scalar("SELECT count(*) FROM payment_cases WHERE status='open'") == 0


async def test_polling_requires_explicit_activation(engine, test_clock, monkeypatch):
    lab = await PaymentLab(engine, test_clock, monkeypatch).seed()
    assert (await lab.apps.reconcile_payments.execute())["status"] == "disabled"
    assert not lab.requests
