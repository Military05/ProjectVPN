from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from sqlalchemy import Select, select, text
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.dialects.postgresql import insert as pg_insert
from shop_bot.core.exceptions import ConflictError

from shop_bot.domain.entities.tariff import Tariff
from shop_bot.infrastructure.persistence.sqlalchemy.mappers import tariff_from_row
from shop_bot.infrastructure.persistence.sqlalchemy.tables import tariff_specs, tariffs


class AdminRepository:
    def __init__(self, connection: AsyncConnection) -> None:
        self.connection = connection

    async def pilot_summary(self, contacts: list[str], now: datetime) -> Mapping[str, Any]:
        """One snapshot of enrolled customers. Never join ledger rows to individual periods."""
        result = await self.connection.execute(text("""
            WITH members AS (
                SELECT DISTINCT user_id FROM user_contacts
                WHERE contact_type = 'telegram_id' AND contact_value = ANY(CAST(:contacts AS text[]))
            ), orders AS (
                SELECT o.payment_order_id FROM payment_orders o JOIN members m USING (user_id)
            ), periods AS (
                SELECT s.user_id, p.subscription_id, p.starts_at, p.expires_at, s.status
                FROM subscriptions s JOIN members m USING (user_id)
                JOIN subscription_periods p USING (subscription_id) WHERE p.is_paid
            ), current_access AS (
                SELECT DISTINCT user_id, subscription_id FROM periods
                WHERE status = 'active' AND starts_at <= :now AND expires_at > :now
            ), money AS (
                SELECT t.currency,
                       count(*) FILTER (WHERE t.transaction_type='payment_paid') AS payments,
                       count(*) FILTER (WHERE t.transaction_type='refund_succeeded') AS refunds,
                       coalesce(sum(t.amount_minor) FILTER (WHERE t.transaction_type='payment_paid'),0) AS paid_minor,
                       coalesce(sum(t.amount_minor) FILTER (WHERE t.transaction_type='refund_succeeded'),0) AS refunded_minor
                FROM provider_transactions t JOIN orders o USING (payment_order_id)
                WHERE (t.transaction_type='payment_paid' AND t.transaction_status='paid')
                   OR (t.transaction_type='refund_succeeded' AND t.transaction_status='succeeded')
                GROUP BY t.currency
            )
            SELECT (SELECT count(*) FROM members) AS registered,
                   (SELECT count(*) FROM orders) AS orders,
                   (SELECT count(*) FROM current_access) AS covered,
                   (SELECT count(DISTINCT a.user_id) FROM current_access a
                    JOIN vpn_configurations v USING (subscription_id)
                    WHERE v.status='active' AND v.desired_state='active') AS with_profile,
                   (SELECT count(*) FROM periods WHERE status='active' AND starts_at > :now) AS upcoming,
                   (SELECT count(*) FROM periods WHERE expires_at <= :now) AS ended,
                   (SELECT count(*) FROM access_fulfillments f JOIN orders o USING (payment_order_id)
                    WHERE f.purchase_kind='renewal' AND f.status='ready') AS renewals,
                   (SELECT count(*) FROM access_fulfillments f JOIN orders o USING (payment_order_id)
                    WHERE f.status IN ('paid_waiting','issuing','review','refund_requested')) AS unresolved,
                   coalesce((SELECT jsonb_agg(to_jsonb(m) ORDER BY m.currency) FROM money m), '[]'::jsonb) AS totals
        """), {"contacts": contacts, "now": now})
        return result.mappings().one()

    async def list_tariffs(self, *, include_disabled: bool = True) -> list[Mapping[str, Any]]:
        query: Select[Any] = (
            select(
                tariffs.c.tariff_id,
                tariffs.c.tariff_name,
                tariff_specs.c.price_minor,
                tariff_specs.c.currency,
                tariff_specs.c.period_days,
                tariff_specs.c.description,
                tariff_specs.c.is_enabled,
            )
            .join(tariff_specs, tariff_specs.c.tariff_id == tariffs.c.tariff_id)
            .order_by(tariffs.c.tariff_id.asc())
        )

        if not include_disabled:
            query = query.where(tariff_specs.c.is_enabled.is_(True))

        result = await self.connection.execute(query)
        return list(result.mappings().all())

    async def get_tariff(self, tariff_id: int, *, lock: bool = False) -> Mapping[str, Any] | None:
        query: Select[Any] = (
            select(
                tariffs.c.tariff_id,
                tariffs.c.tariff_name,
                tariff_specs.c.price_minor,
                tariff_specs.c.currency,
                tariff_specs.c.period_days,
                tariff_specs.c.description,
                tariff_specs.c.is_enabled,
            )
            .join(tariff_specs, tariff_specs.c.tariff_id == tariffs.c.tariff_id)
            .where(tariffs.c.tariff_id == tariff_id)
            .limit(1)
        )

        if lock:
            query = query.with_for_update(read=True)
        result = await self.connection.execute(query)
        return result.mappings().first()

    async def create_tariff(
        self,
        tariff_name: str,
        price_minor: int,
        currency: str,
        period_days: int,
        description: str | None,
        is_enabled: bool = True,
    ) -> Mapping[str, Any]:
        result = await self.connection.execute(
            pg_insert(tariffs)
            .values(tariff_name=tariff_name)
            .on_conflict_do_nothing(index_elements=[tariffs.c.tariff_name])
            .returning(tariffs.c.tariff_id)
        )

        tariff_id_row = result.first()

        if tariff_id_row is None:
            raise ConflictError("Tariff with the same name already exists")

        tariff_id = int(tariff_id_row[0])

        await self.connection.execute(
            tariff_specs.insert().values(
                tariff_id=tariff_id,
                price_minor=price_minor,
                currency=currency,
                period_days=period_days,
                description=description,
                is_enabled=is_enabled,
            )
        )

        return {
            "tariff_id": tariff_id,
            "tariff_name": tariff_name,
            "price_minor": price_minor,
            "currency": currency,
            "period_days": period_days,
            "description": description,
            "is_enabled": is_enabled,
        }

    async def get_tariff_entity(self, tariff_id: int, *, lock: bool = False) -> Tariff | None:
        row = await self.get_tariff(tariff_id, lock=lock)
        return tariff_from_row(row) if row is not None else None
