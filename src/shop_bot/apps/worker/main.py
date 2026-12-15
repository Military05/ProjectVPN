from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from arq import cron
from arq.connections import RedisSettings
from arq.worker import func, run_worker

from shop_bot.application.commands.dispatch_node_task import dispatch_due_node_tasks, dispatch_node_task
from shop_bot.application.commands.dispatch_panel_provision_task import (
    dispatch_due_panel_provision_tasks,
    dispatch_panel_provision_task,
    recover_stale_panel_provision_tasks,
)
from shop_bot.application.commands.dispatch_panel_revoke_task import (
    dispatch_due_panel_revoke_tasks,
    dispatch_panel_revoke_task,
    recover_stale_panel_revoke_tasks,
)
from shop_bot.application.commands.dispatch_vpn_expiry import (
    dispatch_due_vpn_expiry, dispatch_vpn_expiry, recover_stale_vpn_expiry,
)
from shop_bot.application.commands.process_payment_event import process_payment_event
from shop_bot.application.commands.recover_stale_node_tasks import recover_stale_node_tasks
from shop_bot.application.commands.recover_payment_events import recover_payment_events
from shop_bot.application.commands.retire_node_journal_records import retire_node_journal_records
from shop_bot.application.commands.provision_vpn_configuration import provision_vpn_configuration
from shop_bot.application.commands.publish_outbox_events import publish_outbox_events
from shop_bot.application.commands.reconcile_subscriptions import reconcile_subscriptions
from shop_bot.application.commands.revoke_vpn_configuration import revoke_vpn_configuration
from shop_bot.application.commands.sync_expired_subscriptions import sync_expired_subscriptions
from shop_bot.application.commands.sync_node_status import sync_node_status
from shop_bot.application.job_names import JobName
from shop_bot.application.operation_result import OperationResult, OperationState
from shop_bot.bootstrap.container import build_container
from shop_bot.core.config import get_settings
from shop_bot.core.telemetry import worker_job
from shop_bot.apps.worker import metrics
from shop_bot.infrastructure.persistence.sqlalchemy.schema import assert_schema_at_head


logger = logging.getLogger(__name__)
STARTUP_RECOVERY_LIMIT = 100
LEGACY_PUBLISH_OUTBOX_JOB_NAME = "publish_outbox"


async def startup(ctx: dict) -> None:
    ctx["container"] = await build_container(include_arq_pool=True, service_name="shopbot-worker")
    try:
        await assert_schema_at_head(ctx["container"].engine)
        ctx["startup_recovery"] = await run_startup_recovery(ctx["container"])
        metrics.start(ctx)
    except BaseException:
        await shutdown(ctx)
        raise


async def run_startup_recovery(
    container: Any, *, limit: int = STARTUP_RECOVERY_LIMIT
) -> dict[str, Mapping[str, Any]]:
    """Recreate bounded Redis delivery from durable PostgreSQL intents."""

    return {
        "payment_events": await recover_payment_events(container, limit=limit),
        "stale_node_tasks": await recover_stale_node_tasks(container, limit=limit),
        "due_node_tasks": await dispatch_due_node_tasks(container, limit=limit),
        "stale_panel_provision_tasks": await recover_stale_panel_provision_tasks(
            container, limit=limit
        ),
        "due_panel_provision_tasks": await dispatch_due_panel_provision_tasks(
            container, limit=limit
        ),
        "stale_panel_revoke_tasks": await recover_stale_panel_revoke_tasks(
            container, limit=limit
        ),
        "due_panel_revoke_tasks": await dispatch_due_panel_revoke_tasks(
            container, limit=limit
        ),
        "stale_vpn_expiry": await recover_stale_vpn_expiry(container, limit=limit),
        "due_vpn_expiry": await dispatch_due_vpn_expiry(container, limit=limit),
    }


async def shutdown(ctx: dict) -> None:
    try:
        await metrics.stop(ctx)
    finally:
        container = ctx.pop("container", None)
        if container is not None:
            await container.close()


def _legacy_response(job: JobName, payload: Mapping[str, Any]) -> dict[str, Any]:
    result = OperationResult.from_response(job, payload)
    level = logging.WARNING if result.state is OperationState.NEEDS_REVIEW else logging.INFO
    logger.log(level, "operation_result job=%s state=%s", result.job, result.state)
    return result.as_legacy()


@worker_job
async def process_payment_event_job(ctx: dict, payment_event_id: int) -> dict:
    response = await process_payment_event(ctx["container"], payment_event_id=payment_event_id)
    return _legacy_response(JobName.PROCESS_PAYMENT_EVENT, response)


@worker_job
async def provision_subscription_job(ctx: dict, subscription_id: int) -> dict:
    response = await provision_vpn_configuration(ctx["container"], subscription_id=subscription_id)
    return _legacy_response(JobName.PROVISION_SUBSCRIPTION, response)


@worker_job
async def revoke_vpn_configuration_job(
    ctx: dict, vpn_configuration_id: int, reason: str = "expiration"
) -> dict:
    response = await revoke_vpn_configuration(
        ctx["container"],
        vpn_configuration_id=vpn_configuration_id,
        reason=reason,
    )
    return _legacy_response(JobName.REVOKE_VPN_CONFIGURATION, response)


@worker_job
async def dispatch_vpn_expiry_job(ctx: dict, task_id: int) -> dict:
    response = await dispatch_vpn_expiry(ctx["container"], task_id=task_id)
    return _legacy_response(JobName.DISPATCH_VPN_EXPIRY, response)


@worker_job
async def reconcile_vpn_expiry_job(ctx: dict) -> dict:
    return await ctx["container"].applications.reconcile_vpn_expiry.execute()


@worker_job
async def retire_vpn_expiry_journal_job(ctx: dict) -> dict:
    return await ctx["container"].applications.retire_node_journal_records.execute(expiry=True)


@worker_job
async def dispatch_due_vpn_expiry_job(ctx: dict) -> dict:
    return dict(await dispatch_due_vpn_expiry(ctx["container"]))


@worker_job
async def recover_stale_vpn_expiry_job(ctx: dict) -> dict:
    return dict(await recover_stale_vpn_expiry(ctx["container"]))


@worker_job
async def dispatch_node_task_job(ctx: dict, node_task_id: int) -> dict:
    response = await dispatch_node_task(ctx["container"], node_task_id=node_task_id)
    if response.get("status") in {"revoked", "not_found_treated_as_success", "reselect"}:
        await _wake_waiting(ctx)
    return _legacy_response(JobName.DISPATCH_NODE_TASK, response)


@worker_job
async def dispatch_panel_provision_task_job(ctx: dict, panel_task_id: int) -> dict:
    response = await dispatch_panel_provision_task(ctx["container"], panel_task_id=panel_task_id)
    return _legacy_response(JobName.DISPATCH_PANEL_PROVISION_TASK, response)


@worker_job
async def dispatch_due_panel_provision_tasks_job(ctx: dict) -> dict:
    return dict(await dispatch_due_panel_provision_tasks(ctx["container"]))


@worker_job
async def recover_stale_panel_provision_tasks_job(ctx: dict) -> dict:
    return dict(await recover_stale_panel_provision_tasks(ctx["container"]))


@worker_job
async def dispatch_panel_revoke_task_job(ctx: dict, panel_revoke_task_id: int) -> dict:
    response = await dispatch_panel_revoke_task(
        ctx["container"], panel_revoke_task_id=panel_revoke_task_id
    )
    if response.get("status") == "succeeded":
        await _wake_waiting(ctx)
    return _legacy_response(JobName.DISPATCH_PANEL_REVOKE_TASK, response)


@worker_job
async def dispatch_due_panel_revoke_tasks_job(ctx: dict) -> dict:
    return dict(await dispatch_due_panel_revoke_tasks(ctx["container"]))


@worker_job
async def recover_stale_panel_revoke_tasks_job(ctx: dict) -> dict:
    return dict(await recover_stale_panel_revoke_tasks(ctx["container"]))


@worker_job
async def dispatch_due_node_tasks_job(ctx: dict) -> dict:
    return dict(await dispatch_due_node_tasks(ctx["container"]))


@worker_job
async def recover_stale_node_tasks_job(ctx: dict) -> dict:
    return dict(await recover_stale_node_tasks(ctx["container"]))


@worker_job
async def sync_node_status_job(ctx: dict, node_id: int | None = None) -> dict:
    container = ctx["container"]
    report = dict(await sync_node_status(container, node_id=node_id))
    # Start the stabilization interval when fresh telemetry arrives. Paid work
    # may resume earlier than new sales, without waiting for the minute timer.
    control = getattr(container.applications, "capacity_control", None)
    if control and control.capacity.policy.enabled and (report.get("synced") or report.get("offline")):
        try:
            await control.refresh_sales()
        except Exception as exc:
            logger.warning("capacity_gate_refresh_deferred error=%s", type(exc).__name__)
        if report.get("synced"):
            await _wake_waiting(ctx)
    return report


@worker_job
async def sync_expired_subscriptions_job(ctx: dict) -> dict:
    """Compatibility entrypoint for already queued pre-CHANGE-05 jobs."""

    return dict(await sync_expired_subscriptions(ctx["container"]))


@worker_job
async def reconcile_subscriptions_job(ctx: dict) -> dict:
    return dict(await reconcile_subscriptions(ctx["container"]))


@worker_job
async def publish_outbox_job(ctx: dict) -> dict:
    """Compatibility tombstone; it must never touch PostgreSQL state."""

    return dict(await publish_outbox_events(ctx["container"]))


@worker_job
async def dispatch_notifications_job(ctx: dict) -> dict:
    return await ctx["container"].applications.notifications.dispatch()


@worker_job
async def deliver_notification_job(ctx: dict, delivery_id: int) -> dict:
    from functools import partial
    from shop_bot.apps.worker.notify import deliver_telegram

    container = ctx["container"]
    allowed = container.settings.beta_telegram_ids if container.settings.closed_beta_enabled else None
    sender = partial(deliver_telegram, container.settings.bot_token, allowed=allowed)
    return {"status": await container.applications.notifications.deliver(delivery_id, sender)}


@worker_job
async def capacity_job(ctx: dict) -> dict:
    container = ctx["container"]
    control = container.applications.capacity_control
    changes = await container.applications.plan_switch.run_due()
    counts = await control.run_due()
    counts.update({f"plans_{key}": value for key, value in changes.items()})
    await metrics.snapshot(container)
    if control.notifications and not container.settings.customer_messages_enabled:
        from shop_bot.apps.worker.capacity_notices import send_capacity_notices

        allowed = container.settings.beta_telegram_ids if container.settings.closed_beta_enabled else None
        counts.update(await send_capacity_notices(control, container.settings.bot_token, allowed=allowed))
    return counts


async def _wake_waiting(ctx: dict) -> None:
    service = getattr(ctx["container"].applications, "capacity", None)
    if service and service.policy.enabled:
        try:
            await service.wake()
        except Exception as exc:
            logger.warning("capacity_wakeup_deferred error=%s", type(exc).__name__)


@worker_job
async def review_finance_job(ctx: dict) -> dict:
    return await ctx["container"].applications.finance_review.run_due()


@worker_job
async def scan_refunds_job(ctx: dict) -> dict:
    return await ctx["container"].applications.scan_refunds.execute()


@worker_job
async def reconcile_payments_job(ctx: dict, order_id: int | None = None) -> dict:
    return await ctx["container"].applications.reconcile_payments.execute(order_id=order_id)


@worker_job
async def recover_payment_events_job(ctx: dict) -> dict:
    return dict(await recover_payment_events(ctx["container"]))


@worker_job
async def retire_node_journal_records_job(ctx: dict) -> dict:
    return dict(await retire_node_journal_records(ctx["container"]))


def interval_cron_kwargs(interval_seconds: int) -> dict[str, int | set[int]]:
    """Translate the validated interval to an exact ARQ cron cadence."""

    if interval_seconds <= 0 or interval_seconds > 3600 or (
        interval_seconds < 60 and 60 % interval_seconds != 0
    ) or (
        interval_seconds >= 60
        and (interval_seconds % 60 != 0 or 3600 % interval_seconds != 0)
    ):
        raise ValueError("unsupported cron interval")
    if interval_seconds < 60:
        return {
            "minute": set(range(60)),
            "second": set(range(0, 60, interval_seconds)),
        }
    interval_minutes = interval_seconds // 60
    return {"minute": set(range(0, 60, interval_minutes))}


reconciliation_cron_kwargs = interval_cron_kwargs


class WorkerSettings:
    settings = get_settings()
    functions = [
        func(deliver_notification_job, name=JobName.DELIVER_NOTIFICATION.value),
        dispatch_notifications_job,
        func(process_payment_event_job, name=JobName.PROCESS_PAYMENT_EVENT.value),
        func(provision_subscription_job, name=JobName.PROVISION_SUBSCRIPTION.value),
        func(revoke_vpn_configuration_job, name=JobName.REVOKE_VPN_CONFIGURATION.value),
        func(dispatch_node_task_job, name=JobName.DISPATCH_NODE_TASK.value),
        func(dispatch_panel_provision_task_job, name=JobName.DISPATCH_PANEL_PROVISION_TASK.value),
        func(dispatch_panel_revoke_task_job, name=JobName.DISPATCH_PANEL_REVOKE_TASK.value),
        func(dispatch_vpn_expiry_job, name=JobName.DISPATCH_VPN_EXPIRY.value),
        reconcile_vpn_expiry_job,
        retire_vpn_expiry_journal_job,
        dispatch_due_vpn_expiry_job,
        recover_stale_vpn_expiry_job,
        dispatch_due_node_tasks_job,
        dispatch_due_panel_provision_tasks_job,
        dispatch_due_panel_revoke_tasks_job,
        recover_stale_panel_provision_tasks_job,
        recover_stale_panel_revoke_tasks_job,
        recover_stale_node_tasks_job,
        sync_node_status_job,
        reconcile_subscriptions_job,
        sync_expired_subscriptions_job,
        func(publish_outbox_job, name=LEGACY_PUBLISH_OUTBOX_JOB_NAME),
        recover_payment_events_job,
        scan_refunds_job,
        capacity_job,
        review_finance_job,
        func(reconcile_payments_job, name=JobName.RECONCILE_PAYMENTS.value),
        retire_node_journal_records_job,
    ]
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = RedisSettings.from_dsn(settings.redis_url)
    queue_name = settings.worker_queue_name
    max_jobs = 10
    job_completion_wait = settings.shutdown_grace_seconds
    cron_jobs = [
        *([cron(dispatch_notifications_job, second=set(range(0, 60, 5)), run_at_startup=True)]
          if settings.customer_messages_enabled else []),
        cron(recover_payment_events_job, minute=set(range(60))),
        cron(capacity_job, minute=set(range(60)), second=15, run_at_startup=True),
        cron(review_finance_job, minute=set(range(60)), second=40),
        cron(scan_refunds_job, minute=set(range(60)), second=25),
        cron(reconcile_payments_job, minute=set(range(60)), second=5, run_at_startup=True),
        cron(retire_node_journal_records_job, minute=set(range(60))),
        cron(
            reconcile_subscriptions_job,
            **interval_cron_kwargs(settings.background_sync_interval_seconds),
        ),
        cron(
            sync_node_status_job,
            run_at_startup=True,
            **interval_cron_kwargs(settings.node_status_sync_interval_seconds),
        ),
        cron(reconcile_vpn_expiry_job, minute=set(range(60)), second=15),
        cron(retire_vpn_expiry_journal_job, minute=set(range(60))),
        cron(dispatch_due_vpn_expiry_job, minute=set(range(60))),
        cron(recover_stale_vpn_expiry_job, minute=set(range(60))),
        cron(dispatch_due_node_tasks_job, minute=set(range(60))),
        cron(recover_stale_node_tasks_job, minute=set(range(60))),
        cron(dispatch_due_panel_provision_tasks_job, minute=set(range(60))),
        cron(recover_stale_panel_provision_tasks_job, minute=set(range(60))),
        cron(dispatch_due_panel_revoke_tasks_job, minute=set(range(60))),
        cron(recover_stale_panel_revoke_tasks_job, minute=set(range(60))),
    ]


def main() -> None:
    run_worker(WorkerSettings)
