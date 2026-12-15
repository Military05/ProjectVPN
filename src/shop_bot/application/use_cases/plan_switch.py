"""Scheduled tariff changes. Payment, consent and delivery happen separately."""
from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from shop_bot.application.delivery import notify_committed
from shop_bot.application.job_names import JobName
from shop_bot.application.use_cases.fulfillment import issue_paid_periods
from shop_bot.application.use_cases.sync_vpn_expiry import ExpiryPolicy, notify_expiry
from shop_bot.core.telemetry import effect, link
from shop_bot.core.exceptions import CapacityUnavailable, ConflictError, NotFoundError
from shop_bot.domain.audit import AuditAggregateType, AuditEventName
from shop_bot.domain.entities.payment import PaymentOrder
from shop_bot.domain.entities.subscription import Subscription
from shop_bot.domain.repositories.interfaces import UnitOfWork

if TYPE_CHECKING:
    from shop_bot.application.use_cases.capacity import Capacity

logger = logging.getLogger(__name__)
Row = Mapping[str, Any]


async def _terms(
    uow: UnitOfWork, source: Subscription, server_id: int, blocked: str | None = None,
) -> dict[str, Any]:
    assert source.id is not None
    last = await uow.subscriptions.get_last_period_entity(source.id, for_update=True)
    profile = await uow.vpn.get_active_entity_for_subscription(source.id)
    same = bool(profile and await uow.capacity.location(profile.server_endpoint_id) == server_id)
    return {
        "end": last.expires_at.isoformat() if last else None, "reuse": same, "blocked": blocked,
        "configuration_id": profile.id if same and profile else None,
        "generation": profile.generation if same and profile else None,
    }


async def _snapshot(
    uow: UnitOfWork, source: Subscription, tariff_id: int, server_id: int, now: datetime,
) -> dict[str, Any]:
    current = await uow.admin.get_tariff_entity(source.tariff_id)
    target = await uow.admin.get_tariff_entity(tariff_id)
    if not current or not target or not target.is_enabled:
        raise ConflictError("Tariff unavailable")
    locations = await uow.capacity.inventory(now, server_id=server_id)
    if not locations:
        raise ConflictError("The target location is no longer available")
    return {
        "location": locations[0]["server_name"],
        "current_name": current.name, "new_name": target.name, "amount_minor": target.price.minor,
        "currency": target.price.currency, "days": target.period_days, "server_id": server_id,
        **await _terms(uow, source, server_id),
    }


async def _audit(uow: UnitOfWork, oid: int, action: str, revision: int, now: datetime, **details: Any) -> None:
    await uow.audit.append(
        event_name=AuditEventName.PLAN_CHANGED, aggregate_type=AuditAggregateType.PAYMENT_ORDER,
        aggregate_id=oid, created_at=now, payload={"action": action, "revision": revision, **details},
    )


async def bind_transition(
    capacity: Capacity, uow: UnitOfWork, order: PaymentOrder, source: Subscription | None,
    *, transition_id: UUID, server_id: int | None,
) -> None:
    assert order.id is not None
    quote = await uow.capacity.plan(transition_id, lock=True)
    if (not quote or quote["status"] != "quoted" or quote["user_id"] != order.user_id
            or quote["target_tariff_id"] != order.tariff_id or quote["server_id"] != server_id
            or not source or not source.id or source.id != quote["source_subscription_id"] or not server_id
            or source.tariff_id != quote["source_tariff_id"] or quote["expires_at"] <= capacity.clock()
            or await uow.capacity.other_plan(order.user_id)):
        raise ConflictError("Refresh the transition offer")
    snapshot = await _snapshot(uow, source, order.tariff_id, server_id, capacity.clock())
    if (snapshot != quote["snapshot"] or snapshot["amount_minor"] != order.amount.minor
            or snapshot["currency"] != order.amount.currency or snapshot["days"] != order.requested_period_days):
        raise ConflictError("The transition terms have changed")
    if snapshot["reuse"]:
        profile = await uow.vpn.get_active_entity_for_subscription(source.id)
        if not profile:
            raise ConflictError("The original profile has changed")
        endpoint = profile.server_endpoint_id
    else:
        _, row = await capacity.select(uow, server_id=server_id, order_id=order.id, paid=False)
        if not row:
            raise CapacityUnavailable("Location unavailable")
        endpoint = row["server_endpoint_id"]
    # Recheck at delivery instead of locking a new seat for months.
    now = capacity.clock()
    if now >= quote["expires_at"]:
        raise ConflictError("Refresh the transition offer")
    kind = "change" if source.tariff_id != order.tariff_id else "relocation"
    await uow.capacity.amend_plan(transition_id, now=now, payment_order_id=order.id, status="awaiting")
    await uow.capacity.create(
        order.id, purchase_kind=kind, requested_server_id=server_id,
        server_endpoint_id=endpoint, subscription_id=source.id, updated_at=now,
    )
    order.metadata = {
        **order.metadata, "capacity": {"kind": kind, "server_id": server_id, "held_until": None,
                                      "transition_id": str(transition_id), "switch_at": quote["switch_at"].isoformat()},
    }
    await uow.payments.save_order_entity(order)
    await _audit(uow, order.id, "accepted", 1, now)


@dataclass(slots=True)
class PlanSwitch:
    capacity: Capacity
    expiry_policy: ExpiryPolicy
    notifications: bool

    async def quote(self, *, telegram_id: int, tariff_id: int, server_id: int) -> dict[str, Any]:
        if not self.capacity.policy.enabled or self.capacity.policy.sales_paused:
            raise ConflictError("Scheduled plans are disabled")
        async with self.capacity.uow_factory() as uow:
            owner = await uow.users.get_user_by_contact("telegram_id", str(telegram_id))
            if not owner:
                raise NotFoundError("Customer not found")
            source = await uow.subscriptions.get_active_entity_for_user(owner["user_id"], for_update=True)
            if not source or not source.id or await uow.capacity.other_plan(owner["user_id"]):
                raise ConflictError("Check existing orders before changing plans")
            snapshot = await _snapshot(uow, source, tariff_id, server_id, self.capacity.clock())
            if not snapshot["end"] or (source.tariff_id == tariff_id and snapshot["reuse"]):
                raise ConflictError("No current period to switch from")
            if not snapshot["reuse"]:
                _, row = await self.capacity.select(uow, server_id=server_id, order_id=0, paid=False)
                if not row:
                    raise CapacityUnavailable("Location unavailable")
            now = self.capacity.clock()
            end = datetime.fromisoformat(snapshot["end"])
            if end <= now:
                raise ConflictError("Current period has ended")
            agreement = {k: snapshot[k] for k in ("end", "reuse", "configuration_id", "generation", "blocked")}
            quote = await uow.capacity.create_plan(
                transition_id=uuid4(), user_id=source.user_id, source_subscription_id=source.id,
                source_tariff_id=source.tariff_id, target_tariff_id=tariff_id, server_id=server_id,
                switch_at=end, agreement=agreement, snapshot=snapshot, created_at=now, updated_at=now,
                expires_at=min(end, now + timedelta(minutes=self.capacity.policy.hold_minutes)),
            )
            return self._view(quote, now)

    @staticmethod
    def _view(plan: Row, now: datetime) -> dict[str, Any]:
        return {
            "transition_id": plan["transition_id"], "tariff_id": plan["target_tariff_id"],
            "switch_at": plan["switch_at"], "expires_at": plan["expires_at"], "status": plan["status"],
            "remaining_seconds": max(0, int((plan["switch_at"] - now).total_seconds())),
            "order_id": plan["payment_order_id"], **plan["snapshot"],
        }

    async def detail(self, *, telegram_id: int, transition_id: UUID) -> dict[str, Any]:
        async with self.capacity.uow_factory() as uow:
            owner = await uow.users.get_user_by_contact("telegram_id", str(telegram_id))
            plan = await uow.capacity.plan(transition_id)
            if not plan or not owner or plan["user_id"] != owner["user_id"]:
                raise NotFoundError("Transition not found")
            return self._view(plan, self.capacity.clock())

    async def _review(
        self, uow: UnitOfWork, order: PaymentOrder, plan: Row, terms: Row, now: datetime,
    ) -> str:
        assert order.id is not None
        if plan["status"] == "review" and plan["proposal"] == terms:
            await uow.capacity.amend_plan(plan["transition_id"], now=now, checked_at=now)
            return "review"
        rev = plan["revision"] + 1
        await uow.capacity.amend_plan(
            plan["transition_id"], now=now, status="review", revision=rev, proposal=dict(terms), checked_at=now,
        )
        await uow.capacity.amend(order.id, now=now, status="review")
        await uow.finance.report(
            key=f"plan:{order.id}", kind="plan_review", now=now, order_id=order.id, provider=order.provider,
            details={"revision": rev, "reason": terms["blocked"] or "coverage_changed", "new_end": terms["end"]},
        )
        if self.notifications:
            await uow.capacity.notice(
                key=f"plan:{order.id}:{rev}", kind="plan", now=now, user_id=order.user_id,
                tariff_id=order.tariff_id, payment_order_id=order.id,
            )
        await _audit(uow, order.id, "review", rev, now, proposal=dict(terms))
        return "review"

    async def _refund(self, uow: UnitOfWork, order: PaymentOrder, plan: Row, now: datetime) -> str:
        assert order.id is not None
        await uow.capacity.amend_plan(
            plan["transition_id"], now=now, status="refund_requested", revision=plan["revision"] + 1,
        )
        await uow.capacity.amend(order.id, now=now, status="refund_requested", choice="refund")
        await uow.finance.resolve(f"plan:{order.id}", now=now, reason="refund_requested")
        case = await uow.finance.report(
            key=f"delivery_refund:{order.id}", kind="delivery_refund", provider=order.provider,
            now=now, order_id=order.id, details={"reason": "cancel_scheduled_change"},
        )
        await uow.finance.amend(case, due_at=now)
        await _audit(uow, order.id, "refund_requested", plan["revision"] + 1, now)
        return "refund_requested"

    async def reconcile(
        self, order_id: int, revision: int, *, telegram_id: int | None = None, action: str | None = None,
    ) -> str:
        """A stale worker or button can never authorize an altered schedule."""
        if action and (not telegram_id or action not in ("agree", "refund")):
            raise ConflictError("Invalid transition decision")
        async with self.capacity.uow_factory() as uow:
            order = await uow.payments.get_order_entity(order_id, for_update=True)
            if telegram_id is not None:
                owner = await uow.users.get_user_by_contact("telegram_id", str(telegram_id))
                if not order or not owner or owner["user_id"] != order.user_id:
                    raise NotFoundError("Order not found")
            if not order or order.status != "paid":
                return "stale"
            active = await uow.subscriptions.get_active_entity_for_user(order.user_id, for_update=True)
            work = await uow.capacity.get(order_id, lock=True)
            plan = await uow.capacity.plan_for_order(order_id, lock=True)
            if (not plan or plan["revision"] != revision or plan["user_id"] != order.user_id
                    or plan["status"] not in ("scheduled", "review") or not work
                    or work["status"] not in ("scheduled", "review")):
                return "stale"
            now = self.capacity.clock()
            if action == "refund":
                return await self._refund(uow, order, plan, now)
            source = await uow.subscriptions.get_entity(plan["source_subscription_id"], for_update=True)
            if not source or source.user_id != order.user_id:
                raise RuntimeError("Invalid original subscription")
            blocked = None
            if (active and active.id != source.id) or source.tariff_id != plan["source_tariff_id"]:
                blocked = "other_active_plan"
            elif source.status not in ("active", "ended"):
                blocked = "paused_or_cancelled"
            elif await uow.capacity.other_plan(order.user_id, exclude=order_id):
                blocked = "other_transition"
            elif await uow.payments.sum_provider_transactions(
                payment_order_id=order_id, provider=order.provider,
                transaction_type="refund_succeeded", transaction_status="succeeded",
            ):
                blocked = "refund"
            elif (order.tariff_id != plan["target_tariff_id"] or order.amount.currency != plan["snapshot"]["currency"]
                  or order.amount.minor != plan["snapshot"]["amount_minor"]
                  or order.requested_period_days != plan["snapshot"]["days"]):
                blocked = "terms_mismatch"
            elif await uow.capacity.pending(plan["source_subscription_id"]):
                blocked = "existing_delivery"
            terms = await _terms(uow, source, plan["server_id"], blocked)
            if blocked or terms != plan["agreement"] or plan["status"] == "review":
                if not (action == "agree" and plan["status"] == "review" and not blocked and plan["proposal"] == terms):
                    return await self._review(uow, order, plan, terms, now)
                when = max(now, datetime.fromisoformat(terms["end"])) if terms["end"] else now
                plan = await uow.capacity.amend_plan(
                    plan["transition_id"], now=now, status="scheduled", revision=revision + 1,
                    proposal=None, agreement=terms, switch_at=when, checked_at=now,
                )
                await uow.capacity.amend(order_id, now=now, status="scheduled")
                await uow.finance.resolve(f"plan:{order_id}", now=now, reason="reconfirmed")
                await _audit(uow, order_id, "reconfirmed", revision + 1, now, agreement=terms)
            elif action:
                return "stale"
            if plan["switch_at"] > now:
                await uow.capacity.amend_plan(plan["transition_id"], now=now, checked_at=now)
                return "scheduled"
            if await uow.subscriptions.has_funded_period_after(plan["source_subscription_id"], now):
                return await self._review(uow, order, plan, {**terms, "blocked": "remaining_period"}, now)
            status, new_id, revoke_id, expiry_id = await self._apply(uow, order, plan, source, now)
        if revoke_id:
            await notify_committed(self.capacity.job_queue, JobName.REVOKE_VPN_CONFIGURATION, revoke_id, "expiration")
        if new_id:
            await notify_committed(self.capacity.job_queue, JobName.PROVISION_SUBSCRIPTION, new_id)
        await notify_expiry(self.capacity.job_queue, expiry_id)
        return status

    async def _apply(
        self, uow: UnitOfWork, order: PaymentOrder, plan: Row, source: Subscription, now: datetime,
    ) -> tuple[str, int | None, int | None, int | None]:
        assert order.id is not None and source.id is not None
        old = await uow.vpn.get_latest_entity_for_subscription(source.id)
        if old and old.id:
            old = await uow.vpn.get_entity(old.id, for_update=True)
        reuse = plan["agreement"]["reuse"]
        if reuse:
            if (not old or old.id != plan["agreement"]["configuration_id"] or old.status != "active"
                    or old.desired_state != "active" or old.generation != plan["agreement"]["generation"]):
                return "retry", None, None, None
            now, rows = await self.capacity.stock(uow, server_id=plan["server_id"])
            endpoint = next((r for r in rows if r["server_endpoint_id"] == old.server_endpoint_id), None)
            if not endpoint or self.capacity.policy.evaluate(endpoint, now, paid=True)[1] not in ("open", "full"):
                return "retry", None, None, None
        source.expire(now)
        await uow.subscriptions.save_entity(source)
        target = Subscription.start(user_id=order.user_id, tariff_id=order.tariff_id, now=now)
        await uow.subscriptions.add_entity(target)
        assert target.id is not None
        revoke_id = expiry_id = None
        if reuse and old and old.id:
            await uow.capacity.move_profile(old.id, source=source.id, target=target.id, generation=old.generation)
            await uow.capacity.amend(
                order.id, now=now, status="issuing", subscription_id=target.id, vpn_configuration_id=old.id,
                server_endpoint_id=old.server_endpoint_id,
            )
            issued = await issue_paid_periods(
                uow, target, await uow.capacity.pending(target.id, lock=True),
                configuration_id=old.id, now=now, source="scheduled_switch", confirmed_at=now,
            )
            if not issued:
                raise RuntimeError("Transition could not bind paid period")
            expiry_id = await self.expiry_policy.plan_subscription(
                uow, target.id, event_key=f"plan:{order.id}:{plan['revision']}", now=now,
            )
        else:
            if old and old.status not in ("disabled", "revoked", "expired"):
                revoke_id = old.id
            await uow.capacity.amend(
                order.id, now=now, status="paid_waiting", subscription_id=target.id,
                vpn_configuration_id=None, last_attempt_at=None, delivery_due_at=plan["switch_at"],
            )
        await uow.capacity.amend_plan(
            plan["transition_id"], now=now, status="applied", target_subscription_id=target.id, checked_at=now,
        )
        await uow.finance.resolve(f"plan:{order.id}", now=now, reason="applied")
        link(order_id=order.id, subscription_id=target.id)
        effect("transition")
        await _audit(
            uow, order.id, "applied", plan["revision"], now, source=source.id, target=target.id, reused=bool(reuse),
        )
        return "applied", None if reuse else target.id, revoke_id, expiry_id

    async def run_due(self) -> dict[str, int]:
        async with self.capacity.uow_factory() as uow:
            rows = await uow.capacity.plans_due(self.capacity.clock())
        result: dict[str, int] = {}
        for row in rows:
            try:
                status = await self.reconcile(row["payment_order_id"], row["revision"])
            except Exception as exc:
                # A rolled back change is still eligible. Keep the remaining queue moving.
                logger.error("scheduled_change_deferred order=%s error=%s", row["payment_order_id"], type(exc).__name__)
                status = "retry"
            result[status] = result.get(status, 0) + 1
        return result
