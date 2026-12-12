from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from shop_bot.core.exceptions import ConflictError
from shop_bot.infrastructure.persistence.sqlalchemy.tables import (
    payment_effects, payment_refund_requests as requests, payment_refund_scans as scans, provider_transactions,
)


class RefundRepository:
    def __init__(self, connection: AsyncConnection) -> None:
        self.connection = connection

    async def claim_scan(self, provider: str, *, now: datetime, lease_seconds: int) -> Mapping[str, Any] | None:
        await self.connection.execute(
            insert(scans).values(provider=provider, next_scan_at=now).on_conflict_do_nothing()
        )
        row = await self.get_scan(provider)
        if (row is None or row["next_scan_at"] > now
                or (row["lease_expires_at"] and row["lease_expires_at"] > now)):
            return None
        # Freeze the half-open time range and the provider filters until the final page.
        through = row["completed_until"]
        start = row["window_start"] or (through - timedelta(days=2) if through else now - timedelta(days=30))
        end = row["window_end"] or min(now, start + timedelta(days=30))
        if end <= start or (through and end <= through):
            return None
        return (await self.connection.execute(
            update(scans).where(scans.c.provider == provider).values(
                lease_token=uuid4(), lease_expires_at=now + timedelta(seconds=lease_seconds),
                window_start=start, window_end=end,
            ).returning(scans)
        )).mappings().one()

    async def get_scan(self, provider: str) -> Mapping[str, Any] | None:
        return (await self.connection.execute(
            select(scans).where(scans.c.provider == provider).with_for_update()
        )).mappings().one_or_none()

    async def finish_scan(
        self, row: Mapping[str, Any], *, now: datetime, cursor: str | None = None, issue: str | None = None,
    ) -> None:
        values: dict[str, Any] = {"lease_token": None, "lease_expires_at": None, "last_issue": issue}
        if issue:
            failures = row["failures"] + 1
            values.update(failures=failures, next_scan_at=now + timedelta(minutes=min(60, 2 ** min(6, failures - 1))))
            if issue == "invalid_cursor":
                values.update(page_cursor=None, page_number=0)
        elif cursor:
            values.update(failures=0, page_cursor=cursor, page_number=row["page_number"] + 1, next_scan_at=now)
        else:
            end = row["window_end"]
            values.update(
                window_start=None, window_end=None, completed_until=end, page_cursor=None, failures=0, page_number=0,
                next_scan_at=now if end < now - timedelta(minutes=10) else now + timedelta(minutes=10),
            )
        saved = await self.connection.scalar(update(scans).where(
            scans.c.provider == row["provider"], scans.c.lease_token == row["lease_token"],
            scans.c.lease_expires_at > now,
        ).values(**values).returning(scans.c.provider))
        if not saved:
            raise ConflictError("Refund page lease expired")

    async def get_request(self, request_id: UUID, *, lock: bool = False) -> Mapping[str, Any] | None:
        stmt = select(requests).where(requests.c.request_id == request_id)
        return (await self.connection.execute(stmt.with_for_update() if lock else stmt)).mappings().one_or_none()

    async def add_request(self, values: Mapping[str, Any]) -> Mapping[str, Any]:
        row = (await self.connection.execute(
            insert(requests).values(**values).on_conflict_do_nothing().returning(requests)
        )).mappings().one_or_none()
        if not row:
            raise ConflictError("An existing refund request requires reconciliation")
        return row

    async def change_request(self, request_id: UUID, **values: Any) -> Mapping[str, Any]:
        try:
            return (await self.connection.execute(
                update(requests).where(requests.c.request_id == request_id).values(**values).returning(requests)
            )).mappings().one()
        except IntegrityError as exc:
            raise ConflictError("The provider refund already belongs to a request") from exc

    async def has_effect(
        self, provider: str, refund_id: str, *, attempt_id: int, amount_minor: int, currency: str,
    ) -> bool:
        e, t = payment_effects.c, provider_transactions.c
        return bool(await self.connection.scalar(select(
            select(e.provider_transaction_id).select_from(payment_effects.join(provider_transactions)).where(
                e.provider == provider, e.operation_id == refund_id, e.kind == "refund_succeeded",
                t.payment_attempt_id == attempt_id, t.amount_minor == amount_minor, t.currency == currency,
            ).exists()
        )))

    async def match(
        self, provider: str, refund_id: str, *, attempt_id: int, amount_minor: int, currency: str,
        event_id: int, now: datetime,
    ) -> str | None:
        row = (await self.connection.execute(select(requests).where(
            requests.c.provider == provider, requests.c.provider_refund_id == refund_id,
        ).with_for_update())).mappings().one_or_none()
        if not row:
            return None
        if (row["payment_attempt_id"] != attempt_id or row["amount_minor"] != amount_minor
                or row["currency"] != currency or row["status"] == "cancelled"):
            return "mismatch"
        if row["status"] == "waiting":
            await self.change_request(
                row["request_id"], status="confirmed", payment_event_id=event_id, last_checked_at=now, last_issue=None,
            )
        return str(row["request_id"])
