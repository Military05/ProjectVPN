from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio

from payment_lab import PaymentLab
from shop_bot.application.use_cases import scan_refunds
from shop_bot.apps.worker.main import WorkerSettings, scan_refunds_job

pytestmark = [pytest.mark.postgresql, pytest.mark.asyncio]


@pytest_asyncio.fixture
async def lab(engine, test_clock, monkeypatch):
    test_clock.advance(hours=1)
    lab = await PaymentLab(engine, test_clock, monkeypatch, payment_refund_scan_enabled=True).seed()
    await lab.pay()
    lab.queue.reset_mock()
    return lab


async def test_page_transaction_crash_restart_with_same_filters_and_overlapping_duplicates(lab, monkeypatch):
    assert any(job.coroutine == scan_refunds_job for job in WorkerSettings.cron_jobs)
    original = scan_refunds.record_payment
    first, second = lab.refunds["items"]
    windows = []

    async def page(request):
        assert request.method == "GET" and request.url.path == "/v3/refunds"
        query = dict(request.url.params)
        cursor = query.pop("cursor", None)
        windows.append(query)
        data = {"items": [first, second], "next_cursor": "p2"} if not cursor else {"items": [first]}
        return httpx.Response(200, json=data)

    async def crash(uow, event, **options):
        if event.provider_refund_id == second["id"]:
            raise RuntimeError("interrupted during page")
        return await original(uow, event, **options)

    lab.handler = page
    service = lab.apps.scan_refunds
    with monkeypatch.context() as patch:
        patch.setattr(scan_refunds, "record_payment", crash)
        with pytest.raises(RuntimeError, match="during page"):
            await service.execute()
    assert await lab.scalar("SELECT count(*) FROM payment_events WHERE event_type='refund.succeeded'") == 0
    assert await lab.scalar("SELECT page_cursor FROM payment_refund_scans") is None
    assert (await service.execute())["pages"] == 0
    lab.queue.enqueue.assert_not_awaited()
    lab.clock.advance(seconds=90)
    result = await service.execute(pages=1)
    assert result == {"status": "ok", "pages": 1, "events": 2}
    assert await lab.scalar("SELECT page_cursor FROM payment_refund_scans") == "p2"
    assert await lab.scalar("SELECT completed_until FROM payment_refund_scans") is None
    await asyncio.gather(*(lab.process(args.args[1]) for args in lab.queue.enqueue.await_args_list))
    lab.clock.advance(seconds=2)
    result = await scan_refunds_job({"container": SimpleNamespace(applications=lab.apps)})
    assert result["pages"] == 1 and result["events"] == 0
    assert windows[0] == windows[1] == windows[2]
    assert await lab.scalar("SELECT page_cursor FROM payment_refund_scans") is None
    assert await lab.scalar("SELECT completed_until FROM payment_refund_scans") is not None
    assert (await service.execute())["pages"] == 0
    lab.clock.advance(minutes=11)
    assert (await service.execute())["events"] == 0
    assert windows[3]["created_at.gte"] < windows[2]["created_at.lt"] < windows[3]["created_at.lt"]
    assert await lab.scalar("SELECT count(*) FROM payment_effects WHERE kind='refund_succeeded'") == 2
    assert await lab.scalar("SELECT is_paid FROM subscription_periods") is False
    assert await lab.scalar("SELECT count(*) FROM payment_cases") == 0


async def test_failed_page_retries_only_the_frozen_window_and_recovers_expired_cursor(lab):
    observed = []

    async def handler(request):
        query = dict(request.url.params)
        observed.append(query.pop("cursor", None))
        if len(observed) == 1:
            return httpx.Response(200, json={"items": [], "next_cursor": "p2"})
        if len(observed) == 2:
            return httpx.Response(503)
        if len(observed) == 3:
            return httpx.Response(400)
        return httpx.Response(200, json={"items": []})

    lab.handler = handler
    service = lab.apps.scan_refunds
    assert (await service.execute())["status"] == "temporary"
    assert await lab.scalar("SELECT page_cursor FROM payment_refund_scans") == "p2"
    lab.clock.advance(seconds=61)
    assert (await service.execute())["status"] == "invalid_cursor"
    assert await lab.scalar("SELECT page_cursor FROM payment_refund_scans") is None
    assert await lab.scalar("SELECT completed_until FROM payment_refund_scans") is None
    lab.clock.advance(minutes=3)
    assert (await service.execute())["status"] == "ok"
    assert observed == [None, "p2", "p2", None]
    assert len({r.url.params["created_at.lt"] for r in lab.requests if r.url.path == "/v3/refunds"}) == 1


async def test_stale_scan_cannot_advance_cursor_or_save_its_events(lab):
    entered, release = asyncio.Event(), asyncio.Event()

    async def handler(request):
        if not entered.is_set():
            entered.set()
            await release.wait()
            return httpx.Response(200, json=lab.refunds)
        return httpx.Response(200, json={"items": []})

    lab.handler = handler
    service = lab.apps.scan_refunds
    first = asyncio.create_task(service.execute())
    try:
        await asyncio.wait_for(entered.wait(), 4)
        assert (await service.execute())["pages"] == 0
        lab.clock.advance(seconds=90)
        assert (await service.execute())["pages"] == 1
    finally:
        release.set()
    assert (await first)["status"] == "stale"
    assert await lab.scalar("SELECT page_cursor FROM payment_refund_scans") is None
    assert await lab.scalar("SELECT count(*) FROM payment_events") == 1
