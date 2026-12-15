"""PostgreSQL owns the delivery history. Queue entries carry only delivery IDs."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import and_, func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from shop_bot.infrastructure.persistence.sqlalchemy.tables import (
    capacity_notices as legacy,
    notification_attempts as attempts,
    notification_deliveries as deliveries,
    notification_preferences as preferences,
    server_endpoints, subscriptions, subscription_periods, user_contacts, vpn_configurations,
)

Row = Mapping[str, Any]
d, p, a = deliveries.c, preferences.c, attempts.c


class NotificationRepository:
    def __init__(self, connection: AsyncConnection, *, enabled: bool = False) -> None:
        self.db = connection
        self.enabled = enabled

    async def preferences(self, user_id: int) -> Row | None:
        return (await self.db.execute(select(preferences).where(p.user_id == user_id))).mappings().one_or_none()

    async def configure(self, user_id: int, changes: Row, now: datetime) -> Row:
        values = {k: changes[k] for k in ("language", "timezone", "quiet_from", "quiet_to", "reminders", "news")
                  if k in changes}
        values.update(updated_at=now, refresh_at=now)
        stmt = insert(preferences).values(user_id=user_id, **values)
        return (await self.db.execute(stmt.on_conflict_do_update(
            index_elements=[p.user_id], set_=values,
        ).returning(preferences))).mappings().one()

    async def dirty(self, subscription_id: int) -> None:
        """Same transaction as a period edit. The scheduling pass uses the final committed boundary."""
        if self.enabled:
            owner = select(subscriptions.c.user_id).where(
                subscriptions.c.subscription_id == subscription_id,
            ).scalar_subquery()
            await self.db.execute(update(preferences).where(
                p.user_id == owner, p.reminders.is_(True),
            ).values(refresh_at=datetime(1970, 1, 1, tzinfo=UTC)))

    async def reminders_due(self, now: datetime, limit: int) -> list[Row]:
        stmt = select(preferences).where(p.refresh_at <= now).order_by(
            p.refresh_at, p.user_id,
        ).limit(limit).with_for_update(skip_locked=True)
        return list((await self.db.execute(stmt)).mappings())

    async def rescheduled(
        self, user_id: int, subscription_id: int | None, target: datetime | None,
        *, now: datetime, refresh_at: datetime | None,
    ) -> None:
        stmt = update(deliveries).where(
            d.object_type == "subscription", d.user_id == user_id, d.status == "pending",
        )
        if target and subscription_id:
            stmt = stmt.where(or_(d.object_id != subscription_id, d.target_at != target))
        elif (await self.db.scalar(select(p.reminders).where(p.user_id == user_id))):
            # Ending a subscription triggers refresh too. Keep just the due expiry
            # until the sender verifies the funded boundary, owner and any renewal.
            stmt = stmt.where(or_(d.kind != "expired", d.target_at > now, d.target_at <= now - timedelta(days=1)))
        await self.db.execute(stmt.values(status="suppressed", result="schedule_changed", finished_at=now))
        await self.db.execute(update(preferences).where(p.user_id == user_id).values(refresh_at=refresh_at))

    async def contact(self, user_id: int) -> Row | None:
        c = user_contacts.c
        rows = (await self.db.execute(select(c.user_contact_id, c.contact_value).where(
            c.user_id == user_id, c.contact_type == "telegram_id", c.is_primary.is_(True),
        ).limit(2))).mappings().all()
        return rows[0] if len(rows) == 1 else None

    async def plan(
        self, user_id: int, kind: str, object_type: str, object_id: int, version: str, now: datetime,
        *, due: datetime | None = None, target: datetime | None = None,
    ) -> int | None:
        if not self.enabled:
            return None
        contact = await self.contact(user_id)
        settings = await self.preferences(user_id)
        when = due or now
        stmt = insert(deliveries).values(
            user_id=user_id, contact_id=contact["user_contact_id"] if contact else None,
            language=settings["language"] if settings else "ru", template=f"{kind}.v1",
            kind=kind, object_type=object_type, object_id=object_id, event_version=version,
            created_at=now, scheduled_at=when, next_attempt_at=when, enqueue_after=when, target_at=target,
        )
        if object_type == "subscription":
            # A pause can be reversed before the deadline. Never reset a sent or ambiguous attempt.
            stmt = stmt.on_conflict_do_update(
                constraint="uq_notification_delivery_event",
                set_=dict(status="pending", result=None, finished_at=None, next_attempt_at=when, enqueue_after=when,
                          contact_id=stmt.excluded.contact_id, language=stmt.excluded.language),
                where=and_(d.status == "suppressed", d.attempts == 0, d.result == "schedule_changed"),
            )
        else:
            stmt = stmt.on_conflict_do_nothing(constraint="uq_notification_delivery_event")
        return (await self.db.execute(stmt.returning(d.delivery_id))).scalar_one_or_none()

    async def bridge(self, now: datetime, limit: int) -> None:
        """Adopt pre-existing seat watches without resending historical outcomes."""
        c = legacy.c
        await self.db.execute(update(legacy).where(
            c.status == "sending", c.claimed_at <= now - timedelta(minutes=10),
        ).values(status="uncertain"))
        rows = (await self.db.execute(select(legacy).where(
            c.status == "waiting", c.check_after <= now,
            ~select(d.delivery_id).where(
                d.user_id == c.user_id, d.kind == c.kind, d.object_type == "capacity", d.object_id == c.notice_id,
            ).exists(),
        ).order_by(c.check_after, c.notice_id).limit(limit).with_for_update(skip_locked=True))).mappings()
        for row in rows:
            await self.plan(row["user_id"], row["kind"], "capacity", row["notice_id"], "1", now)

    async def capacity_notice(self, notice_id: int) -> Row | None:
        return (await self.db.execute(select(legacy).where(
            legacy.c.notice_id == notice_id,
        ).with_for_update())).mappings().one_or_none()

    async def _sync_capacity(self, row: Row, status: str, now: datetime) -> None:
        if row["object_type"] != "capacity":
            return
        state = {"sent": "sent", "uncertain": "uncertain", "sending": "sending", "pending": "waiting"}
        current = "waiting" if row["status"] == "pending" and status in {"sending", "suppressed"} else "sending"
        await self.db.execute(update(legacy).where(
            legacy.c.notice_id == row["object_id"], legacy.c.status == current,
        ).values(status=state.get(status, "suppressed"), claimed_at=now if status == "sending" else None,
                 sent_at=now if status == "sent" else None))

    async def dispatch_due(self, now: datetime, limit: int) -> list[int]:
        ids = list((await self.db.scalars(select(d.delivery_id).where(
            d.status == "pending", d.next_attempt_at <= now, d.enqueue_after <= now,
        ).order_by(d.enqueue_after, d.delivery_id).limit(limit).with_for_update(skip_locked=True))).all())
        if ids:
            await self.db.execute(update(deliveries).where(d.delivery_id.in_(ids)).values(
                enqueue_after=now + timedelta(seconds=45),
            ))
        return ids

    async def lock(self, delivery_id: int) -> Row | None:
        return (await self.db.execute(select(deliveries).where(
            d.delivery_id == delivery_id,
        ).with_for_update(skip_locked=True))).mappings().one_or_none()

    async def postpone(self, delivery_id: int, due: datetime) -> None:
        await self.db.execute(update(deliveries).where(
            d.delivery_id == delivery_id, d.status == "pending",
        ).values(next_attempt_at=due, enqueue_after=due))

    async def suppress(self, row: Row, now: datetime, reason: str) -> None:
        await self.db.execute(update(deliveries).where(d.delivery_id == row["delivery_id"]).values(
            status="suppressed", finished_at=now, result=reason,
        ))
        await self._sync_capacity(row, "suppressed", now)

    async def begin(self, row: Row, now: datetime, language: str, rate: int) -> UUID | None:
        # Count actual starts globally and per customer, across concurrent worker replicas.
        locked = await self.db.scalar(text("SELECT pg_try_advisory_xact_lock(213015, 23)"))
        if not locked:
            await self.postpone(row["delivery_id"], now + timedelta(seconds=1))
            return None
        throttle = await self.db.scalar(select(func.max(a.retry_after)).where(
            a.reason == "rate_limit", a.retry_after > now,
        ))
        if throttle:
            await self.postpone(row["delivery_id"], throttle)
            return None
        recent = (await self.db.execute(select(d.user_id).select_from(attempts.join(deliveries)).where(
            a.started_at > now - timedelta(seconds=1),
        ).limit(rate))).scalars().all()
        if len(recent) >= rate or row["user_id"] in recent:
            await self.postpone(row["delivery_id"], now + timedelta(seconds=1))
            return None
        token = uuid4()
        await self.db.execute(update(deliveries).where(d.delivery_id == row["delivery_id"]).values(
            attempts=d.attempts + 1, lease_token=token, status="sending", result=None, language=language,
            lease_expires_at=now + timedelta(seconds=60),
        ))
        await self.db.execute(attempts.insert().values(
            delivery_id=row["delivery_id"], attempt=row["attempts"] + 1, started_at=now, outcome="sending",
        ))
        await self._sync_capacity(row, "sending", now)
        return token

    async def finish(
        self, delivery_id: int, token: UUID, now: datetime, outcome: str, reason: str,
        retry_at: datetime | None = None,
    ) -> str:
        status = "pending" if retry_at else "failed" if outcome == "temporary" else outcome
        values = dict(status=status, lease_token=None, lease_expires_at=None,
                      result=reason, finished_at=None if retry_at else now)
        if retry_at:
            values.update(next_attempt_at=retry_at, enqueue_after=retry_at)
        row = (await self.db.execute(update(deliveries).where(
            d.delivery_id == delivery_id, d.status == "sending", d.lease_token == token,
        ).values(**values).returning(deliveries))).mappings().one_or_none()
        if not row:
            return "superseded"
        await self.db.execute(update(attempts).where(
            a.delivery_id == delivery_id, a.attempt == row["attempts"], a.outcome == "sending",
        ).values(outcome=outcome, reason=reason, finished_at=now, retry_after=retry_at))
        await self._sync_capacity(row, status, now)
        return status

    async def recover(self, now: datetime, limit: int) -> int:
        lost = (await self.db.execute(select(d.delivery_id, d.lease_token).where(
            d.status == "sending", d.lease_expires_at <= now,
        ).order_by(d.lease_expires_at).limit(limit).with_for_update(skip_locked=True))).all()
        for delivery_id, token in lost:
            await self.finish(delivery_id, token, now, "uncertain", "worker_interrupted")
        return len(lost)

    async def on_node(
        self, node_id: int, now: datetime, *, after: int = 0, user_id: int | None = None, limit: int = 100,
    ) -> list[int]:
        s, v, e, sp = subscriptions.c, vpn_configurations.c, server_endpoints.c, subscription_periods.c
        stmt = select(s.user_id).select_from(subscriptions.join(
            vpn_configurations, v.subscription_id == s.subscription_id,
        ).join(server_endpoints, e.server_endpoint_id == v.server_endpoint_id)).where(
            s.user_id > after, s.status == "active", v.status == "active", v.desired_state == "active",
            e.node_id == node_id, select(sp.subscription_period_id).where(
                sp.subscription_id == s.subscription_id, sp.is_paid.is_(True),
                sp.starts_at <= now, sp.expires_at > now,
            ).exists(),
        )
        if user_id is not None:
            stmt = stmt.where(s.user_id == user_id)
        return list((await self.db.scalars(stmt.distinct().order_by(s.user_id).limit(limit))).all())

    async def counts(self) -> dict[str, int]:
        rows = await self.db.execute(select(d.status, func.count()).where(
            d.status.in_(("pending", "sending", "uncertain")),
        ).group_by(d.status))
        return {key: count for key, count in rows}
