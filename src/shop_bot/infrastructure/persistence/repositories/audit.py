from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncConnection

from shop_bot.domain.audit import AuditAggregateType, AuditEventName
from shop_bot.infrastructure.persistence.sqlalchemy.tables import audit_events


class AuditRepository:
    def __init__(self, connection: AsyncConnection) -> None:
        self.connection = connection

    async def pilot(self, *, update: bool = False) -> dict[str, Any]:
        # New invoices may proceed together. A stop waits for existing claims
        # and commits before any later buyer can read the previous decision.
        lock = func.pg_advisory_xact_lock if update else func.pg_advisory_xact_lock_shared
        await self.connection.execute(select(lock(0x50564E, 21)))
        a = audit_events.c
        event = (await self.connection.execute(
            select(a.audit_event_id, a.payload, a.created_at).where(
                a.aggregate_type == AuditAggregateType.PILOT.value, a.aggregate_id == 1,
                a.event_name == AuditEventName.PILOT_SALES.value,
            ).order_by(a.audit_event_id.desc()).limit(1)
        )).mappings().one_or_none()
        if event is None:
            return {"revision": 0, "paused": False, "action": "initial"}
        data = dict(event["payload"])
        return {**data, "revision": event["audit_event_id"], "at": event["created_at"],
                "paused": data.get("action") != "resume"}

    async def append(
        self,
        *,
        event_name: AuditEventName,
        aggregate_type: AuditAggregateType,
        aggregate_id: int,
        payload: Mapping[str, Any] | None = None,
        created_at: datetime | None = None,
    ) -> int:
        values: dict[str, Any] = {
            "event_name": event_name.value,
            "aggregate_type": aggregate_type.value,
            "aggregate_id": aggregate_id,
            "payload": dict(payload or {}),
        }
        if created_at is not None:
            values["created_at"] = created_at
        result = await self.connection.execute(
            audit_events.insert()
            .values(**values)
            .returning(audit_events.c.audit_event_id)
        )
        return int(result.scalar_one())
