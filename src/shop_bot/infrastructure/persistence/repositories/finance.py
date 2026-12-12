"""Operational discrepancies. A repeated observation keeps the original deadline and owner."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from shop_bot.infrastructure.persistence.sqlalchemy.tables import payment_cases as cases


class FinanceRepository:
    def __init__(self, connection: AsyncConnection) -> None:
        self.connection = connection

    async def report(
        self, *, key: str, kind: str, provider: str, now: datetime, details: dict[str, Any],
        order_id: int | None = None, attempt_id: int | None = None,
        payment_id: str | None = None, refund_id: str | None = None, event_id: int | None = None,
    ) -> int:
        values = {
            "payment_order_id": order_id, "payment_attempt_id": attempt_id, "provider_payment_id": payment_id,
            "provider_refund_id": refund_id, "payment_event_id": event_id, "details": details, "updated_at": now,
        }
        stmt = insert(cases).values(
            case_key=key, kind=kind, provider=provider, created_at=now,
            due_at=now + timedelta(minutes=30), **values,
        ).on_conflict_do_update(
            index_elements=[cases.c.case_key], index_where=text("status <> 'closed'"),
            set_={**{k: v for k, v in values.items() if v is not None}, "occurrences": cases.c.occurrences + 1},
        ).returning(cases.c.payment_case_id)
        return int((await self.connection.execute(stmt)).scalar_one())

    async def resolve(self, key: str, *, now: datetime, reason: str) -> None:
        await self.connection.execute(
            update(cases).where(cases.c.case_key == key, cases.c.status != "closed")
            .values(status="closed", resolution=reason, closed_at=now, updated_at=now)
        )
