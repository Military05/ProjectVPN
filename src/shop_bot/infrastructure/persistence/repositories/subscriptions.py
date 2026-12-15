from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime
from itertools import chain, groupby
from typing import Any

from sqlalchemy import Select, and_, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from shop_bot.domain.entities.subscription import Subscription, SubscriptionPeriod
from shop_bot.domain.services.subscription_access import SubscriptionAccess, calculate_access
from shop_bot.infrastructure.persistence.sqlalchemy.mappers import subscription_from_row, subscription_period_from_row
from shop_bot.infrastructure.persistence.sqlalchemy.tables import subscription_periods, subscriptions, tariff_specs, tariffs, users


ACCESS_BATCH_SIZE = 128


def _access_query(source: Select[Any], now: datetime) -> Select[Any]:
    # Page subscriptions first. One server-side cursor reads the matching
    # periods from a single snapshot, even at READ COMMITTED isolation.
    page = source.subquery("subscription_page")
    sp = subscription_periods.c
    return (
        select(page, subscription_periods)
        .select_from(page.outerjoin(subscription_periods, and_(
            page.c.status == "active",
            sp.subscription_id == page.c.subscription_id,
            sp.is_paid.is_(True),
            sp.expires_at > now,
        )))
        .order_by(
            page.c.created_at.desc(), page.c.subscription_id.desc(),
            sp.starts_at, sp.expires_at, sp.subscription_period_id,
        )
        .execution_options(yield_per=ACCESS_BATCH_SIZE)
    )


class SubscriptionRepository:
    def __init__(
        self, connection: AsyncConnection, *, on_change: Callable[[int], Awaitable[None]] | None = None,
    ) -> None:
        self.on_change = on_change
        self.connection = connection

    async def lock_active_subscription_for_user(self, user_id: int) -> Mapping[str, Any] | None:
        # A first purchase has no subscription row to lock. Serialize writers
        # on the customer, then take a fresh READ COMMITTED snapshot. PostgreSQL
        # FOR NO KEY UPDATE keeps foreign key checks on users compatible.
        await self.connection.execute(
            select(users.c.user_id).where(users.c.user_id == user_id).with_for_update(key_share=True)
        )
        query: Select[Any] = (
            select(subscriptions)
            .where(subscriptions.c.user_id == user_id, subscriptions.c.status == "active")
            .with_for_update()
            .limit(1)
        )
        result = await self.connection.execute(query)
        return result.mappings().first()

    async def get_subscription(self, subscription_id: int) -> Mapping[str, Any] | None:
        result = await self.connection.execute(
            select(subscriptions).where(subscriptions.c.subscription_id == subscription_id).limit(1)
        )
        return result.mappings().first()

    async def create_subscription(
        self,
        user_id: int,
        tariff_id: int,
        status: str,
        created_at: datetime,
    ) -> int:
        result = await self.connection.execute(
            subscriptions.insert()
            .values(
                user_id=user_id,
                tariff_id=tariff_id,
                status=status,
                created_at=created_at,
            )
            .returning(subscriptions.c.subscription_id)
        )
        return int(result.scalar_one())

    async def end_subscription(self, subscription_id: int, ended_at: datetime, status: str = "ended") -> None:
        await self.connection.execute(
            update(subscriptions)
            .where(subscriptions.c.subscription_id == subscription_id)
            .values(status=status, ended_at=ended_at)
        )
        if self.on_change:
            await self.on_change(subscription_id)

    @staticmethod
    def _last_paid_period(subscription_id: int) -> Select[Any]:
        sp = subscription_periods.c
        return (
            select(subscription_periods)
            .where(sp.subscription_id == subscription_id, sp.is_paid.is_(True))
            .order_by(sp.expires_at.desc(), sp.subscription_period_id.desc())
            .limit(1)
        )

    async def lock_last_period(self, subscription_id: int) -> Mapping[str, Any] | None:
        result = await self.connection.execute(self._last_paid_period(subscription_id).with_for_update())
        return result.mappings().first()

    async def create_period(
        self,
        subscription_id: int,
        starts_at: datetime,
        expires_at: datetime,
        *,
        is_paid: bool,
        created_at: datetime,
        payment_order_id: int | None = None,
    ) -> int:
        result = await self.connection.execute(
            subscription_periods.insert()
            .values(
                subscription_id=subscription_id,
                starts_at=starts_at,
                expires_at=expires_at,
                is_paid=is_paid,
                payment_order_id=payment_order_id,
                created_at=created_at,
            )
            .returning(subscription_periods.c.subscription_period_id)
        )
        if self.on_change:
            await self.on_change(subscription_id)
        return int(result.scalar_one())

    async def get_current_period(self, subscription_id: int, now: datetime) -> Mapping[str, Any] | None:
        query: Select[Any] = (
            select(subscription_periods)
            .where(
                subscription_periods.c.subscription_id == subscription_id,
                subscription_periods.c.is_paid.is_(True),
                subscription_periods.c.starts_at <= now,
                subscription_periods.c.expires_at > now,
            )
            .order_by(subscription_periods.c.expires_at.desc())
            .limit(1)
        )
        result = await self.connection.execute(query)
        return result.mappings().first()

    async def _with_access(self, source: Select[Any], now: datetime) -> list[dict[str, Any]]:
        rows: dict[int, dict[str, Any]] = {}
        windows: dict[int, SubscriptionAccess] = {}
        keys = source.selected_columns.keys()
        async with self.connection.stream(_access_query(source, now)) as result:
            async for batch in result.mappings().partitions(ACCESS_BATCH_SIZE):
                for sid, group in groupby(batch, key=lambda row: row["subscription_id"]):
                    first = next(group)
                    if sid not in rows:
                        rows[sid] = {key: first[key] for key in keys}
                    if first["subscription_period_id"] is None:
                        windows[sid] = SubscriptionAccess()
                        continue
                    periods = (
                        subscription_period_from_row({c.name: row[c] for c in subscription_periods.c})
                        for row in chain((first,), group)
                    )
                    windows[sid] = calculate_access(
                        status=rows[sid]["status"], now=now, periods=periods,
                        previous=windows.get(sid, SubscriptionAccess()),
                    )

        for sid, row in rows.items():
            access = windows[sid]
            period = access.current
            row.update(
                subscription_period_id=period.id if period else None,
                starts_at=period.starts_at if period else None,
                expires_at=period.expires_at if period else None,
                access_until=access.access_until,
                next_starts_at=access.next_starts_at,
            )
            state = row["status"]
            if state == "active" and not access.has_access:
                state = "scheduled" if access.next_starts_at is not None else "expired"
            row["access_status"] = state
        return list(rows.values())

    async def access_until(self, subscription_id: int, now: datetime) -> datetime | None:
        """Reuse the paid interval fold, without joining a user's other subscriptions."""
        source = select(subscriptions).where(subscriptions.c.subscription_id == subscription_id)
        rows = await self._with_access(source, now)
        return rows[0]["access_until"] if rows else None

    async def get_current_access_for_user(
        self, user_id: int, now: datetime, *, include_scheduled: bool = False
    ) -> Mapping[str, Any] | None:
        source = (
            select(
                subscriptions, tariffs.c.tariff_name, tariff_specs.c.price_minor,
                tariff_specs.c.currency, tariff_specs.c.period_days, tariff_specs.c.description,
            )
            .join(tariffs, tariffs.c.tariff_id == subscriptions.c.tariff_id)
            .join(tariff_specs, tariff_specs.c.tariff_id == tariffs.c.tariff_id)
            .where(subscriptions.c.user_id == user_id, subscriptions.c.status == "active")
        )
        rows = await self._with_access(source, now)
        if not rows:
            return None
        row = rows[0]
        if row["access_until"] is not None or (include_scheduled and row["next_starts_at"] is not None):
            return row
        return None

    async def list_subscriptions(
        self, limit: int = 100, offset: int = 0, *, now: datetime | None = None
    ) -> list[Mapping[str, Any]]:
        query: Select[Any] = (
            select(
                subscriptions.c.subscription_id,
                subscriptions.c.user_id,
                subscriptions.c.tariff_id,
                subscriptions.c.status,
                subscriptions.c.created_at,
                subscriptions.c.ended_at,
                tariffs.c.tariff_name,
            )
            .join(tariffs, tariffs.c.tariff_id == subscriptions.c.tariff_id)
            .order_by(subscriptions.c.created_at.desc(), subscriptions.c.subscription_id.desc())
            .limit(limit)
            .offset(offset)
        )
        if now is not None:
            return await self._with_access(query, now)
        result = await self.connection.execute(query)
        return list(result.mappings().all())

    async def get_entity(self, subscription_id: int, *, for_update: bool = False) -> Subscription | None:
        query: Select[Any] = select(subscriptions).where(subscriptions.c.subscription_id == subscription_id).limit(1)
        if for_update:
            query = query.with_for_update()
        result = await self.connection.execute(query)
        row = result.mappings().first()
        return subscription_from_row(row) if row is not None else None

    async def get_active_entity_for_user(self, user_id: int, *, for_update: bool = False) -> Subscription | None:
        if for_update:
            row = await self.lock_active_subscription_for_user(user_id)
            return subscription_from_row(row) if row is not None else None
        query: Select[Any] = (
            select(subscriptions)
            .where(subscriptions.c.user_id == user_id, subscriptions.c.status == "active")
            .limit(1)
        )
        result = await self.connection.execute(query)
        row = result.mappings().first()
        return subscription_from_row(row) if row is not None else None

    async def get_last_period_entity(
        self,
        subscription_id: int,
        *,
        for_update: bool = False,
    ) -> SubscriptionPeriod | None:
        query = self._last_paid_period(subscription_id)
        if for_update:
            query = query.with_for_update()
        result = await self.connection.execute(query)
        row = result.mappings().first()
        return subscription_period_from_row(row) if row is not None else None

    async def get_current_period_entity(self, subscription_id: int, now: datetime) -> SubscriptionPeriod | None:
        row = await self.get_current_period(subscription_id, now)
        return subscription_period_from_row(row) if row is not None else None


    async def get_period_by_payment_order_id(
        self, payment_order_id: int, *, for_update: bool = False
    ) -> SubscriptionPeriod | None:
        query: Select[Any] = (
            select(subscription_periods)
            .where(subscription_periods.c.payment_order_id == payment_order_id)
            .limit(1)
        )
        if for_update:
            query = query.with_for_update()
        result = await self.connection.execute(query)
        row = result.mappings().first()
        return subscription_period_from_row(row) if row is not None else None

    async def save_period_entity(self, period: SubscriptionPeriod) -> None:
        if period.id is None:
            raise ValueError("Cannot save subscription period without id")
        await self.connection.execute(
            update(subscription_periods)
            .where(subscription_periods.c.subscription_period_id == period.id)
            .values(is_paid=period.is_paid, payment_order_id=period.payment_order_id)
        )
        if self.on_change and period.subscription_id:
            await self.on_change(period.subscription_id)

    async def has_funded_period_after(self, subscription_id: int, now: datetime) -> bool:
        result = await self.connection.execute(
            select(subscription_periods.c.subscription_period_id)
            .where(
                subscription_periods.c.subscription_id == subscription_id,
                subscription_periods.c.is_paid.is_(True),
                subscription_periods.c.expires_at > now,
            )
            .limit(1)
        )
        return result.scalar_one_or_none() is not None

    async def add_entity(self, subscription: Subscription) -> Subscription:
        subscription.id = await self.create_subscription(
            user_id=subscription.user_id,
            tariff_id=subscription.tariff_id,
            status=str(subscription.status),
            created_at=subscription.created_at,
        )
        return subscription

    async def save_entity(self, subscription: Subscription) -> None:
        if subscription.id is None:
            raise ValueError("Cannot save subscription without id")
        await self.connection.execute(
            update(subscriptions)
            .where(subscriptions.c.subscription_id == subscription.id)
            .values(
                tariff_id=subscription.tariff_id,
                status=str(subscription.status),
                ended_at=subscription.ended_at,
            )
        )
        if self.on_change:
            await self.on_change(subscription.id)

    async def add_period_entity(self, period: SubscriptionPeriod) -> SubscriptionPeriod:
        if period.subscription_id is None:
            raise ValueError("Subscription period requires subscription_id")
        period.id = await self.create_period(
            subscription_id=period.subscription_id,
            starts_at=period.starts_at,
            expires_at=period.expires_at,
            is_paid=period.is_paid,
            created_at=period.created_at,
            payment_order_id=period.payment_order_id,
        )
        return period
