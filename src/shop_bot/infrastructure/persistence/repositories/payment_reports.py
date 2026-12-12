"""Compare provider evidence against actual business effects for a half-open UTC period."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from sqlalchemy import select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from shop_bot.infrastructure.persistence.sqlalchemy.tables import payment_report_cursor as cursor, payment_reports

# Deduplicate deliveries before aggregation. The effect points to the immutable transaction,
# whose event supplies the same provider time basis even if delivery was delayed overnight.
_TOTALS = text("""
WITH observed AS (
    SELECT e.provider, e.payment_event_id,
           CASE WHEN e.event_type='refund.succeeded' THEN 'refund_succeeded' ELSE 'payment_paid' END AS kind,
           CASE WHEN e.event_type='refund.succeeded' THEN
                     coalesce(e.payload->>'provider_refund_id',e.payload->'object'->>'id',
                              CASE WHEN e.provider='yookassa' AND e.event_key LIKE 'yookassa:refund:%'
                                   THEN split_part(e.event_key, ':', 3) END, e.event_key)
                ELSE coalesce(e.provider_payment_id,e.event_key) END AS operation_id,
           coalesce(e.currency,'UNKNOWN') AS currency, coalesce(e.amount_minor,0) AS amount_minor
      FROM payment_events e
     WHERE e.occurred_at>=:start AND e.occurred_at<:stop
       AND (e.payment_status='paid' OR e.event_type='refund.succeeded')
), unique_observed AS (
    SELECT DISTINCT ON (provider,kind,operation_id) * FROM observed
     ORDER BY provider,kind,operation_id,payment_event_id
), booked AS (
    SELECT f.provider, f.kind, f.operation_id, t.currency, t.amount_minor
      FROM payment_effects f
      JOIN provider_transactions t USING (provider_transaction_id)
      LEFT JOIN payment_events e ON e.provider=t.provider AND e.event_key=t.provider_transaction_key
     WHERE coalesce(e.occurred_at,t.created_at)>=:start AND coalesce(e.occurred_at,t.created_at)<:stop
), both_sources AS (
    SELECT provider, kind, currency, amount_minor, 'observed' AS source FROM unique_observed
    UNION ALL
    SELECT provider, kind, currency, amount_minor, 'booked' AS source FROM booked
)
SELECT provider, currency, kind,
       count(*) FILTER (WHERE source='observed') AS observed_count,
       coalesce(sum(amount_minor) FILTER (WHERE source='observed'),0) AS observed_minor,
       count(*) FILTER (WHERE source='booked') AS booked_count,
       coalesce(sum(amount_minor) FILTER (WHERE source='booked'),0) AS booked_minor
  FROM both_sources
 GROUP BY provider,currency,kind ORDER BY provider,currency,kind
""")

_FINDINGS = text("""
WITH funded AS (
    SELECT t.payment_order_id, t.payment_attempt_id, t.amount_minor, t.currency, t.provider,
           f.operation_id AS payment_id, t.provider_transaction_id, e.payment_event_id,
           row_number() OVER (PARTITION BY t.payment_order_id ORDER BY t.provider_transaction_id) AS sequence,
           coalesce(e.occurred_at,t.created_at) AS occurred_at
      FROM provider_transactions t
      JOIN payment_effects f USING (provider_transaction_id)
      LEFT JOIN payment_events e ON e.provider=t.provider AND e.event_key=t.provider_transaction_key
     WHERE f.kind='payment_paid'
), refunded AS (
    SELECT t.payment_attempt_id, t.currency, sum(t.amount_minor) AS refunded_minor
      FROM provider_transactions t JOIN payment_effects f USING (provider_transaction_id)
     WHERE f.kind='refund_succeeded'
     GROUP BY t.payment_attempt_id, t.currency
)
SELECT 'missing_period' AS kind, o.payment_order_id AS reference, o.provider, o.payment_order_id,
       f.payment_attempt_id, f.payment_id, f.payment_event_id
  FROM payment_orders o
  LEFT JOIN funded f ON f.payment_order_id=o.payment_order_id AND f.sequence=1
  LEFT JOIN refunded r ON r.payment_attempt_id=f.payment_attempt_id AND r.currency=o.currency
 WHERE o.status='paid' AND o.paid_at>=:start AND o.paid_at<:stop
   AND coalesce(r.refunded_minor,0)<o.amount_minor
   AND NOT EXISTS (SELECT 1 FROM access_fulfillments d WHERE d.payment_order_id=o.payment_order_id
                   AND d.status IN ('paid_waiting','issuing','scheduled','review','refund_requested'))
   AND NOT EXISTS (SELECT 1 FROM subscription_periods p WHERE p.payment_order_id=o.payment_order_id AND p.is_paid)
UNION ALL
SELECT 'period_without_basis',p.subscription_period_id,coalesce(o.provider,'internal'),p.payment_order_id,
       f.payment_attempt_id,f.payment_id,f.payment_event_id
  FROM subscription_periods p
  LEFT JOIN payment_orders o ON o.payment_order_id=p.payment_order_id
  LEFT JOIN funded f ON f.payment_order_id=o.payment_order_id AND f.sequence=1
  LEFT JOIN refunded r ON r.payment_attempt_id=f.payment_attempt_id AND r.currency=o.currency
  JOIN subscriptions s ON s.subscription_id=p.subscription_id
 WHERE p.is_paid AND p.created_at>=:start AND p.created_at<:stop
   AND (o.payment_order_id IS NULL OR o.status<>'paid' OR o.user_id<>s.user_id
        OR (f.payment_id IS NULL AND (o.metadata->'manual_settlement') IS NULL)
        OR f.amount_minor<>o.amount_minor OR f.currency<>o.currency OR f.provider<>o.provider
        OR coalesce(r.refunded_minor,0)>=o.amount_minor)
UNION ALL
SELECT 'extra_payment',coalesce(f.payment_event_id,f.provider_transaction_id),f.provider,f.payment_order_id,
       f.payment_attempt_id,f.payment_id,f.payment_event_id
  FROM funded f
 WHERE f.sequence>1 AND f.occurred_at>=:start AND f.occurred_at<:stop
ORDER BY kind,reference
""")


class PaymentReportRepository:
    def __init__(self, connection: AsyncConnection) -> None:
        self.connection = connection

    async def next_start(self, initial: datetime) -> datetime:
        # Remember the first unfinished day before any I/O, even if the worker dies on its first run.
        await self.connection.execute(
            insert(cursor).values(singleton=True, next_start=initial).on_conflict_do_nothing()
        )
        return (await self.connection.execute(select(cursor.c.next_start).with_for_update())).scalar_one()

    async def compare(self, start: datetime, stop: datetime) -> tuple[list[dict[str, Any]], list[Mapping[str, Any]]]:
        params = {"start": start, "stop": stop}
        rows = (await self.connection.execute(_TOTALS, params)).mappings()
        totals = [
            {key: int(value) if key.endswith("_minor") else value for key, value in row.items()}
            for row in rows
        ]
        anomalies = (await self.connection.execute(_FINDINGS, params)).mappings().all()
        return totals, list(anomalies)

    async def save(
        self, start: datetime, stop: datetime, *, now: datetime, totals: list[dict[str, Any]], findings: int, statement_checked: bool,
    ) -> None:
        values = {"period_end": stop, "generated_at": now, "totals": totals, "findings": findings,
                  "statement_checked": statement_checked}
        await self.connection.execute(insert(payment_reports).values(period_start=start, **values))
        await self.connection.execute(update(cursor).where(cursor.c.singleton.is_(True)).values(next_start=stop))
