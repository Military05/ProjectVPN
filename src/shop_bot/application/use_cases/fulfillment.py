"""Separate a settled charge from the start of usable service."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

from shop_bot.core.telemetry import effect, link
from shop_bot.domain.audit import AuditAggregateType, AuditEventName
from shop_bot.domain.entities.payment import PaymentOrder
from shop_bot.domain.entities.subscription import Subscription
from shop_bot.domain.repositories.interfaces import UnitOfWork

Row = Mapping[str, Any]


async def pending_access(uow: UnitOfWork, subscription_id: int, *, lock: bool = False) -> list[Row]:
    if not getattr(uow, "capacity", None):
        return []
    return await uow.capacity.pending(subscription_id, lock=lock)


async def issue_paid_periods(
    uow: UnitOfWork, subscription: Subscription, rows: list[Row], *,
    configuration_id: int, now: datetime, source: str, confirmed_at: datetime | None = None,
) -> bool:
    """The subscription and obligations are locked. Never credit another generation or location."""
    if not rows or not subscription.id or str(subscription.status) != "active":
        return False
    last = await uow.subscriptions.get_last_period_entity(subscription.id, for_update=True)
    issued = False
    for row in rows:
        if (row["user_id"] != subscription.user_id or row["tariff_id"] != subscription.tariff_id
                or row["vpn_configuration_id"] != configuration_id or row["status"] != "issuing"):
            continue
        oid = row["payment_order_id"]
        # A durable task completion time is stronger than the time of this recovery pass.
        known = confirmed_at is not None and row["paid_at"] <= confirmed_at <= now
        start = confirmed_at if known else now
        assert start is not None
        period = subscription.extend(
            now=start, period_days=row["requested_period_days"], last_period=last, payment_order_id=oid,
        )
        await uow.subscriptions.add_period_entity(period)
        link(order_id=oid, period_id=period.id, subscription_id=subscription.id, configuration_id=configuration_id)
        started = row.get("delivery_due_at") or row["paid_at"]
        if row.get("purchase_kind") == "renewal":
            effect("renewal")
        else:
            effect("issued", wait_seconds=(start - started).total_seconds())
        await uow.capacity.amend(
            oid, now=now, status="ready", ready_at=start, ready_source=source if known else "first_confirmed",
        )
        await uow.finance.resolve(f"delivery:{oid}", now=now, reason="access_ready")
        await uow.audit.append(
            event_name=AuditEventName.SUBSCRIPTION_ACTIVATED, aggregate_type=AuditAggregateType.SUBSCRIPTION,
            aggregate_id=subscription.id, created_at=now,
            payload={"payment_order_id": oid, "subscription_id": subscription.id,
                     "subscription_period_id": period.id, "starts_at": period.starts_at.isoformat(),
                     "expires_at": period.expires_at.isoformat(), "ready_source": source if known else "first_confirmed"},
        )
        last = period
        issued = True
    return issued


async def accept_paid_order(uow: UnitOfWork, order: PaymentOrder, now: datetime) -> int | None:
    """Create one durable delivery obligation. Existing compatible profiles can be renewed immediately."""
    assert order.id is not None
    oid = order.id
    subscription = await uow.subscriptions.get_active_entity_for_user(order.user_id, for_update=True)
    row = await uow.capacity.get(oid, lock=True)
    if row is None:
        raise RuntimeError("Missing checkout record for a reserved payment")
    if row["status"] not in ("invoice", "cancelled"):
        return row["subscription_id"]
    if order.metadata["capacity"].get("transition_id"):
        plan = await uow.capacity.plan_for_order(oid, lock=True)
        if not plan or plan["user_id"] != order.user_id or plan["target_tariff_id"] != order.tariff_id:
            raise RuntimeError("Scheduled order has no matching terms")
        if plan["source_subscription_id"] != row["subscription_id"]:
            raise RuntimeError("Scheduled order changed its original subscription")
        state = "review" if plan["status"] != "awaiting" or await uow.capacity.other_plan(
            order.user_id, exclude=oid,
        ) else "scheduled"
        await uow.capacity.amend_plan(plan["transition_id"], now=now, status=state, checked_at=None)
        await uow.capacity.amend(oid, now=now, paid_at=now, status=state)
        await uow.audit.append(
            event_name=AuditEventName.PLAN_CHANGED, aggregate_type=AuditAggregateType.PAYMENT_ORDER,
            aggregate_id=oid, created_at=now, payload={"action": state, "revision": plan["revision"]},
        )
        return None
    profile = await uow.vpn.get_active_entity_for_subscription(subscription.id) if subscription and subscription.id else None
    different_place = bool(
        profile and row["requested_server_id"]
        and row["requested_server_id"] != await uow.capacity.location(profile.server_endpoint_id)
    )
    if subscription and (subscription.tariff_id != order.tariff_id or different_place):
        # The previous entitlement may have changed between checkout and the provider response.
        await uow.capacity.release(oid, now=now)
        await uow.capacity.amend(oid, now=now, paid_at=now, status="review")
        await uow.finance.report(
            key=f"delivery:{oid}", kind="delivery_conflict", provider=order.provider,
            now=now, order_id=oid, details={"reason": "active_plan_changed"},
        )
        return None
    if subscription is None:
        subscription = Subscription.start(user_id=order.user_id, tariff_id=order.tariff_id, now=now)
        await uow.subscriptions.add_entity(subscription)
    assert subscription.id is not None
    sid = subscription.id
    if profile and profile.id:
        await uow.capacity.release(oid, now=now)
        await uow.capacity.amend(
            oid, now=now, paid_at=now, status="issuing", subscription_id=sid,
            vpn_configuration_id=profile.id, server_endpoint_id=profile.server_endpoint_id,
        )
        await issue_paid_periods(
            uow, subscription, await uow.capacity.pending(sid, lock=True), configuration_id=profile.id,
            now=now, source="existing_profile", confirmed_at=now,
        )
    else:
        await uow.capacity.amend(oid, now=now, paid_at=now, status="paid_waiting", subscription_id=sid)
        link(order_id=oid, subscription_id=sid)
        effect("delivery_waiting")
    return sid


async def cancel_delivery(uow: UnitOfWork, order: PaymentOrder, now: datetime) -> tuple[bool, int | None]:
    assert order.id is not None
    oid = order.id
    reference = await uow.capacity.get(oid)
    if not reference:
        return False, None
    sid = reference["subscription_id"]
    subscription = await uow.subscriptions.get_entity(sid, for_update=True) if sid else None
    work = await uow.capacity.get(oid, lock=True)
    if not work or work["subscription_id"] != sid:
        raise RuntimeError("Delivery changed while processing refund")
    await uow.capacity.release(oid, now=now)
    await uow.capacity.amend(oid, now=now, status="cancelled")
    await uow.finance.resolve(f"delivery_refund:{oid}", now=now, reason="full_refund")
    if order.metadata["capacity"].get("transition_id"):
        plan = await uow.capacity.plan_for_order(oid, lock=True)
        if plan and plan["status"] != "applied":
            await uow.capacity.amend_plan(
                plan["transition_id"], now=now, status="cancelled", revision=plan["revision"] + 1,
            )
            await uow.finance.resolve(f"plan:{oid}", now=now, reason="full_refund")
            await uow.audit.append(
                event_name=AuditEventName.PLAN_CHANGED, aggregate_type=AuditAggregateType.PAYMENT_ORDER,
                aggregate_id=oid, created_at=now, payload={"action": "cancelled", "revision": plan["revision"] + 1},
            )
            return True, None
    if work["status"] == "ready":
        return False, None
    await uow.finance.resolve(f"delivery:{oid}", now=now, reason="full_refund")
    if subscription and sid and not await uow.capacity.pending(sid):
        if not await uow.subscriptions.has_funded_period_after(sid, now):
            subscription.expire(now)
            await uow.subscriptions.save_entity(subscription)
            return True, work["vpn_configuration_id"]
    return True, None


async def dispatch_window(
    uow: UnitOfWork, *, subscription_id: int, configuration_id: int, generation: int, now: datetime,
) -> tuple[bool, datetime | None]:
    """Revalidate a reserved purchase immediately before sending a create request."""
    if not getattr(uow, "capacity", None) or not await uow.capacity.managed_profile(configuration_id):
        return True, None
    subscription = await uow.subscriptions.get_entity(subscription_id, for_update=True)
    if not subscription or str(subscription.status) != "active":
        return False, None
    rows = await pending_access(uow, subscription_id, lock=True)
    link(subscription_id=subscription_id, configuration_id=configuration_id,
         order_id=next((r["payment_order_id"] for r in rows if r["vpn_configuration_id"] == configuration_id), None))
    profile = await uow.vpn.get_entity(configuration_id, for_update=True)
    if (profile is None or profile.subscription_id != subscription_id or profile.generation != generation
            or profile.status != "provisioning" or profile.desired_state != "active"):
        return False, None
    days = sum(r["requested_period_days"] for r in rows if r["vpn_configuration_id"] == configuration_id
               and r["status"] == "issuing" and subscription.user_id == r["user_id"]
               and subscription.tariff_id == r["tariff_id"] and profile.server_endpoint_id == r["server_endpoint_id"])
    if days:
        return True, now + timedelta(days=days)
    period = await uow.subscriptions.get_current_period_entity(subscription_id, now)
    return bool(period), period.expires_at if period else None
