from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import func, or_, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from shop_bot.infrastructure.persistence.sqlalchemy.tables import (
    access_fulfillments, payment_cases, payment_check_requests as requests, payment_checks as checks, payment_effects,
    payment_orders, provider_transactions, subscription_periods, vpn_configurations, tariff_transitions, tariffs,
)


class PaymentCheckRepository:
    """One current attempt per order. The allocation lock lasts only until commit."""

    def __init__(self, connection: AsyncConnection) -> None:
        self.connection = connection

    async def schedule(self, order_id: int, attempt_id: int, *, now: datetime, due: datetime) -> None:
        await self.connection.execute(
            insert(checks).values(
                payment_order_id=order_id, payment_attempt_id=attempt_id, started_at=now, next_check_at=due,
            ).on_conflict_do_update(
                index_elements=[checks.c.payment_order_id],
                where=checks.c.payment_attempt_id < attempt_id,
                set_={"payment_attempt_id": attempt_id, "status": "waiting", "next_check_at": due,
                      "last_reason": "new_attempt", "lease_token": None, "lease_expires_at": None},
            )
        )

    async def get(self, order_id: int, *, for_update: bool = False) -> Mapping[str, Any] | None:
        stmt = select(checks).where(checks.c.payment_order_id == order_id)
        if for_update:
            stmt = stmt.with_for_update()
        return (await self.connection.execute(stmt)).mappings().one_or_none()

    async def claim(
        self, *, now: datetime, limit: int, lease_seconds: int, order_id: int | None = None,
    ) -> list[Mapping[str, Any]]:
        # Coordinate the five in-flight requests across worker processes, including manual checks.
        await self.connection.execute(select(func.pg_advisory_xact_lock(0x50564E, 16)))
        c = checks.c
        active = await self.connection.scalar(select(func.count()).select_from(checks).where(
            c.status == "running", c.lease_expires_at > now,
        ))
        slots = min(limit, 5 - int(active or 0))
        if slots <= 0:
            return []
        stmt = select(c.payment_order_id).where(
            c.status.in_(("waiting", "running")), c.next_check_at <= now,
            or_(c.lease_expires_at.is_(None), c.lease_expires_at <= now),
        )
        if order_id is not None:
            stmt = stmt.where(c.payment_order_id == order_id)
        due = stmt.order_by(c.next_check_at, c.payment_order_id).limit(slots).with_for_update(skip_locked=True)
        result = await self.connection.execute(
            update(checks).where(c.payment_order_id.in_(due)).values(
                status="running", lease_expires_at=now + timedelta(seconds=lease_seconds),
                lease_token=uuid4(), attempts=c.attempts + 1, last_checked_at=now,
            ).returning(checks)
        )
        return list(result.mappings().all())

    async def finish(
        self, order_id: int, token: UUID, *, now: datetime, status: str, reason: str, due: datetime | None,
    ) -> bool:
        result = await self.connection.execute(
            update(checks).where(
                checks.c.payment_order_id == order_id, checks.c.lease_token == token,
                checks.c.lease_expires_at > now,
            ).values(
                status=status, last_reason=reason, next_check_at=due, lease_token=None, lease_expires_at=None,
                requested_by=None,
            ).returning(checks.c.payment_order_id)
        )
        return result.scalar_one_or_none() is not None


    # A request never changes the financial order or bypasses a live lease.
    async def request(self, order_id: int, request_id: UUID, *, now: datetime, operator: bool = False) -> bool:
        current = await self.get(order_id, for_update=True)
        if current is None or (not operator and current["status"] in {"done", "review"}):
            return False
        if current["lease_expires_at"] and current["lease_expires_at"] > now:
            return False
        if current["requested_by"] is not None and current["status"] == "waiting":
            return False
        recent = [t for t in (current["requested_at"], current["last_checked_at"]) if t]
        if not operator and recent and now - max(recent) < timedelta(seconds=30):
            return False
        accepted = await self.connection.scalar(
            insert(requests).values(payment_order_id=order_id, request_id=request_id, requested_at=now)
            .on_conflict_do_nothing().returning(requests.c.request_id)
        )
        if accepted is None:
            return False
        await self.connection.execute(
            update(checks).where(checks.c.payment_order_id == order_id).values(
                status="waiting", requested_at=now, requested_by="operator" if operator else "customer",
                next_check_at=now, lease_token=None, lease_expires_at=None,
            )
        )
        return True

    async def for_owner(
        self, user_id: int, *, before: int | None = None, order_id: int | None = None, lock: bool = False,
    ) -> list[Mapping[str, Any]]:
        o, c, p, v = payment_orders.c, checks.c, subscription_periods.c, vpn_configurations.c
        t = provider_transactions.c
        disputed = select(payment_cases.c.payment_case_id).where(
            payment_cases.c.payment_order_id == o.payment_order_id, payment_cases.c.status != "closed",
            payment_cases.c.kind.not_in(("delivery_delay", "delivery_refund", "plan_review")),
        ).exists()
        ready = select(v.vpn_configuration_id).where(
            v.subscription_id == p.subscription_id, v.status == "active", v.desired_state == "active",
        ).exists()
        refunds = select(func.coalesce(func.sum(t.amount_minor), 0)).select_from(
            provider_transactions.join(payment_effects)
        ).where(
            t.payment_order_id == o.payment_order_id, t.currency == o.currency, t.provider == o.provider,
            t.transaction_type == "refund_succeeded", t.transaction_status == "succeeded",
        ).correlate(payment_orders).scalar_subquery()
        stmt = select(
            o.payment_order_id, o.status, o.amount_minor, o.currency, o.created_at, o.provider,
            o.requested_period_days, func.coalesce(o.metadata["tariff_name"].as_string(),
                select(tariffs.c.tariff_name).where(tariffs.c.tariff_id == o.tariff_id).scalar_subquery(),
            ).label("tariff_name"),
            c.status.label("check_status"), c.last_checked_at, c.requested_at, c.requested_by, c.last_reason,
            p.starts_at, p.expires_at, p.is_paid, disputed.label("disputed"), ready.label("ready"),
            refunds.label("refunded_minor"),
            access_fulfillments.c.status.label("delivery"), access_fulfillments.c.choice,
            access_fulfillments.c.offered_at,
            func.coalesce(access_fulfillments.c.delivery_due_at, access_fulfillments.c.paid_at).label("waiting_since"),
            tariff_transitions.c.switch_at, tariff_transitions.c.proposal, tariff_transitions.c.agreement,
            tariff_transitions.c.status.label("plan_status"), tariff_transitions.c.revision.label("plan_revision"),
            tariff_transitions.c.snapshot.label("plan_snapshot"),
        ).select_from(
            payment_orders.outerjoin(checks, c.payment_order_id == o.payment_order_id)
            .outerjoin(subscription_periods, p.payment_order_id == o.payment_order_id)
            .outerjoin(access_fulfillments, access_fulfillments.c.payment_order_id == o.payment_order_id)
            .outerjoin(tariff_transitions, tariff_transitions.c.payment_order_id == o.payment_order_id)
        ).where(o.user_id == user_id)
        if order_id is not None:
            stmt = stmt.where(o.payment_order_id == order_id)
        if before is not None:
            anchor = payment_orders.alias("owner_cursor").c
            cursor = select(anchor.created_at, anchor.payment_order_id).where(
                anchor.payment_order_id == before, anchor.user_id == user_id,
            ).scalar_subquery()
            stmt = stmt.where(tuple_(o.created_at, o.payment_order_id) < cursor)
        if lock:
            stmt = stmt.with_for_update(of=payment_orders)
        stmt = stmt.order_by(o.created_at.desc(), o.payment_order_id.desc()).limit(6)
        return list((await self.connection.execute(stmt)).mappings().all())
