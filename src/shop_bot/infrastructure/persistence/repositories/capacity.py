"""Reservations and paid delivery. All state changes share the caller's transaction."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from shop_bot.domain.repositories.interfaces import NotificationRepository
from shop_bot.infrastructure.persistence.sqlalchemy.tables import (
    access_fulfillments as work, capacity_reservations as holds, capacity_sales as sales,
    capacity_notices as notices, capacity_compensations as compensation, user_contacts,
    tariff_transitions as plans, vpn_configurations as profiles,
    nodes, payment_orders as orders, server_endpoints as endpoints, subscription_periods as periods,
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
    SELECT coalesce(e.node_id,0) AS pool_id, count(*) AS waiting, min(coalesce(f.delivery_due_at,f.paid_at)) AS oldest
      FROM access_fulfillments f JOIN server_endpoints e USING (server_endpoint_id)
     WHERE f.status IN ('paid_waiting','issuing','refund_requested')
     GROUP BY 1
)
SELECT e.*, s.server_name, s.host, coalesce(e.node_id, 0) AS pool_id,
       (e.is_enabled AND s.is_enabled AND coalesce(n.is_enabled,e.node_id IS NULL)) AS enabled,
       n.display_name AS node_name, h.health_status, h.last_checked_at, h.active_clients, h.max_clients, n.selection_weight,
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
    def __init__(
        self, connection: AsyncConnection, *, notifications: NotificationRepository | None = None,
    ) -> None:
        self.notifications = notifications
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

    async def location_counts(self, now: datetime) -> list[Row]:
        result = await self.connection.execute(text("""
            SELECT e.server_id, coalesce(e.node_id,0) AS pool_id, count(*) FILTER(WHERE kind='held') AS held,
                   count(*) FILTER(WHERE kind='waiting') AS waiting, min(paid_at) AS oldest
              FROM (
                    SELECT server_endpoint_id, 'held' AS kind, NULL::timestamptz AS paid_at
                      FROM capacity_reservations WHERE status='held' AND expires_at>:now
                    UNION ALL
                    SELECT server_endpoint_id, 'waiting', coalesce(delivery_due_at,paid_at) FROM access_fulfillments
                     WHERE status IN ('paid_waiting','issuing','refund_requested')
              ) claims JOIN server_endpoints e USING (server_endpoint_id)
             GROUP BY 1,2
        """), {"now": now})
        return list(result.mappings().all())

    async def deliveries(self, *, due: datetime | None = None, limit: int = 100) -> list[Row]:
        started = func.coalesce(work.c.delivery_due_at, work.c.paid_at)
        query = select(work, started.label("waiting_since"), orders.c.user_id, orders.c.tariff_id, orders.c.provider).join(
            orders, orders.c.payment_order_id == work.c.payment_order_id,
        ).where(work.c.status.in_(("paid_waiting", "issuing", "refund_requested")), orders.c.status == "paid")
        if due is not None:
            query = query.where(
                work.c.status != "refund_requested",
                ((work.c.alerted_at.is_(None)) & (started <= due - timedelta(minutes=5)))
                | ((work.c.offered_at.is_(None)) & (started <= due - timedelta(minutes=30))),
            ).with_for_update(of=work, skip_locked=True)
        result = await self.connection.execute(query.order_by(started, work.c.payment_order_id).limit(limit))
        return list(result.mappings().all())

    async def notice(self, *, key: str, now: datetime, **values: Any) -> None:
        notice_id = await self.connection.scalar(
            insert(notices).values(request_key=key, created_at=now, check_after=now, **values)
            .on_conflict_do_nothing().returning(notices.c.notice_id)
        )
        if notice_id and self.notifications and self.notifications.enabled:
            await self.notifications.plan(values["user_id"], values["kind"], "capacity", notice_id, "1", now)

    async def next_notice(self, now: datetime) -> Row | None:
        await self.connection.execute(update(notices).where(
            notices.c.status == "sending", notices.c.claimed_at <= now - timedelta(minutes=10),
        ).values(status="uncertain"))
        contact = select(user_contacts.c.contact_value).where(
            user_contacts.c.user_id == notices.c.user_id, user_contacts.c.contact_type == "telegram_id",
        ).order_by(user_contacts.c.user_contact_id).limit(1).scalar_subquery()
        result = await self.connection.execute(
            select(notices, contact.label("telegram_id")).where(
                notices.c.status == "waiting", notices.c.check_after <= now,
            ).order_by(notices.c.kind != "delay", notices.c.check_after, notices.c.notice_id)
            .limit(1).with_for_update(of=notices, skip_locked=True)
        )
        return result.mappings().one_or_none()

    async def amend_notice(self, notice_id: int, **values: Any) -> None:
        await self.connection.execute(update(notices).where(notices.c.notice_id == notice_id).values(**values))

    async def incident(self, incident_id: UUID) -> Row | None:
        return (await self.connection.execute(select(compensation).where(
            compensation.c.incident_id == incident_id,
        ))).mappings().one_or_none()

    async def loss_evidence(self, subscription_id: int, period_id: int, start: datetime, end: datetime) -> Row:
        # Only a first activation on a subscription with unambiguous delivery history is admissible.
        result = await self.connection.execute(text("""
            SELECT least(min(a.created_at),
                         (SELECT min(completed_at) FROM node_tasks WHERE subscription_id=:sid
                            AND operation='provision_client' AND status='succeeded'),
                         (SELECT min(completed_at) FROM panel_provision_tasks WHERE subscription_id=:sid
                            AND status='succeeded')) AS first_activation,
                   count(DISTINCT v.vpn_configuration_id) AS profiles,
                   EXISTS (SELECT 1 FROM capacity_compensations
                            WHERE subscription_period_id=:pid AND lost_from<:until AND lost_until>:since) AS duplicate,
                   EXISTS (SELECT 1 FROM subscription_periods p JOIN subscriptions s USING (subscription_id)
                            WHERE s.user_id=(SELECT user_id FROM subscriptions WHERE subscription_id=:sid)
                              AND p.subscription_period_id<>:pid AND p.is_paid AND p.expires_at>:since) AS other_period
              FROM vpn_configurations v LEFT JOIN audit_events a
                ON a.aggregate_type='vpn_configuration' AND a.aggregate_id=v.vpn_configuration_id
               AND a.event_name='vpn_configuration_activated'
             WHERE v.subscription_id=:sid
        """), {"sid": subscription_id, "pid": period_id, "since": start, "until": end})
        return result.mappings().one()

    async def compensate(self, *, incident_id: UUID, period_id: int, extended_until: datetime, **values: Any) -> None:
        await self.connection.execute(insert(compensation).values(
            incident_id=incident_id, subscription_period_id=period_id, extended_until=extended_until, **values,
        ))
        sid = await self.connection.scalar(update(periods).where(
            periods.c.subscription_period_id == period_id,
        ).values(expires_at=extended_until).returning(periods.c.subscription_id))
        if self.notifications and sid:
            await self.notifications.dirty(sid)

    async def create_plan(self, **values: Any) -> Row:
        return (await self.connection.execute(insert(plans).values(**values).returning(plans))).mappings().one()

    async def plan(self, transition_id: UUID, *, lock: bool = False) -> Row | None:
        query = select(plans).where(plans.c.transition_id == transition_id)
        return (await self.connection.execute(query.with_for_update() if lock else query)).mappings().one_or_none()

    async def plan_for_order(self, order_id: int, *, lock: bool = False) -> Row | None:
        query = select(plans).where(plans.c.payment_order_id == order_id)
        return (await self.connection.execute(query.with_for_update() if lock else query)).mappings().one_or_none()

    async def other_plan(self, user_id: int, *, exclude: int = 0) -> bool:
        return bool(await self.connection.scalar(select(select(plans.c.transition_id).where(
            plans.c.user_id == user_id, plans.c.payment_order_id != exclude,
            plans.c.status.in_(("awaiting", "scheduled", "review", "refund_requested")),
        ).exists())))

    async def amend_plan(self, transition_id: UUID, *, now: datetime, **values: Any) -> Row:
        return (await self.connection.execute(
            update(plans).where(plans.c.transition_id == transition_id)
            .values(updated_at=now, **values).returning(plans)
        )).mappings().one()

    async def plans_due(self, now: datetime, limit: int = 100) -> list[Row]:
        result = await self.connection.execute(select(
            plans.c.payment_order_id, plans.c.revision,
        ).where(
            plans.c.status.in_(("scheduled", "review")),
            (plans.c.checked_at.is_(None)) | (plans.c.checked_at <= now - timedelta(seconds=55))
            | ((plans.c.status == "scheduled") & (plans.c.switch_at <= now)),
        ).order_by(
            ((plans.c.status == "scheduled") & (plans.c.switch_at <= now)).desc(),
            plans.c.checked_at.asc().nulls_first(), plans.c.switch_at, plans.c.payment_order_id,
        ).limit(limit))
        return list(result.mappings().all())

    async def switching(self, subscription_id: int, now: datetime) -> bool:
        return bool(await self.connection.scalar(select(select(plans.c.transition_id).where(
            plans.c.source_subscription_id == subscription_id, plans.c.status == "scheduled",
            plans.c.switch_at <= now, plans.c.switch_at > now - timedelta(minutes=5),
        ).exists())))

    async def old_profile_live(self, subscription_id: int) -> bool:
        return bool(await self.connection.scalar(select(select(profiles.c.vpn_configuration_id).join(
            plans, plans.c.source_subscription_id == profiles.c.subscription_id,
        ).where(
            plans.c.target_subscription_id == subscription_id, plans.c.status == "applied",
            profiles.c.status.in_(("provisioning", "active", "failed", "revoking", "revoke_failed")),
        ).exists())))

    async def move_profile(
        self, configuration_id: int, *, source: int, target: int, generation: int,
    ) -> None:
        # Keep the remote identity and its expiry history on a compatible route.
        result = await self.connection.execute(update(profiles).where(
            profiles.c.vpn_configuration_id == configuration_id, profiles.c.subscription_id == source,
            profiles.c.status == "active", profiles.c.desired_state == "active", profiles.c.generation == generation,
        ).values(subscription_id=target).returning(profiles.c.vpn_configuration_id))
        if result.scalar_one_or_none() is None:
            raise RuntimeError("The original profile changed while switching plans")

    async def operating_health(self, now: datetime) -> Row:
        return (await self.connection.execute(text("""
            SELECT
              (SELECT count(*) FROM vpn_expiry_states WHERE status='mismatch') AS expiry_mismatches,
              (SELECT count(*) FROM access_fulfillments WHERE status IN ('paid_waiting','issuing')) AS waiting,
              (SELECT coalesce(max(extract(epoch FROM (CAST(:now AS timestamptz)-coalesce(delivery_due_at,paid_at)))),0)
                 FROM access_fulfillments WHERE status IN ('paid_waiting','issuing')) AS oldest,
              (SELECT count(*) FROM payment_events WHERE event_type='refund.succeeded'
                 AND status IN ('received','processing','failed') AND received_at < CAST(:now AS timestamptz) - interval '5 minutes')
                 AS stalled_refunds,
              (SELECT count(*) FROM payment_cases WHERE status<>'closed' AND due_at <= :now) AS overdue_cases,
              (SELECT count(*) FROM capacity_notices WHERE status='uncertain') AS uncertain_notices
        """), {"now": now})).mappings().one()
