from __future__ import annotations

from shop_bot.application.use_cases.fulfillment import accept_paid_order
from shop_bot.application.delivery import notify_committed
from shop_bot.application.use_cases.notifications import payment_notice
from shop_bot.application.job_names import JobName
from shop_bot.application.use_cases.sync_vpn_expiry import ExpiryPolicy, notify_expiry
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable

from shop_bot.application.ports import JobQueue, UnitOfWorkFactory
from shop_bot.application.revoke_reason import VpnRevokeReason
from shop_bot.application.use_cases.sync_subscriptions import ReconcileSubscriptions
from shop_bot.application.use_cases.activate_subscription import ActivateSubscription
from shop_bot.application.use_cases.revoke_vpn import RevokeVpn
from shop_bot.core.exceptions import ConflictError, NotFoundError
from shop_bot.domain.audit import AuditAggregateType, AuditEventName


@dataclass(slots=True)
class AdminOperations:
    uow_factory: UnitOfWorkFactory
    job_queue: JobQueue
    reconcile_subscriptions: ReconcileSubscriptions
    clock: Callable[[], datetime]
    activate_subscription: ActivateSubscription | None = None
    revoke_vpn: RevokeVpn | None = None
    expiry_policy: ExpiryPolicy = ExpiryPolicy()

    async def pilot_summary(self, participants: list[int]) -> dict[str, Any]:
        if not participants:
            return {"enabled": False}
        now = self.clock()
        async with self.uow_factory() as uow:
            snapshot = await uow.admin.pilot_summary([str(uid) for uid in participants], now)
        return {"enabled": True, "as_of": now, "participants": len(participants), **snapshot}

    async def list_tariffs(self) -> list[dict[str, Any]]:
        async with self.uow_factory() as uow:
            rows = await uow.admin.list_tariffs(include_disabled=True)
        return [dict(row) for row in rows]

    async def create_tariff(self, **payload: Any) -> dict[str, Any]:
        async with self.uow_factory() as uow:
            row = await uow.admin.create_tariff(**payload)
        return dict(row)

    async def list_servers(self) -> list[dict[str, Any]]:
        async with self.uow_factory() as uow:
            return [dict(row) for row in await uow.servers.list_servers()]

    async def create_server(self, **payload: Any) -> dict[str, Any]:
        async with self.uow_factory() as uow:
            return dict(await uow.servers.create_server(**payload))

    async def list_server_endpoints(self) -> list[dict[str, Any]]:
        async with self.uow_factory() as uow:
            return [dict(row) for row in await uow.servers.list_server_endpoints()]

    async def create_server_endpoint(self, **payload: Any) -> dict[str, Any]:
        async with self.uow_factory() as uow:
            return dict(await uow.servers.create_server_endpoint(**payload))

    async def list_subscriptions(self, *, limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
        async with self.uow_factory() as uow:
            rows = await uow.subscriptions.list_subscriptions(limit=limit, offset=offset, now=self.clock())
            return [dict(row) for row in rows]

    async def list_vpn_configurations(self, *, limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
        async with self.uow_factory() as uow:
            rows = [dict(row) for row in await uow.vpn.list_configurations(limit=limit, offset=offset)]
            if self.expiry_policy.mode != "off":
                summaries = await uow.expiry_scan.summaries([row["vpn_configuration_id"] for row in rows])
                active = {
                    item["vpn_configuration_id"]: item for item in summaries
                    if self.expiry_policy.includes(item["node_id"])
                }
                for row in rows:
                    if summary := active.get(row["vpn_configuration_id"]):
                        row["expiry"] = {
                            "status": summary["expiry_status"] or "unknown",
                            "paid_until": summary["desired_expires_at"],
                            "server_until": summary["observed_expires_at"],
                            "checked_at": summary["observed_at"],
                            "error": summary["expiry_error"],
                            "can_repair": self.expiry_policy.mode == "repair",
                        }
            return rows

    async def list_payment_orders(self, *, limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
        async with self.uow_factory() as uow:
            rows = await uow.payments.list_orders(limit=limit, offset=offset)
            return [dict(row) for row in rows]

    async def mark_payment_order_paid(self, payment_order_id: int) -> dict[str, int | str]:
        now = self.clock()
        subscription_id: int | None = None
        async with self.uow_factory() as uow:
            order = await uow.payments.get_order_entity(payment_order_id, for_update=True)
            if order is None:
                raise NotFoundError("Order not found")
            if not order.mark_paid(now):
                return {"payment_order_id": payment_order_id, "status": "already_paid"}
            if await uow.payments.sum_provider_transactions(
                payment_order_id=payment_order_id, provider=order.provider,
                transaction_type="refund_succeeded", transaction_status="succeeded",
            ):
                raise ConflictError("Reconcile the recorded refund before issuing access")
            order.metadata = {**order.metadata, "manual_settlement": {"settled_at": now.isoformat(), "source": "admin"}}
            await uow.payments.save_order_entity(order)
            if self.activate_subscription is None:
                raise RuntimeError("ActivateSubscription is not configured")
            await payment_notice(uow, order, now)
            if "capacity" in order.metadata:
                subscription_id = await accept_paid_order(uow, order, now)
            else:
                activation = await self.activate_subscription.execute(
                    repository=uow.subscriptions,
                    user_id=order.user_id,
                    tariff_id=order.tariff_id,
                    period_days=order.requested_period_days,
                    now=now,
                    payment_order_id=int(order.id),
                )
                if activation.subscription.id is None or activation.period.id is None:
                    raise RuntimeError("Subscription activation was not persisted")
                subscription_id = int(activation.subscription.id)
                await uow.audit.append(
                    event_name=AuditEventName.SUBSCRIPTION_ACTIVATED,
                    aggregate_type=AuditAggregateType.SUBSCRIPTION,
                    aggregate_id=subscription_id,
                    payload={
                        "subscription_id": subscription_id,
                        "subscription_period_id": int(activation.period.id),
                        "starts_at": activation.period.starts_at.isoformat(),
                        "expires_at": activation.period.expires_at.isoformat(),
                    },
                )
            expiry_task_id = None
            if subscription_id is not None:
                expiry_task_id = await self.expiry_policy.plan_subscription(
                    uow, subscription_id, event_key=f"manual:{payment_order_id}", now=now,
                )
            await uow.audit.append(
                event_name=AuditEventName.PAYMENT_MANUALLY_SETTLED,
                aggregate_type=AuditAggregateType.PAYMENT_ORDER,
                aggregate_id=int(order.id),
                payload={"payment_order_id": int(order.id), "subscription_id": subscription_id},
            )
        if subscription_id is None:
            return {"payment_order_id": payment_order_id, "status": "paid_waiting"}
        await notify_committed(self.job_queue, JobName.PROVISION_SUBSCRIPTION, subscription_id)
        await notify_expiry(self.job_queue, expiry_task_id)
        return {"payment_order_id": payment_order_id, "subscription_id": subscription_id, "status": "paid"}

    async def queue_provisioning(self, subscription_id: int) -> dict[str, int | str]:
        await self.job_queue.enqueue(JobName.PROVISION_SUBSCRIPTION, subscription_id)
        return {"subscription_id": subscription_id, "status": "queued"}

    async def queue_revoke(self, vpn_configuration_id: int) -> dict[str, int | str]:
        if self.revoke_vpn is None:
            # Compatibility for callers constructing the old command facade.
            await self.job_queue.enqueue(JobName.REVOKE_VPN_CONFIGURATION, vpn_configuration_id, VpnRevokeReason.FORCE.value)
        else:
            # A manual force request cannot be reconstructed from period expiry.
            # Persist the generation-specific task before contacting the broker.
            result = await self.revoke_vpn.execute(
                vpn_configuration_id=vpn_configuration_id, reason=VpnRevokeReason.FORCE,
            )
            if result["status"] == "missing":
                raise NotFoundError("VPN configuration not found")
            if result["status"] == "stale_attempt":
                raise ConflictError("VPN configuration changed during revoke")
        return {"vpn_configuration_id": vpn_configuration_id, "status": "queued"}

    async def reconcile(self) -> dict[str, int | str]:
        return await self.reconcile_subscriptions.execute()

    async def get_payment_with_attempt(self, payment_order_id: int) -> tuple[dict[str, Any], dict[str, Any] | None]:
        async with self.uow_factory() as uow:
            order = await uow.payments.get_order(payment_order_id)
            if order is None:
                raise NotFoundError("Order not found")
            attempt = await uow.payments.get_latest_attempt(payment_order_id)
        return dict(order), dict(attempt) if attempt is not None else None
