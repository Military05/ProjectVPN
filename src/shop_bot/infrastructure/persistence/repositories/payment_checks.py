from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from shop_bot.infrastructure.persistence.sqlalchemy.tables import payment_checks as checks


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
