from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio

from payment_lab import EXTERNAL, PaymentLab
from shop_bot.application.job_names import JobName
from shop_bot.apps.api.main import create_app
from shop_bot.apps.worker.main import WorkerSettings, review_finance_job

pytestmark = [pytest.mark.postgresql, pytest.mark.asyncio]


@pytest_asyncio.fixture
async def session(engine, test_clock, monkeypatch):
    lab = await PaymentLab(engine, test_clock, monkeypatch, payment_reconciliation_enabled=True,
                           payment_reports_enabled=True).seed()
    lab.payment["captured_at"] = lab.clock().isoformat()
    app = create_app(lab.settings)
    app.state.container = SimpleNamespace(applications=lab.apps)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
        headers={"X-Admin-Token": lab.settings.admin_api_token},
    ) as api:
        yield lab, api


async def open_case(lab):
    async with lab.uow() as uow:
        return await uow.finance.report(
            key=f"check:{lab.order}", kind="check_required", provider="yookassa", now=lab.clock(),
            order_id=lab.order, attempt_id=lab.attempt, payment_id=EXTERNAL, details={"reason": "temporary"},
        )


async def test_search_take_transfer_close_and_timeline_with_persistent_duty_alert(session):
    lab, api = session
    case_id = await open_case(lab)
    path = f"/admin/payment-cases/{case_id}"
    url = f"{path}/actions"
    assert (await api.get(path, headers={"X-Admin-Token": ""})).status_code == 401
    assert (await api.get(f"{path}9")).status_code == 404
    assert (await api.get("/admin/payment-cases", params={"q": "other"})).json() == []
    for query in (str(lab.order), EXTERNAL):
        rows = (await api.get("/admin/payment-cases", params={"q": query})).json()
        assert len(rows) == 1 and rows[0]["payment_case_id"] == case_id
    assigned = (await api.post(url, json={"action": "take", "operator": "alice"})).json()
    assert assigned["assignee"] == "alice"
    assert (await api.post(url, json={"action": "take", "operator": "bob"})).status_code == 409
    lab.clock.advance(minutes=31)
    assert await open_case(lab) == case_id
    assert any(job.coroutine == review_finance_job for job in WorkerSettings.cron_jobs)
    review = lab.apps.finance_review
    assert (await review.run_due())["alerts"] == 1
    assert (await review.run_due())["alerts"] == 0
    summary = (await api.get("/admin/payment-reports")).json()
    assert summary["alerted"] == summary["overdue"] == summary["active"] == 1
    active = (await api.get(path)).json()["case"]
    assert active["age_seconds"] == 1860 and active["due_at"] == assigned["due_at"]
    assert active["occurrences"] == 2 and active["assignee"] == "alice" and active["overdue"]
    transfer = {"action": "transfer", "assignee": "bob", "operator": "alice", "reason": "next shift"}
    assert (await api.post(url, json=transfer)).json()["assignee"] == "bob"
    assert (await api.post(url, json={"action": "close", "operator": "alice", "reason": "not mine"})).status_code == 409
    assert (await api.post(url, json={"action": "close", "operator": "bob"})).status_code == 422
    assert (await api.post(url, json={"action": "close", "operator": "bob", "reason": "resolved offline"})).is_success
    assert (await api.get("/admin/payment-cases")).json() == []
    assert (await api.get("/admin/payment-reports")).json()["alerted"] == 0
    history = (await api.get(path)).json()
    assert history["order"]["amount_minor"] == 1000 and history["case"]["resolution"] == "resolved offline"
    assert [r["action"] for r in history["timeline"] if "action" in r] == ["take", "alert", "transfer", "close"]
    assert "idempotency_key" not in repr(history)
    assert await lab.scalar("SELECT status FROM payment_orders") == "pending"
    assert await lab.scalar("SELECT count(*) FROM subscription_periods") == 0


async def test_retry_uses_the_same_attempt_and_only_provider_verification_can_settle(session):
    lab, api = session
    case_id = await open_case(lab)
    url = f"/admin/payment-cases/{case_id}/actions"
    assert (await api.post(url, json={"action": "take", "operator": "alice"})).is_success
    retry = {"action": "retry", "operator": "alice"}
    assert (await api.post(url, json=retry)).is_success
    assert (await api.post(url, json=retry)).status_code == 409
    lab.queue.enqueue.assert_awaited_once_with(JobName.RECONCILE_PAYMENTS, lab.order)
    assert await lab.scalar("SELECT status FROM payment_orders") == "pending"
    await lab.apps.reconcile_payments.execute(order_id=lab.order)
    assert await lab.scalar("SELECT status FROM payment_orders") == "pending"
    await lab.process(await lab.scalar("SELECT payment_event_id FROM payment_events"))
    assert await lab.scalar("SELECT status FROM payment_orders") == "paid"
    assert await lab.scalar("SELECT count(*) FROM subscription_periods") == 1
    assert await lab.scalar("SELECT count(*) FROM audit_events WHERE event_name='payment_manually_settled'") == 0
    result = (await api.get(f"/admin/payment-cases/{case_id}")).json()
    assert result["case"]["status"] == "closed" and result["check"]["last_reason"] == "paid"
    assert {"observation", "period", "order_paid", "payment_paid", "lookup"} <= {
        row["type"] for row in result["timeline"]
    }


async def test_daily_report_handles_duplicates_multiple_currencies_and_unknown_attempt(session):
    lab, api = session
    paid = await lab.gateway.read_payment(EXTERNAL)
    await lab.apply(paid)
    await lab.apply(replace(paid, event_key="other-delivery"))
    first, second = (await lab.gateway.list_refunds(provider_payment_id=EXTERNAL)).refunds
    await lab.apply(first)
    await lab.apply(replace(first, event_key="duplicate-refund"))
    await lab.apply(second)
    await lab.apply(replace(paid, event_key="unknown", provider_payment_id="unknown", currency="EUR"))
    assert await lab.scalar("SELECT count(*) FROM payment_cases WHERE status<>'closed'") == 1
    lab.clock.advance(days=1)
    service = lab.apps.finance_review
    runs = await asyncio.gather(service.run_due(), service.run_due())
    assert sum(r["reports"] for r in runs) == 1
    report, = (await api.get("/admin/payment-reports")).json()["reports"]
    rows = {(r["currency"], r["kind"]): r for r in report["totals"]}
    assert len(rows) == 3 and report["findings"] == 1
    for kind, count in (("payment_paid", 1), ("refund_succeeded", 2)):
        record = rows["RUB", kind]
        assert record["observed_count"] == record["booked_count"] == count
        assert record["observed_minor"] == record["booked_minor"] == 1000
    unknown = rows["EUR", "payment_paid"]
    assert unknown["observed_minor"] == 1000 and unknown["booked_minor"] == 0
    assert {row["kind"] for row in (await api.get("/admin/payment-cases")).json()} == {
        "unknown_attempt", "unbalanced_day",
    }
    assert (await service.run_due())["reports"] == 0
    assert await lab.scalar("SELECT count(*) FROM payment_reports") == 1


async def test_daily_anomalies_detect_lost_period_link_and_second_payment_without_reissuing(session):
    lab, api = session
    await lab.pay()
    await lab.add_attempt("second")
    paid = await lab.gateway.read_payment(EXTERNAL)
    await lab.apply(replace(paid, event_key="second", provider_payment_id="second"))
    async with lab.engine.begin() as conn:
        await conn.exec_driver_sql("UPDATE subscription_periods SET payment_order_id=NULL")
    lab.clock.advance(days=1)
    assert (await lab.apps.finance_review.run_due())["reports"] == 1
    cases = (await api.get("/admin/payment-cases")).json()
    assert sorted(row["kind"] for row in cases) == ["extra_payment", "missing_period", "period_without_basis"]
    assert await lab.scalar("SELECT count(*) FROM subscription_periods") == 1
    assert await lab.scalar("SELECT count(*) FROM payment_effects") == 2
    assert await lab.scalar("SELECT findings FROM payment_reports") == 3


async def test_manual_actions_have_a_request_id_and_are_safe_to_retry_after_lost_response(session):
    lab, api = session
    case_id = await open_case(lab)
    path = f"/admin/payment-cases/{case_id}/actions"
    request = {"operator": "alice", "action": "take", "request_id": "bd02997c-1c95-4939-ae77-1a587745ae24"}
    results = await asyncio.gather(*(api.post(path, json=request) for _ in range(5)))
    assert all(r.status_code == 200 for r in results)
    assert (await api.post(path, json={**request, "action": "retry"})).status_code == 409
    assert await lab.scalar("SELECT count(*) FROM payment_case_actions") == 1
    assert await lab.scalar("SELECT count(*) FROM audit_events WHERE event_name='finance_case_action'") == 1
    lab.clock.advance(hours=1)
    await asyncio.gather(*(lab.apps.finance_review.run_due() for _ in range(3)))
    assert await lab.scalar("SELECT count(*) FROM payment_duty_alerts") == 1


async def test_daily_independent_statement_detects_truly_missing_payment_and_deduplicates_pages(session):
    lab, api = session
    review = lab.apps.finance_review
    review.statement_gateway = lab.registry
    await lab.pay()
    lab.clock.advance(days=1)
    lab.requests.clear()

    async def serve(request):
        assert request.method == "GET"
        params = dict(request.url.params)
        assert params["status"] == "succeeded" and params["limit"] == "100"
        if request.url.path == "/v3/payments":
            assert params["captured_at.gte"] == "2026-12-12T00:00:00.000Z"
            assert params["captured_at.lt"] == "2026-12-13T00:00:00.000Z"
            if "cursor" not in params:
                return httpx.Response(200, json={"items": [lab.payment], "next_cursor": "p2"})
            assert params["cursor"] == "p2"
            return httpx.Response(200, json={"items": [lab.payment, {**lab.payment, "id": "missing"}]})
        assert request.url.path == "/v3/refunds" and params["created_at.gte"] == "2026-12-12T00:00:00.000Z"
        return httpx.Response(200, json={"items": lab.refunds["items"]})

    lab.handler = serve
    results = await asyncio.gather(review.run_due(), review.run_due())
    assert sum(r["reports"] for r in results) == 1
    assert len(lab.requests) == 3
    report, = (await api.get("/admin/payment-reports")).json()["reports"]
    assert report["statement_checked"] and report["findings"] == 2
    incoming, returned = report["totals"]
    assert incoming["statement_minor"] == 2000 and incoming["statement_count"] == 2
    assert incoming["observed_minor"] == incoming["booked_minor"] == 1000
    assert returned["statement_minor"] == 1000 and returned["statement_count"] == 2
    assert returned["observed_minor"] == returned["booked_minor"] == 0
    assert await lab.scalar("SELECT count(*) FROM payment_effects") == 1
    assert await lab.scalar("SELECT count(*) FROM payment_events") == 1
    assert await lab.scalar("SELECT is_paid FROM subscription_periods")


async def test_partial_provider_statement_never_seals_a_day_as_balanced(session):
    lab, api = session
    review = lab.apps.finance_review
    review.statement_gateway = lab.registry
    lab.clock.advance(days=1)
    failed = True

    async def serve(request):
        if request.url.path == "/v3/refunds" and failed:
            return httpx.Response(503)
        return httpx.Response(200, json={"items": []})

    lab.handler = serve
    assert (await review.run_due())["reports"] == 0
    assert await lab.scalar("SELECT count(*) FROM payment_reports") == 0
    assert await lab.scalar("SELECT kind FROM payment_cases") == "statement_unavailable"
    failed = False
    assert (await review.run_due())["reports"] == 0
    first = lab.clock().date() - timedelta(days=1)
    lab.clock.advance(days=1)
    assert (await review.run_due())["reports"] == 1
    assert (await lab.scalar("SELECT period_start FROM payment_reports")).date() == first
    assert (await review.run_due())["reports"] == 1
    assert (await lab.scalar("SELECT max(period_start) FROM payment_reports")).date() == first + timedelta(days=1)
    assert (await review.run_due())["reports"] == 0
    assert await lab.scalar("SELECT count(*) FROM payment_cases WHERE status<>'closed'") == 0


async def test_crash_during_first_statement_does_not_skip_day_or_hold_database_locks(session):
    lab, _ = session
    review = lab.apps.finance_review
    review.statement_gateway = lab.registry
    first = lab.clock().date()
    lab.clock.advance(days=1)
    fetching = asyncio.Event()

    async def hang(request):
        fetching.set()
        await asyncio.Event().wait()

    lab.handler = hang
    job = asyncio.create_task(review.run_due())
    try:
        await asyncio.wait_for(fetching.wait(), timeout=5)
        assert (await asyncio.wait_for(review.run_due(), timeout=5))["reports"] == 0
        assert (await lab.scalar("SELECT next_start FROM payment_report_cursor")).date() == first
    finally:
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
    assert await lab.scalar("SELECT count(*) FROM payment_reports") == 0
    lab.clock.advance(days=2)

    async def ready(request):
        return httpx.Response(200, json={"items": []})

    lab.handler = ready
    for i in range(3):
        assert (await review.run_due())["reports"] == 1
        assert (await lab.scalar("SELECT max(period_start) FROM payment_reports")).date() == first + timedelta(days=i)
    assert (await review.run_due())["reports"] == 0
    assert await lab.scalar("SELECT count(*) FROM payment_reports WHERE statement_checked") == 3
