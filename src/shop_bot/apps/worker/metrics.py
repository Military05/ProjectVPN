"""Worker metrics use bounded categories and aggregate snapshots from PostgreSQL."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from prometheus_client import Gauge, start_http_server

from shop_bot.core.telemetry import dropped, effects, operations

logger = logging.getLogger(__name__)
control_enabled = Gauge("projectvpn_sales_control_enabled", "Capacity admission enabled")
snapshot_time = Gauge("projectvpn_snapshot_seconds", "Unix time of most recent complete operating snapshot")
waiting = Gauge("projectvpn_waiting_orders", "Settled orders awaiting access")
oldest = Gauge("projectvpn_oldest_wait_seconds", "Time since oldest delivery became due")
seats = Gauge("projectvpn_seats", "Capacity grouped once per distinct node", ("kind",))
pools = Gauge("projectvpn_pools", "Pools by admission state", ("state",))
age = Gauge("projectvpn_node_observation_age_seconds", "Age of oldest node observation")
mismatches = Gauge("projectvpn_expiry_mismatches", "Client expiration differences in XUI")
refunds = Gauge("projectvpn_stalled_refunds", "Received refund confirmations not processed in five minutes")
overdue = Gauge("projectvpn_overdue_cases", "Overdue unresolved finance cases")
notices = Gauge("projectvpn_uncertain_notices", "Notifications requiring manual confirmation")
_STATES = ("open", "full", "unverified", "stale", "offline", "maintenance", "stabilizing")


def start(ctx: dict[str, Any]) -> None:
    settings = getattr(ctx["container"], "settings", None)
    if getattr(settings, "ops_enabled", False) is True and settings.ops_worker_metrics_port:
        for name in ("payment", "refund", "issued", "renewal", "duplicate", "payment_rejected", "retry"):
            effects.labels(name).inc(0)
        for job in ("dispatch_panel_provision_task", "dispatch_node_task", "provision_subscription"):
            operations.labels("worker", job, "error").inc(0)
        try:
            ctx["metrics_listener"] = start_http_server(
                port=settings.ops_worker_metrics_port, addr=settings.ops_worker_metrics_host,
            )
        except OSError as exc:
            dropped.inc()
            logger.warning("metrics_listener_unavailable error=%s", type(exc).__name__)


async def stop(ctx: dict[str, Any]) -> None:
    if listener := ctx.pop("metrics_listener", None):
        server, thread = listener
        await asyncio.to_thread(server.shutdown)
        server.server_close()
        await asyncio.to_thread(thread.join, 2)


async def snapshot(container: Any) -> None:
    if not container.settings.ops_enabled:
        return
    try:
        async with asyncio.timeout(5):
            control = container.applications.capacity_control
            stock = await control.overview()
            async with container.uow() as uow:
                stats = await uow.capacity.operating_health(stock["as_of"])
                message_counts = (await uow.notifications.counts()
                                  if container.settings.customer_messages_enabled else {})
        items = stock["pools"]
        control_enabled.set(int(stock["enabled"] and not stock["sales_paused"]))
        for key in ("free", "occupied", "held"):
            seats.labels(key).set(sum(row[key] for row in items))
        for state in _STATES:
            pools.labels(state).set(sum(row["state"] == state for row in items))
        observed = [(stock["as_of"] - row["checked_at"]).total_seconds()
                    for row in items if row["pool_id"] and row["checked_at"]]
        age.set(max(0, max(observed)) if observed else float("nan"))
        waiting.set(stats["waiting"])
        oldest.set(max(0, stats["oldest"]))
        mismatches.set(stats["expiry_mismatches"])
        refunds.set(stats["stalled_refunds"])
        notices.set(message_counts.get("uncertain", 0) if container.settings.customer_messages_enabled else stats["uncertain_notices"])
        overdue.set(stats["overdue_cases"])
        snapshot_time.set_to_current_time()
    except Exception as exc:
        # A bad observation must not roll back a payment or block the next delivery.
        dropped.inc()
        logger.warning("operation_snapshot_unavailable error=%s", type(exc).__name__)
