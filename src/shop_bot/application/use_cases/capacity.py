from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from shop_bot.application.use_cases.plan_switch import bind_transition

from shop_bot.application.ports import JobQueue, UnitOfWorkFactory
from shop_bot.application.delivery import recover_batch
from shop_bot.application.job_names import JobName
from shop_bot.core.exceptions import CapacityUnavailable, ConflictError, SalesPaused
from shop_bot.domain.entities.payment import PaymentOrder
from shop_bot.domain.repositories.interfaces import UnitOfWork
from shop_bot.domain.services.capacity import CapacityPolicy
from shop_bot.domain.services.node_selection import WeightedNodeSelector

Row = Mapping[str, Any]


@dataclass(slots=True)
class Capacity:
    policy: CapacityPolicy
    uow_factory: UnitOfWorkFactory
    clock: Callable[[], datetime]
    job_queue: JobQueue
    selector: WeightedNodeSelector = field(default_factory=WeightedNodeSelector)

    async def stock(self, uow: UnitOfWork, *, server_id: int = 0, order_id: int = 0) -> tuple[datetime, list[Row]]:
        rows = await uow.capacity.inventory(self.clock(), server_id=server_id)
        keys = tuple(sorted({r["pool_id"] for r in rows}))
        await uow.capacity.lock_pools(keys)
        # Re-read after the lock, not from the pre-lock snapshot. New pools wait for the next pass.
        now = self.clock()
        latest = await uow.capacity.inventory(now, server_id=server_id, exclude_order=order_id)
        return now, [r for r in latest if r["pool_id"] in keys]

    async def select(
        self, uow: UnitOfWork, *, server_id: int, order_id: int, paid: bool,
    ) -> tuple[datetime, Row | None]:
        now, rows = await self.stock(uow, server_id=server_id, order_id=order_id)
        preferred = await uow.capacity.held(order_id, now) if order_id else None
        options = {}
        candidates = []
        blocked: dict[int, bool] = {}
        for row in rows:
            candidate, state = self.policy.evaluate(row, now, paid=paid)
            if state != "open":
                continue
            if (preferred and preferred["server_endpoint_id"] == candidate.endpoint_id
                    and preferred["node_id"] == row["node_id"]):
                return now, row
            location = row["server_id"]
            if location not in blocked:
                blocked[location] = await uow.capacity.earlier_waiter(
                    order_id=order_id, server_id=location, now=now,
                )
            if blocked[location]:
                continue
            candidates.append(candidate)
            options[candidate.endpoint_id] = row
        selected = self.selector.select(candidates, now=now, policy=self.policy.availability)
        return now, options.get(selected.endpoint_id) if selected else None

    async def offer(self, *, telegram_id: int, tariff_id: int, server_id: int | None = None) -> dict[str, Any]:
        async with self.uow_factory() as uow:
            owner = await uow.users.get_user_by_contact("telegram_id", str(telegram_id))
            active = await uow.subscriptions.get_active_entity_for_user(owner["user_id"]) if owner else None
            profile = await uow.vpn.get_active_entity_for_subscription(active.id) if active and active.id else None
            location = await uow.capacity.location(profile.server_endpoint_id) if profile else None
            options = {}
            now = self.clock()
            if not self.policy.enabled:
                return {"enabled": False, "locations": [], "current_server_id": location, "requested_server_id": server_id}
            rows = await uow.capacity.inventory(now)
            incident = await uow.audit.pilot()
            paused = self.policy.sales_paused or incident["paused"] or (
                bool(rows) and all(not row["sales_enabled"] for row in rows)
            )
            if paused and active and active.id and not await uow.subscriptions.get_current_period_entity(active.id, now):
                profile = None
            for row in rows:
                place = row["server_id"]
                _, state = self.policy.evaluate(row, now)
                renewal = bool(profile and location == place and active and active.tariff_id == tariff_id)
                if paused and not renewal:
                    continue
                same = bool(profile and location == place)
                change = bool(active and (active.tariff_id != tariff_id or (profile and not same)))
                if state != "open" and not same:
                    continue
                if not same and await uow.capacity.earlier_waiter(order_id=0, server_id=place, now=now):
                    continue
                options[place] = {"server_id": place, "name": row["server_name"],
                                  "renewal": renewal, "transition": change}
            return {"enabled": self.policy.enabled, "paused": paused, "locations": list(options.values()),
                    "current_server_id": location, "requested_server_id": server_id}

    async def allow_during_pause(
        self, uow: UnitOfWork, order: PaymentOrder, *, server_id: int | None, transition_id: UUID | None,
    ) -> None:
        if not self.policy.sales_paused and not (await uow.audit.pilot())["paused"]:
            return
        current = await uow.subscriptions.get_active_entity_for_user(order.user_id, for_update=True)
        if current and current.id and current.tariff_id == order.tariff_id and not transition_id:
            profile = await uow.vpn.get_active_entity_for_subscription(current.id)
            if (profile and (not server_id or await uow.capacity.location(profile.server_endpoint_id) == server_id)
                    and await uow.subscriptions.get_current_period_entity(current.id, self.clock())):
                return
        raise SalesPaused("New sales paused")

    async def checkout(
        self, uow: UnitOfWork, order: PaymentOrder, *, server_id: int | None, transition_id: UUID | None = None,
    ) -> None:
        assert order.id is not None
        active = await uow.subscriptions.get_active_entity_for_user(order.user_id, for_update=True)
        if transition_id:
            return await bind_transition(self, uow, order, active, transition_id=transition_id, server_id=server_id)
        profile = await uow.vpn.get_active_entity_for_subscription(active.id) if active and active.id else None
        current = await uow.capacity.location(profile.server_endpoint_id) if profile else None
        kind = "first"
        if active and active.tariff_id != order.tariff_id:
            kind = "change"
        elif profile:
            kind = "relocation" if server_id and server_id != current else "renewal"
        if kind in {"relocation", "change"}:
            raise ConflictError("A scheduled switch must be confirmed before checkout")
        now = self.clock()
        expires = None
        if kind == "renewal" and profile:
            endpoint_id = profile.server_endpoint_id
        else:
            now, row = await self.select(uow, server_id=server_id or 0, order_id=order.id, paid=False)
            if not row:
                raise CapacityUnavailable("No seats for the selected location")
            endpoint_id = row["server_endpoint_id"]
            expires = now + timedelta(minutes=self.policy.hold_minutes)
            await uow.capacity.reserve(order.id, row, now=now, until=expires)
            candidate, _ = self.policy.evaluate(row, now)
            if candidate.effective_clients + 1 >= (candidate.max_clients or 0):
                await uow.capacity.gate(row["pool_id"], now=now, blocked_at=now, available_since=None)
        await uow.capacity.create(
            order.id, purchase_kind=kind, requested_server_id=server_id, server_endpoint_id=endpoint_id,
            updated_at=now,
        )
        order.metadata = {
            **order.metadata, "capacity": {"kind": kind, "server_id": server_id,
                                          "held_until": expires.isoformat() if expires else None},
        }
        await uow.payments.save_order_entity(order)

    # Rebuild delivery from PostgreSQL after a missing queue message.
    async def wake(self) -> dict[str, int]:
        async with self.uow_factory() as uow:
            subscriptions = await uow.capacity.waiting_subscriptions(100)
        return await recover_batch(self.job_queue, JobName.PROVISION_SUBSCRIPTION, subscriptions)

    async def run_due(self) -> dict[str, int]:
        async with self.uow_factory() as uow:
            expired = await uow.capacity.expire(self.clock())
        return {"expired": expired, **await self.wake()}
