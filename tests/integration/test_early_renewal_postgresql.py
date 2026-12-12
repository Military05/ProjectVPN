"""SUB-01. Exercise both issuance paths against a stateful, local panel model.

The model stores only HTTP writes from the application. Its expiry decision is
not a real network connectivity check. The acceptance assertions intentionally
remain red on BASE-02 until the effective term is propagated end to end.
"""
from __future__ import annotations

import asyncio
import json
import os
from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from arq.connections import RedisSettings, create_pool
from arq.jobs import Job
from arq.worker import Worker
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from shop_bot.application.job_names import JobName
from shop_bot.apps.api.routes.bot_queries import dashboard_endpoint
from shop_bot.apps.bot.handlers import _home_screen
from shop_bot.apps.node_agent import main as agent
from shop_bot.apps.worker import main as worker_main
from shop_bot.apps.worker.main import WorkerSettings, run_startup_recovery
from shop_bot.bootstrap import container as bootstrap
from shop_bot.core.config import Settings
from shop_bot.infrastructure import xui
from shop_bot.infrastructure.messaging.arq_queue import ArqJobQueue
from shop_bot.infrastructure.nodes import client as node_client
from shop_bot.infrastructure.panel.adapter import XuiPanelAdapter
from shop_bot.infrastructure.persistence.sqlalchemy.uow import SqlAlchemyUnitOfWork

pytestmark = [
    pytest.mark.postgresql,
    pytest.mark.asyncio,
    pytest.mark.skipif(not os.getenv("REDIS_URL"), reason="set REDIS_URL for renewal delivery"),
]

START = datetime(2027, 1, 1, tzinfo=UTC)
RENEW = datetime(2027, 1, 21, tzinfo=UTC)
OLD_END = datetime(2027, 1, 31, tzinfo=UTC)
NEW_END = datetime(2027, 3, 2, tzinfo=UTC)
TELEGRAM_ID = 700000101


class PanelModel:
    """Capture expiryTime from the actual adapter, independently of PostgreSQL."""

    def __init__(self, clock, delayed: bool) -> None:
        self.clock = clock
        self.clients = {}
        self.writes = []
        self.unexpected = []
        self.pending = asyncio.Event()
        self.release = asyncio.Event()
        if not delayed:
            self.release.set()

    async def handle(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "panel.invalid"
        path = request.url.path
        if request.method == "POST" and path == "/login":
            return httpx.Response(200, json={"success": True})
        if request.method == "GET" and path == "/panel/api/inbounds/get/1":
            inbound = {"id": 1, "settings": {"clients": list(self.clients.values())}}
            return httpx.Response(200, json={"success": True, "obj": inbound})
        if request.method == "POST" and path == "/panel/api/inbounds/addClient":
            payload = json.loads(request.content)
            assert payload["id"] == 1
            client, = json.loads(payload["settings"])["clients"]
            assert client["id"] not in self.clients
            self.clients[client["id"]] = client
            self.writes.append({"time": self.clock(), "action": "create", **client})
            self.pending.set()
            await asyncio.wait_for(self.release.wait(), timeout=8)
            return httpx.Response(200, json={"success": True})
        if request.method == "POST" and path.startswith("/panel/api/inbounds/updateClient/"):
            payload = json.loads(request.content)
            assert payload["id"] == 1
            client, = json.loads(payload["settings"])["clients"]
            assert path.rsplit("/", 1)[-1] == client["id"]
            original = self.clients[client["id"]]
            assert client == {**original, "expiryTime": client["expiryTime"]}
            assert client["expiryTime"] != original["expiryTime"]
            self.clients[client["id"]] = client
            self.writes.append({"time": self.clock(), "action": "update", **client})
            return httpx.Response(200, json={"success": True})
        self.unexpected.append(f"{request.method} {path}")
        raise AssertionError(f"Unexpected panel operation {request.method} {path}")


def _local_http(module, transport, monkeypatch) -> None:
    # Patch just this module's transport. All requests stay in the test process.
    client = partial(httpx.AsyncClient, transport=transport, trust_env=False)
    monkeypatch.setattr(module, "httpx", SimpleNamespace(AsyncClient=client, HTTPStatusError=httpx.HTTPStatusError))


async def _seed(engine, settings, via_agent, user_id):
    async with SqlAlchemyUnitOfWork(engine) as uow:
        assert await uow.users.claim_telegram_id_contact(user_id, TELEGRAM_ID)
        tariff = await uow.admin.create_tariff("30 days", 9900, "RUB", 30, None)
        server = await uow.servers.create_server("test", "example.invalid")
        node_id = None
        if via_agent:
            node = await uow.nodes.create_node(
                node_key=settings.node_agent_node_key, display_name="Test", api_base_url="https://agent.invalid",
            )
            node_id = node["node_id"]
            await uow.nodes.create_credential(
                node_id=node_id, key_id=settings.node_agent_key_id, shared_secret=settings.node_agent_shared_secret,
            )
        await uow.servers.create_server_endpoint(
            server_id=server["server_id"], protocol="vless", port=443, node_id=node_id, local_inbound_id="1",
        )
        return tariff["tariff_id"]


async def _observe(container, settings, panel, clock, stage):
    dashboard = await dashboard_endpoint(TELEGRAM_ID, container)
    subscription = dashboard.subscription
    profile = dashboard.vpn_configuration
    screen, _ = _home_screen(dashboard)
    async with container.engine.connect() as conn:
        async def rows(sql):
            return [dict(row) for row in (await conn.execute(text(sql))).mappings()]

        periods = await rows("""
            SELECT subscription_id, payment_order_id, starts_at, expires_at, is_paid
            FROM subscription_periods ORDER BY starts_at
        """)
        configs = await rows("""
            SELECT vpn_configuration_id, server_endpoint_id, subscription_id, generation, client_uuid, status
            FROM vpn_configurations ORDER BY vpn_configuration_id
        """)
        payments = await rows("""
            SELECT payment_order_id, amount_minor FROM provider_transactions
            WHERE transaction_type='payment_paid' ORDER BY payment_order_id
        """)
        tasks = await rows("""
            SELECT 'node' AS path, node_task_id AS id, status, attempts, payload->>'expires_at' AS expires_at
            FROM node_tasks UNION ALL
            SELECT 'panel', panel_provision_task_id, status, attempts, payload->>'expires_at'
            FROM panel_provision_tasks
        """)
    inbound = await xui.XuiClient(settings).get_inbound(inbound_id=1)
    clients = inbound["settings"]["clients"]
    expiry = datetime.fromtimestamp(clients[0]["expiryTime"] / 1000, UTC) if len(clients) == 1 else None
    return {
        "stage": stage, "at": clock(), "periods": periods, "profiles": configs,
        "transactions": payments, "tasks": tasks, "client_count": len(clients),
        "panel_client": clients[0]["id"] if len(clients) == 1 else None,
        "panel_until": expiry, "model_allows_access": expiry is not None and clock() < expiry,
        "panel_writes": len(panel.writes), "screen": screen,
        "current_period_until": subscription.expires_at if subscription else None,
        "display_until": (getattr(subscription, "access_until", None) or subscription.expires_at)
                         if subscription else None,
        "dashboard_profile_id": profile.vpn_configuration_id if profile else None,
    }


@pytest.mark.parametrize("route", ["panel", "node"])
@pytest.mark.parametrize("timing", ["active", "in_flight", "same_day"])
async def test_early_renewal(
    route: str, timing: str, engine: AsyncEngine, test_clock, customer_factory, checkout_factory,
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Same tariff, two orders, one client, then a replay of the second event."""
    test_clock.now = START
    via_agent = route == "node"
    overlap = timing != "active"
    settings = Settings(
        _env_file=None, app_env="dev", payment_default_provider="dummy", panel_mode="xui",
        node_agent_runtime_mode="xui", node_agent_inbound_id="1", node_agent_public_host="example.invalid",
        node_agent_shared_secret=uuid4().hex, node_agent_idempotency_db_path=str(tmp_path / "journal.sqlite"),
        xui_base_url="https://panel.invalid", xui_username="test", xui_password=uuid4().hex, xui_inbound_id=1,
        sentry_dsn=None, otel_exporter_otlp_endpoint=None,
    )
    panel = PanelModel(test_clock, overlap)
    _local_http(xui, httpx.MockTransport(panel.handle), monkeypatch)
    monkeypatch.setattr(bootstrap, "utcnow", test_clock)
    user_id = await customer_factory()
    tariff_id = await _seed(engine, settings, via_agent, user_id)
    queue_name = f"sub01-{uuid4().hex}"
    trace = {
        "route": route, "timing": timing, "jobs": [], "results": [], "user_id": user_id,
        "writes": panel.writes, "unexpected": panel.unexpected, "reconciliation": [],
    }
    snapshots = {}
    original_response = worker_main._legacy_response

    def record_result(job, payload):
        response = original_response(job, payload)
        trace["results"].append({"job": job.value, "at": test_clock(), "status": response.get("status")})
        return response

    monkeypatch.setattr(worker_main, "_legacy_response", record_result)
    async with AsyncExitStack() as stack:
        if via_agent:
            monkeypatch.setattr(agent, "get_settings", lambda: settings)
            for name in ("configure_logging", "setup_tracing", "setup_sentry", "instrument_fastapi"):
                monkeypatch.setattr(agent, name, lambda *args, **kwargs: None)
            app = agent.create_app()
            await stack.enter_async_context(app.router.lifespan_context(app))
            _local_http(node_client, httpx.ASGITransport(app=app), monkeypatch)

        redis = await create_pool(RedisSettings.from_dsn(os.environ["REDIS_URL"]))
        queue = ArqJobQueue(redis, queue_name=queue_name)
        services, queries = bootstrap._build_application_services(
            settings=settings, engine=engine, payment_registry=None,
            panel_adapter=XuiPanelAdapter(settings), job_queue=queue,
        )
        container = SimpleNamespace(
            engine=engine, uow=lambda: SqlAlchemyUnitOfWork(engine),
            applications=services, queries=queries, job_queue=queue,
        )

        async def refresh():
            if via_agent:
                assert (await services.sync_node_status.execute(node_id=1))["synced"] == 1

        async def observe(stage):
            snapshots[stage] = await _observe(container, settings, panel, test_clock, stage)

        async def buy():
            event = await checkout_factory(user_id=user_id, tariff_id=tariff_id)
            await queue.enqueue(JobName.PROCESS_PAYMENT_EVENT, event["payment_event_id"])
            return event["payment_event_id"]

        async def before(ctx):
            info = await Job(ctx["job_id"], redis, _queue_name=queue_name).info()
            ctx["name"] = info.function
            ctx["renewal_plan"] = (
                info.function == JobName.PROVISION_SUBSCRIPTION
                and panel.pending.is_set() and "post_payment" not in snapshots
            )
            if ctx["renewal_plan"]:
                await observe("post_payment")
            if (timing == "in_flight" and test_clock() == START
                    and info.function in (JobName.DISPATCH_NODE_TASK, JobName.DISPATCH_PANEL_PROVISION_TASK)):
                # Hold delivery before the first claim. No 20-day lease or timeout.
                await observe("before_first_dispatch")
                test_clock.now = RENEW
                await refresh()
            trace["jobs"].append({"start": info.function, "at": test_clock(), "args": info.args})

        async def after(ctx):
            trace["jobs"].append({"finish": ctx["name"], "at": test_clock()})
            if ctx["renewal_plan"]:
                await observe("post_plan")
                panel.release.set()

        worker = Worker(
            functions=WorkerSettings.functions, redis_pool=redis, queue_name=queue_name, ctx={"container": container},
            burst=True, max_jobs=2, poll_delay=0.01, handle_signals=False, keep_result=0,
            on_job_start=before, after_job_end=after, log_results=False,
        )
        stack.push_async_callback(worker.close)

        async def drain():
            await asyncio.wait_for(worker.async_run(), timeout=15)
            assert worker.jobs_failed == 0 and not await redis.zcard(queue_name)

        async def reconcile():
            await refresh()
            recovery = await run_startup_recovery(container)
            outcome = await services.reconcile_subscriptions.execute()
            trace["reconciliation"].append({"at": test_clock(), "recovery": recovery, "result": outcome})
            assert outcome["status"] == "completed" and not outcome["enqueue_failures"]
            await drain()

        await refresh()
        first_id = await buy()
        if overlap:
            async with asyncio.TaskGroup() as group:
                group.create_task(drain())
                await asyncio.wait_for(panel.pending.wait(), timeout=5)
                await observe("initial")
                if timing == "same_day":
                    test_clock.advance(seconds=5)
                second_id = await buy()
        else:
            await drain()
            await observe("initial")
            test_clock.now = RENEW
            await refresh()
            second_id = await buy()
            await drain()

        await observe("renewed")
        await queue.enqueue(JobName.PROCESS_PAYMENT_EVENT, second_id)
        await drain()
        await observe("replayed")
        test_clock.now = RENEW
        await reconcile()
        await observe("jan21")
        for stage, moment in [
            ("before_boundary", OLD_END - timedelta(seconds=1)),
            ("boundary", OLD_END), ("after_boundary", OLD_END + timedelta(seconds=1)),
            ("last_paid_second", NEW_END - timedelta(seconds=1)),
        ]:
            test_clock.now = moment
            await reconcile()
            await observe(stage)

        trace.update(
            snapshots=snapshots, events=[first_id, second_id],
            jobs_complete=worker.jobs_complete, jobs_failed=worker.jobs_failed,
        )
        report = tmp_path / f"sub01-{route}-{timing}.json"
        report.write_text(json.dumps(trace, indent=2, default=str, ensure_ascii=False) + "\n")

    assert not panel.unexpected
    _assert_renewal(snapshots, overlap)


def _assert_renewal(samples: dict, overlap: bool) -> None:
    initial = samples["initial"]
    assert len(initial["periods"]) == 1 and initial["panel_until"] == OLD_END
    assert initial["tasks"][0]["status"] == ("in_progress" if overlap else "succeeded")
    assert len(samples["post_payment"]["periods"]) == 2
    assert samples["post_payment"]["periods"] == samples["post_plan"]["periods"] == samples["renewed"]["periods"]
    if overlap:
        assert samples["post_plan"]["tasks"][0]["status"] == "in_progress"
    assert samples["renewed"]["periods"] == samples["replayed"]["periods"]
    assert samples["renewed"]["transactions"] == samples["replayed"]["transactions"]
    profile, = initial["profiles"]
    failures = []
    for stage in ("renewed", "replayed", "jan21", "before_boundary", "boundary", "after_boundary", "last_paid_second"):
        row = samples[stage]
        first, second = row["periods"]
        assert first["is_paid"] and second["is_paid"]
        assert first["payment_order_id"] != second["payment_order_id"]
        assert first["starts_at"] == START and first["expires_at"] == second["starts_at"] == OLD_END
        assert second["expires_at"] == NEW_END and NEW_END - samples["jan21"]["at"] == timedelta(days=40)
        assert [p["payment_order_id"] for p in row["transactions"]] == [
            first["payment_order_id"], second["payment_order_id"],
        ]
        assert [p["amount_minor"] for p in row["transactions"]] == [9900, 9900]
        current, = row["profiles"]
        assert current["status"] == "active"
        for key in ("subscription_id", "client_uuid", "server_endpoint_id", "vpn_configuration_id", "generation"):
            assert current[key] == profile[key]
        assert first["subscription_id"] == second["subscription_id"] == profile["subscription_id"]
        assert row["dashboard_profile_id"] == profile["vpn_configuration_id"]
        assert row["client_count"] == 1 and row["panel_client"] == str(profile["client_uuid"])
        if row["display_until"] != NEW_END or "02.03.2027" not in row["screen"]:
            failures.append(f"{stage} dashboard={row['display_until']}")
        if row["panel_until"] != NEW_END or not row["model_allows_access"]:
            failures.append(f"{stage} panel={row['panel_until']} allowed={row['model_allows_access']}")
    assert not failures, f"Expected coverage until {NEW_END}. " + " | ".join(failures)
