"""Bounded metrics and a private operation journal. No payloads, contact fields or URLs."""
from __future__ import annotations

import asyncio
import contextlib
import functools
import inspect
import logging
import os
import secrets
import sqlite3
import time
from collections.abc import AsyncIterator, Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from opentelemetry import trace
from prometheus_client import Counter, Gauge, Histogram

from shop_bot.core.config import Settings

logger = logging.getLogger(__name__)
operations = Counter("projectvpn_operations", "Completed operations", ("component", "operation", "result"))
duration = Histogram("projectvpn_operation_seconds", "Operation duration", ("component", "operation"),
                     buckets=(.005, .02, .1, .25, .5, 1, 2, 5, 10, 30, 60, 120, 300))
effects = Counter("projectvpn_effects", "Business outcomes observed", ("kind",))
waiting = Histogram("projectvpn_delivery_wait_seconds", "Seconds from eligibility to first ready access",
                    buckets=(1, 5, 15, 30, 60, 120, 300, 900, 1800, 3600, 21600, 86400))
success = Gauge("projectvpn_job_last_success_seconds", "Last successful background run in Unix seconds", ("task",))
dropped = Counter("projectvpn_telemetry_errors", "Telemetry writes that could not be completed")
_FIELDS = frozenset({"order_id", "event_id", "period_id", "subscription_id", "configuration_id",
                     "node_task_id", "panel_task_id", "expiry_task_id"})
_KINDS = frozenset({"payment", "refund", "issued", "renewal", "duplicate", "reservation_rejected",
                    "transition", "delivery_waiting", "retry", "payment_rejected"})
_SUCCESS = frozenset({"completed", "processed", "confirmed", "active", "provisioned", "revoked",
                      "succeeded", "updated", "ok", "already_exists", "already_revoked", "applied",
                      "synced", "unchanged", "not_found_treated_as_success", "already_active", "success"})
_PENDING = frozenset({"pending", "accepted", "queued", "waiting_for_node_capacity", "in_progress", "scheduled",
                      "retry_scheduled", "node_unavailable", "cleanup_required", "reselect", "provisioning"})
_SKIPPED = frozenset({"ignored", "cancelled", "disabled", "ended", "expired", "no_current_access",
                      "skipped_current_access", "stale_attempt", "already_running", "missing"})
_COLUMNS = ("at", "component", "operation", "revision", "result", "elapsed_ms", "trace_id", "effect", *sorted(_FIELDS))


@dataclass(slots=True)
class Activity:
    identifiers: dict[str, int] = field(default_factory=dict)
    outcomes: list[tuple[str, dict[str, int], float | None]] = field(default_factory=list)
    status: str = "ok"


_current: ContextVar[Activity | None] = ContextVar("operation_activity", default=None)


def link(**fields: int | None) -> None:
    activity = _current.get()
    if activity is not None:
        activity.identifiers.update({
            k: v for k, v in fields.items() if k in _FIELDS and type(v) is int and 0 < v < 2**63
        })


def current_order() -> int | None:
    activity = _current.get()
    return activity.identifiers.get("order_id") if activity else None


def effect(kind: str, *, wait_seconds: float | None = None) -> None:
    activity = _current.get()
    if activity is not None and kind in _KINDS:
        activity.outcomes.append((kind, activity.identifiers.copy(), wait_seconds))


def set_result(value: str) -> None:
    if activity := _current.get():
        activity.status = value


def _result(value: str) -> str:
    if value in _SUCCESS:
        return "ok"
    if value in _PENDING:
        return "waiting"
    if value in _SKIPPED:
        return "skipped"
    if value in ("rejected", "denied", "invalid", "conflict"):
        return "rejected"
    return "error"


def private_file(path: Path) -> None:
    # Each process opens only for a bounded transaction. Shared files require a local volume.
    if not path.is_absolute() or path.is_symlink() or not path.parent.is_dir():
        raise ValueError("Invalid local operation log")
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
    os.close(fd)
    if not path.is_file() or (os.name == "posix" and path.stat().st_mode & 0o077):
        raise ValueError("Operation log must be private")


def _write(path: Path, rows: list[dict[str, Any]], days: int) -> None:
    private_file(path)
    with contextlib.closing(sqlite3.connect(path, timeout=.25)) as db, db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("""
            CREATE TABLE IF NOT EXISTS operations (
                at REAL NOT NULL, component TEXT NOT NULL, operation TEXT NOT NULL, revision TEXT NOT NULL,
                result TEXT NOT NULL, elapsed_ms INTEGER NOT NULL, trace_id TEXT, effect TEXT,
                order_id INTEGER, event_id INTEGER, period_id INTEGER, subscription_id INTEGER,
                configuration_id INTEGER, node_task_id INTEGER, panel_task_id INTEGER, expiry_task_id INTEGER
            )
        """)
        db.execute("CREATE INDEX IF NOT EXISTS operations_order ON operations(order_id, at)")
        db.execute("CREATE INDEX IF NOT EXISTS operations_event ON operations(event_id)")
        db.execute("CREATE INDEX IF NOT EXISTS operations_at ON operations(at)")
        db.executemany(
            "INSERT INTO operations(" + ",".join(_COLUMNS) + ") VALUES(" + ",".join("?" for _ in _COLUMNS) + ")",
            [tuple(row.get(k) for k in _COLUMNS) for row in rows],
        )
        db.execute("""
            DELETE FROM operations WHERE rowid IN
            (SELECT rowid FROM operations WHERE at < ? ORDER BY at LIMIT 500)
        """, (time.time() - days * 86400,))


def _history(path: Path, days: int, order_id: int) -> list[dict[str, Any]]:
    if not path.is_absolute() or not path.is_file() or path.is_symlink():
        return []
    cutoff = time.time() - days * 86400
    with contextlib.closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=.3)) as db:
        db.row_factory = sqlite3.Row
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='operations'").fetchone():
            return []
        rows = db.execute("""
            SELECT * FROM operations WHERE at >= ? AND (order_id = ? OR
             (order_id IS NULL AND event_id IN
              (SELECT event_id FROM operations WHERE order_id = ? AND event_id IS NOT NULL AND at >= ?)))
            ORDER BY at DESC,rowid DESC LIMIT 200
        """, (cutoff, order_id, order_id, cutoff)).fetchall()
    return [{key: row[key] for key in _COLUMNS if row[key] is not None} for row in reversed(rows)]


async def history(settings: Settings, order_id: int) -> dict[str, Any]:
    path = settings.ops_log_path
    enabled = settings.ops_enabled and bool(path)
    try:
        rows = await asyncio.to_thread(_history, Path(path), settings.ops_retention_days, order_id) if enabled else []
    except (OSError, sqlite3.Error):
        return {"available": False, "records": []}
    return {"available": enabled, "records": rows, "retention_days": settings.ops_retention_days}


async def _finish(
    settings: Settings, activity: Activity, component: str, operation: str,
    elapsed: float, trace_id: str | None, raised: bool,
) -> None:
    result = "error" if raised else _result(activity.status)
    operations.labels(component, operation, result).inc()
    duration.labels(component, operation).observe(elapsed)
    if component == "worker" and result == "ok":
        success.labels(operation).set_to_current_time()
    outcomes = [] if raised else activity.outcomes
    for kind, _, seconds in outcomes:
        effects.labels(kind).inc()
        if seconds is not None:
            waiting.observe(max(0, seconds))
    # Avoid journalling high-frequency successful polls without order context.
    if not settings.ops_log_path or (not outcomes and not activity.identifiers and result == "ok"):
        return
    row = {
        "at": time.time(), "component": component, "operation": operation,
        "revision": settings.ops_revision, "result": result,
        "elapsed_ms": round(elapsed * 1000), "trace_id": trace_id,
    }
    records = [{**row, **ids, "effect": kind} for kind, ids, _ in outcomes]
    if records and activity.identifiers.get("order_id") and not any(
        item.get("order_id") == activity.identifiers["order_id"] for item in records
    ):
        records.append({**row, **activity.identifiers})
    await asyncio.to_thread(_write, Path(settings.ops_log_path), records or [{**row, **activity.identifiers}],
                            settings.ops_retention_days)


@contextlib.asynccontextmanager
async def observe(settings: Settings, component: str, operation: str) -> AsyncIterator[None]:
    if getattr(settings, "ops_enabled", False) is not True:
        yield
        return
    activity = Activity()
    token = _current.set(activity)
    started, raised, identifier = time.monotonic(), False, None
    try:
        tracer = trace.get_tracer("shop_bot.operations")
        with tracer.start_as_current_span(
            "projectvpn." + operation, record_exception=False, set_status_on_exception=False,
        ) as span:
            context = span.get_span_context()
            identifier = format(context.trace_id, "032x") if context.is_valid else None
            try:
                yield
            except BaseException:
                raised = True
                raise
            finally:
                for key, value in activity.identifiers.items():
                    span.set_attribute("projectvpn." + key, str(value))
                span.set_attribute("projectvpn.result", "error" if raised else _result(activity.status))
    finally:
        _current.reset(token)
        try:
            await _finish(settings, activity, component, operation, time.monotonic() - started, identifier, raised)
        except Exception as exc:
            dropped.inc()
            logger.warning("telemetry_write_unavailable error=%s", type(exc).__name__)


def worker_job(fn: Callable[..., Any]) -> Callable[..., Any]:
    name = fn.__name__.removesuffix("_job")
    signature = inspect.signature(fn)

    @functools.wraps(fn)
    async def wrapped(ctx: dict, *args: Any, **kwargs: Any) -> Any:
        settings = getattr(ctx.get("container"), "settings", None)
        if getattr(settings, "ops_enabled", False) is not True:
            return await fn(ctx, *args, **kwargs)
        async with observe(settings, "worker", name):
            fields = signature.bind(ctx, *args, **kwargs).arguments
            link(order_id=fields.get("order_id"), event_id=fields.get("payment_event_id"),
                 subscription_id=fields.get("subscription_id"), configuration_id=fields.get("vpn_configuration_id"),
                 node_task_id=fields.get("node_task_id"), panel_task_id=fields.get("panel_task_id"),
                 expiry_task_id=fields.get("task_id"))
            result = await fn(ctx, *args, **kwargs)
            if isinstance(result, Mapping):
                if "status" in result:
                    set_result(str(result["status"]))
                link(subscription_id=result.get("subscription_id"), configuration_id=result.get("vpn_configuration_id"),
                     node_task_id=result.get("node_task_id"), panel_task_id=result.get("panel_task_id"))
            return result
    return wrapped


class OperationMiddleware:
    """Only registered paths may create metric labels."""
    routes = {
        "/bot/orders": ("api", "checkout"), "/yookassa/webhook": ("api", "webhook"),
        "/agent/clients/provision": ("agent", "provision"), "/agent/clients/revoke": ("agent", "revoke"),
        "/agent/clients/update": ("agent", "update_expiry"), "/agent/clients/expiry": ("agent", "read_expiry"),
    }

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        path = scope.get("path", "")
        if scope["type"] == "http" and path.rstrip("/") == "/metrics":
            settings = getattr(scope["app"].state, "settings", None)
            file = getattr(settings, "ops_metrics_token_file", "")
            if file:
                try:
                    token = (await asyncio.to_thread(Path(file).read_bytes)).strip()
                except OSError:
                    token = b""
                value = dict(scope.get("headers", ())).get(b"authorization", b"")
                if len(token) < 32 or not secrets.compare_digest(value, b"Bearer " + token):
                    await send({"type": "http.response.start", "status": 401, "headers": []})
                    await send({"type": "http.response.body", "body": b""})
                    return
        route = ("api", "webhook") if path.startswith("/webhooks/") else self.routes.get(path)
        if scope["type"] != "http" or scope.get("method") != "POST" or not route:
            return await self.app(scope, receive, send)
        settings = getattr(scope["app"].state, "settings", None)

        async def capture(message: dict) -> None:
            if message["type"] == "http.response.start":
                status = message["status"]
                if status >= 400:
                    set_result("rejected" if status < 500 else "error")
            await send(message)

        async with observe(settings, *route):
            await self.app(scope, receive, capture)
