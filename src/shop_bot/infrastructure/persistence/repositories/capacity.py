"""Reservations and paid delivery. All state changes share the caller's transaction."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from shop_bot.infrastructure.persistence.sqlalchemy.tables import (
    access_fulfillments as work, capacity_reservations as holds, capacity_sales as sales,
    nodes, payment_orders as orders, server_endpoints as endpoints,
)

Row = Mapping[str, Any]

# Pool zero represents the one configured direct panel, across all of its addresses.
_INVENTORY = text("""
WITH occupied AS (
    SELECT coalesce(e.node_id,0) AS pool_id, count(*) AS assigned
      FROM vpn_configurations v JOIN server_endpoints e USING (server_endpoint_id)
     WHERE v.status IN ('provisioning','active','failed','revoking','revoke_failed')
     GROUP BY 1
), reserved AS (
    SELECT coalesce(node_id,0) AS pool_id, sum(units) AS held
      FROM capacity_reservations
     WHERE status='held' AND expires_at>:now AND payment_order_id<>:exclude_order
     GROUP BY 1
), waiting AS (
    SELECT coalesce(e.node_id,0) AS pool_id, count(*) AS waiting, min(f.paid_at) AS oldest
      FROM access_fulfillments f JOIN server_endpoints e USING (server_endpoint_id)
     WHERE f.status IN ('paid_waiting','issuing','refund_requested')
     GROUP BY 1
)
SELECT e.*, s.server_name, s.host, coalesce(e.node_id, 0) AS pool_id,
       (e.is_enabled AND s.is_enabled AND coalesce(n.is_enabled,e.node_id IS NULL)) AS enabled,
       h.health_status, h.last_checked_at, h.active_clients, h.max_clients, n.selection_weight,
       coalesce(c.assigned,0) AS assigned, coalesce(r.held,0) AS held,
       coalesce(w.waiting,0) AS waiting, w.oldest,
       coalesce(g.enabled,true) AS sales_enabled, g.blocked_at, g.available_since, g.reason
  FROM server_endpoints e
  JOIN servers s USING (server_id)
  LEFT JOIN nodes n ON n.node_id=e.node_id
  LEFT JOIN node_status h ON h.node_id=e.node_id
  LEFT JOIN occupied c ON c.pool_id=coalesce(e.node_id,0)
  LEFT JOIN reserved r ON r.pool_id=coalesce(e.node_id,0)
  LEFT JOIN waiting w ON w.pool_id=coalesce(e.node_id,0)
  LEFT JOIN capacity_sales g ON g.pool_id=coalesce(e.node_id,0)
 WHERE (:server_id=0 OR e.server_id=:server_id)
 ORDER BY pool_id,e.server_endpoint_id
""")


class CapacityRepository:
    def __init__(self, connection: AsyncConnection) -> None:
        self.connection = connection

    async def inventory(self, now: datetime, *, server_id: int = 0, exclude_order: int = 0) -> list[Row]:
        result = await self.connection.execute(_INVENTORY, {
            "now": now, "server_id": server_id, "exclude_order": exclude_order,
        })
        return list(result.mappings().all())

    async def lock_pools(self, pool_ids: tuple[int, ...]) -> None:
        if 0 in pool_ids:
            await self.connection.execute(select(func.pg_advisory_xact_lock(0x50564E, 20)))
        # Every address on a node contends for the same lock as provisioning.
        if pool_ids:
            await self.connection.execute(
                select(nodes.c.node_id).where(nodes.c.node_id.in_(pool_ids))
                .order_by(nodes.c.node_id).with_for_update(key_share=True)
            )

    async def location(self, endpoint_id: int) -> int | None:
        return await self.connection.scalar(select(endpoints.c.server_id).where(endpoints.c.server_endpoint_id == endpoint_id))

    async def reserve(self, order_id: int, endpoint: Row, *, now: datetime, until: datetime) -> None:
        await self.connection.execute(insert(holds).values(
            payment_order_id=order_id, node_id=endpoint["node_id"], server_endpoint_id=endpoint["server_endpoint_id"],
            created_at=now, expires_at=until,
        ))

    async def held(self, order_id: int, now: datetime) -> Row | None:
        return (await self.connection.execute(select(holds).where(
            holds.c.payment_order_id == order_id, holds.c.status == "held", holds.c.expires_at > now,
        ))).mappings().one_or_none()

    async def release(self, order_id: int, *, now: datetime, configuration_id: int | None = None) -> None:
        await self.connection.execute(
            update(holds).where(holds.c.payment_order_id == order_id, holds.c.status == "held",
                                holds.c.expires_at <= now).values(status="expired", closed_at=now)
        )
        await self.connection.execute(
            update(holds).where(holds.c.payment_order_id == order_id, holds.c.status == "held")
            .values(status="consumed" if configuration_id else "released",
                    closed_at=now, vpn_configuration_id=configuration_id)
        )

    async def expire(self, now: datetime, limit: int = 200) -> int:
        batch = select(holds.c.reservation_id).where(
            holds.c.status == "held", holds.c.expires_at <= now,
        ).order_by(holds.c.expires_at, holds.c.reservation_id).limit(limit).with_for_update(skip_locked=True)
        changed = await self.connection.execute(
            update(holds).where(holds.c.reservation_id.in_(batch)).values(status="expired", closed_at=now)
            .returning(holds.c.reservation_id)
        )
        return len(changed.all())

    async def create(self, order_id: int, **values: Any) -> None:
        await self.connection.execute(insert(work).values(payment_order_id=order_id, **values))

    async def amend(self, order_id: int, *, now: datetime, **values: Any) -> None:
        await self.connection.execute(
            update(work).where(work.c.payment_order_id == order_id).values(updated_at=now, **values)
        )

    async def get(self, order_id: int, *, lock: bool = False) -> Row | None:
        query = select(work).where(work.c.payment_order_id == order_id)
        return (await self.connection.execute(query.with_for_update() if lock else query)).mappings().one_or_none()

    async def pending(self, subscription_id: int, *, lock: bool = False) -> list[Row]:
        query = (
            select(work, orders.c.user_id, orders.c.tariff_id, orders.c.requested_period_days, orders.c.provider)
            .join(orders, orders.c.payment_order_id == work.c.payment_order_id)
            .where(work.c.subscription_id == subscription_id, work.c.status.in_(("paid_waiting", "issuing")),
                   work.c.paid_at.is_not(None), orders.c.status == "paid")
            .order_by(work.c.paid_at, work.c.payment_order_id)
        )
        result = await self.connection.execute(query.with_for_update(of=work) if lock else query)
        return list(result.mappings().all())

    async def waiting_subscriptions(self, limit: int) -> list[int]:
        rows = await self.connection.scalars(text("""
            SELECT subscription_id FROM access_fulfillments
             WHERE status IN ('paid_waiting','issuing') AND subscription_id IS NOT NULL
             GROUP BY subscription_id ORDER BY min(last_attempt_at) NULLS FIRST, min(paid_at), min(payment_order_id)
             LIMIT :limit
        """), {"limit": limit})
        return list(rows)

    async def earlier_waiter(self, *, order_id: int, server_id: int, now: datetime) -> bool:
        return bool(await self.connection.scalar(text("""
            SELECT EXISTS (
                SELECT 1 FROM access_fulfillments f
                 WHERE f.status='paid_waiting' AND (f.requested_server_id IS NULL OR f.requested_server_id=:server)
                   AND (f.paid_at,f.payment_order_id)<(coalesce(
                       (SELECT paid_at FROM access_fulfillments WHERE payment_order_id=:oid), 'infinity'::timestamptz),:oid)
                   AND NOT EXISTS (SELECT 1 FROM capacity_reservations r WHERE r.payment_order_id=f.payment_order_id
                                    AND r.status='held' AND r.expires_at>:now)
            )
        """), {"oid": order_id, "server": server_id, "now": now}))

    async def gate(self, pool_id: int, *, now: datetime, **values: Any) -> None:
        await self.connection.execute(
            insert(sales).values(pool_id=pool_id, updated_at=now, **values)
            .on_conflict_do_update(index_elements=[sales.c.pool_id], set_={"updated_at": now, **values})
        )

    # Delivery checks also need to recognize a managed task after a full refund.
    async def managed_profile(self, configuration_id: int) -> bool:
        return bool(await self.connection.scalar(select(
            select(work.c.payment_order_id).where(work.c.vpn_configuration_id == configuration_id).exists()
        )))

    # A feature toggle must not bypass outstanding claims on the same capacity.
    async def has_claims(self, now: datetime) -> bool:
        return bool(await self.connection.scalar(text("""
            SELECT EXISTS (SELECT 1 FROM capacity_reservations WHERE status='held' AND expires_at>:now)
                OR EXISTS (SELECT 1 FROM access_fulfillments WHERE status IN ('paid_waiting','issuing'))
        """), {"now": now}))
