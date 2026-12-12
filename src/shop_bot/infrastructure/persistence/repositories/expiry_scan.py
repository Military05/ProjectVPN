"""Bounded candidate selection, progress and cross-worker reconciliation quotas."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import and_, case, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from shop_bot.domain.entities.vpn_expiry import as_utc
from shop_bot.infrastructure.persistence.sqlalchemy.tables import (
    server_endpoints as endpoints,
    vpn_configurations as vpn,
    vpn_expiry_scan as scan,
    vpn_expiry_states as states,
    vpn_expiry_tasks as tasks,
)


_CURRENT = and_(
    states.c.vpn_configuration_id == vpn.c.vpn_configuration_id,
    states.c.vpn_generation == vpn.c.generation,
    states.c.server_endpoint_id == vpn.c.server_endpoint_id,
)
_ACTIVE = and_(vpn.c.status == "active", vpn.c.desired_state == "active")


class ExpiryScanRepository:
    def __init__(self, connection: AsyncConnection) -> None:
        self.connection = connection

    async def cursor(self) -> int:
        return int(await self.connection.scalar(select(scan.c.after_id)) or 0)

    async def advance(self, after_id: int) -> None:
        # A page may contain only expired or unroutable entries and consume
        # no read slots. Persist progress even before the first reservation.
        await self.connection.execute(
            insert(scan).values(
                scan_id=1, after_id=after_id, window_start=datetime(1970, 1, 1, tzinfo=UTC),
            ).on_conflict_do_update(index_elements=[scan.c.scan_id], set_={"after_id": after_id})
        )

    async def reserve(self, *, now: datetime, repair: bool, limit: int) -> bool:
        """A read consumes one slot before I/O, a repair only when its intent commits."""
        if limit <= 0:
            return False
        minute = as_utc(now).replace(second=0, microsecond=0)
        await self.connection.execute(
            insert(scan).values(scan_id=1, window_start=minute).on_conflict_do_nothing()
        )
        bucket = scan.c.repairs if repair else scan.c.reads
        new_window = scan.c.window_start < minute
        take = update(scan).where(
            scan.c.scan_id == 1,
            new_window | ((scan.c.window_start == minute) & (bucket < limit)),
        ).values(
            window_start=minute,
            reads=case((new_window, 0), else_=scan.c.reads) + int(not repair),
            repairs=case((new_window, 0), else_=scan.c.repairs) + int(repair),
        ).returning(scan.c.scan_id)
        return await self.connection.scalar(take) is not None

    async def candidates(
        self, *, direct: bool, node_ids: frozenset[int], after_id: int,
        priority: bool, near: datetime, checked_before: datetime, limit: int,
    ) -> list[int]:
        ident = vpn.c.vpn_configuration_id
        node_id = endpoints.c.node_id
        permitted = node_id.in_(node_ids)
        if direct:
            permitted = permitted | node_id.is_(None)
        missing = states.c.vpn_configuration_id.is_(None)
        never_read = and_(
            states.c.desired_expires_at.is_not(None),
            states.c.observed_at.is_(None), states.c.last_error.is_(None),
        )
        changed = and_(states.c.status == "recheck", states.c.last_error.is_(None))
        query = (
            select(ident).select_from(vpn)
            .join(endpoints, endpoints.c.server_endpoint_id == vpn.c.server_endpoint_id)
            .outerjoin(states, _CURRENT)
            .where(
                _ACTIVE, permitted, or_(missing, states.c.status != "pending"),
                or_(missing, never_read, changed, states.c.updated_at <= checked_before),
            )
        )
        if priority:
            # A profile with no paid access belongs to subscription cleanup.
            # It may re-enter the regular sweep when a future period starts.
            query = query.where(or_(
                missing,
                and_(states.c.desired_expires_at.is_not(None), or_(
                    states.c.status != "confirmed", states.c.desired_expires_at <= near,
                    states.c.observed_expires_at <= near,
                )),
            )).order_by(states.c.updated_at.asc().nulls_first(), ident)
        else:
            query = query.where(ident > after_id).order_by(ident)
        return list(await self.connection.scalars(query.limit(limit)))

    async def summaries(self, ids: list[int]) -> list[Mapping[str, Any]]:
        if not ids:
            return []
        query = (
            select(
                vpn.c.vpn_configuration_id, endpoints.c.node_id,
                states.c.status.label("expiry_status"), states.c.desired_expires_at,
                states.c.observed_expires_at, states.c.observed_at,
                states.c.last_error.label("expiry_error"),
            ).select_from(vpn)
            .join(endpoints, endpoints.c.server_endpoint_id == vpn.c.server_endpoint_id)
            .outerjoin(states, _CURRENT)
            .where(_ACTIVE, vpn.c.vpn_configuration_id.in_(ids))
        )
        return list((await self.connection.execute(query)).mappings())

    async def metrics(self, *, now: datetime) -> dict[str, int]:
        mismatch = (states.c.observed_expires_at.is_not(None) & states.c.desired_expires_at.is_not(None)
                    & (states.c.observed_expires_at != states.c.desired_expires_at)
                    & (states.c.observed_expires_at != func.date_trunc("milliseconds", states.c.desired_expires_at)))
        state_counts = (await self.connection.execute(
            select(
                func.count().filter(mismatch).label("mismatches"),
                func.count().filter(states.c.observed_at.is_(None)).label("unverified"),
                func.count().filter(
                    states.c.last_error.is_not(None) & (states.c.last_error != "expiry_mismatch")
                ).label("errors"),
            ).select_from(vpn).outerjoin(states, _CURRENT).where(_ACTIVE)
        )).one()
        live = tasks.c.status.in_(("pending", "in_progress"))
        task_counts = (await self.connection.execute(
            select(
                func.count().filter(live).label("queued"),
                func.min(tasks.c.created_at).filter(live).label("oldest"),
                func.coalesce(func.sum(func.greatest(tasks.c.attempts - 1, 0)), 0).label("retries"),
                func.count().filter(tasks.c.status == "failed").label("failed"),
            )
        )).one()
        age = (now - task_counts.oldest).total_seconds() if task_counts.oldest else 0
        return {
            "mismatches": state_counts.mismatches, "unverified": state_counts.unverified,
            "errors": state_counts.errors, "queued": task_counts.queued,
            "oldest_seconds": max(0, int(age)), "retries": int(task_counts.retries),
            "failed": task_counts.failed,
        }
