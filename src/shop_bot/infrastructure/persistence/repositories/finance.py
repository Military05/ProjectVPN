"""Operational discrepancies. A repeated observation keeps the original deadline and owner."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import Select, func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from shop_bot.core.exceptions import ConflictError
from shop_bot.infrastructure.persistence.sqlalchemy.tables import (
    audit_events, payment_attempts, payment_case_actions, payment_cases as cases, payment_checks, payment_duty_alerts,
    payment_events, payment_orders,
    payment_refund_requests, payment_reports, provider_transactions, subscription_periods, vpn_configurations,
)

Row = Mapping[str, Any]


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
            set_={**{k: v for k, v in values.items() if v is not None},
                  "details": cases.c.details.op("||")(details), "occurrences": cases.c.occurrences + 1},
        ).returning(cases.c.payment_case_id)
        return int((await self.connection.execute(stmt)).scalar_one())

    async def resolve(self, key: str, *, now: datetime, reason: str) -> None:
        await self.connection.execute(
            update(cases).where(cases.c.case_key == key, cases.c.status != "closed")
            .values(status="closed", resolution=reason, closed_at=now, updated_at=now)
        )


    # Search IDs exactly, including closed cases on explicit request.
    async def get(self, case_id: int, *, lock: bool = False) -> Row | None:
        stmt = select(cases).where(cases.c.payment_case_id == case_id)
        return (await self.connection.execute(stmt.with_for_update() if lock else stmt)).mappings().one_or_none()

    async def search(self, *, query: str, state: str, limit: int, offset: int) -> list[Row]:
        c = cases.c
        stmt = select(cases)
        if state == "active":
            stmt = stmt.where(c.status != "closed")
        elif state != "all":
            stmt = stmt.where(c.status == state)
        term = query.strip()
        if term:
            matches = [c.provider_payment_id == term, c.provider_refund_id == term, c.assignee == term,
                       c.kind == term, c.case_key == term, c.details["request_id"].astext == term]
            if term.isascii() and term.isdecimal() and len(term) <= 19 and int(term) < 2**63:
                matches.extend(col == int(term) for col in (
                    c.payment_case_id, c.payment_order_id, c.payment_attempt_id, c.payment_event_id,
                ))
            stmt = stmt.where(or_(*matches))
        stmt = stmt.order_by(c.due_at, c.payment_case_id).offset(offset).limit(limit)
        return list((await self.connection.execute(stmt)).mappings().all())

    async def register_action(self, request_id: UUID, values: Row, now: datetime) -> bool:
        saved = await self.connection.scalar(
            insert(payment_case_actions).values(request_id=request_id, created_at=now, **values)
            .on_conflict_do_nothing().returning(payment_case_actions.c.request_id)
        )
        if saved:
            return True
        previous = (await self.connection.execute(select(payment_case_actions).where(
            payment_case_actions.c.request_id == request_id,
        ))).mappings().one()
        if any(previous[key] != value for key, value in values.items()):
            raise ConflictError("Action request already used for a different decision")
        return False

    async def amend(self, case_id: int, **values: Any) -> Row:
        return (await self.connection.execute(
            update(cases).where(cases.c.payment_case_id == case_id).values(**values).returning(cases)
        )).mappings().one()

    async def alert(self, now: datetime) -> list[Row]:
        c = cases.c
        overdue = select(c.payment_case_id).where(
            c.status != "closed", c.due_at <= now, c.notified_at.is_(None),
        ).order_by(c.due_at, c.payment_case_id).limit(100).with_for_update(skip_locked=True)
        rows = list((await self.connection.execute(
            update(cases).where(c.payment_case_id.in_(overdue)).values(notified_at=now).returning(cases)
        )).mappings().all())
        if rows:
            await self.connection.execute(insert(payment_duty_alerts).on_conflict_do_nothing(), [
                {"payment_case_id": row["payment_case_id"], "assignee": row["assignee"], "created_at": now}
                for row in rows
            ])
        return rows

    async def summary(self, now: datetime) -> dict[str, Any]:
        c = cases.c
        counts = (await self.connection.execute(select(
            func.count().label("active"), func.count().filter(c.due_at <= now).label("overdue"),
            func.count(payment_duty_alerts.c.payment_case_id).label("alerted"),
            func.max(payment_duty_alerts.c.created_at).label("last_alert"),
        ).select_from(cases.outerjoin(payment_duty_alerts)).where(c.status != "closed"))).mappings().one()
        reports = (await self.connection.execute(
            select(payment_reports).order_by(payment_reports.c.period_start.desc()).limit(7)
        )).mappings().all()
        return {**counts, "reports": [dict(row) for row in reports]}

    async def history(self, case: Row) -> dict[str, Any]:
        order_id, event_id = case["payment_order_id"], case["payment_event_id"]
        timeline = []

        async def rows(stmt: Select[Any]) -> list[dict[str, Any]]:
            return [dict(row) for row in (await self.connection.execute(stmt)).mappings()]

        def add(kind: str, when: datetime | None, **data: Any) -> None:
            if when:
                timeline.append({"type": kind, "at": when, **data})

        o, a, t = payment_orders.c, payment_attempts.c, provider_transactions.c
        e, p, v, log = payment_events.c, subscription_periods.c, vpn_configurations.c, audit_events.c
        order = check = None
        operations, requests = [], []
        if order_id is not None:
            orders = await rows(select(o.payment_order_id, o.created_at, o.amount_minor, o.currency, o.paid_at,
                                       o.status, o.provider).where(o.payment_order_id == order_id))
            order = orders[0] if orders else None
            if order:
                add("order_created", order["created_at"])
                add("order_paid", order["paid_at"])
            for item in await rows(select(a.payment_attempt_id, a.provider_payment_id, a.created_at)
                                   .where(a.payment_order_id == order_id)):
                add("attempt", item.pop("created_at"), **item)
            operations = await rows(select(t.created_at, t.transaction_type, t.provider_transaction_id,
                                           t.amount_minor, t.currency, t.payment_attempt_id, t.transaction_status)
                                    .where(t.payment_order_id == order_id).order_by(t.provider_transaction_id))
            for item in operations:
                add(item["transaction_type"], item["created_at"], amount_minor=item["amount_minor"],
                    currency=item["currency"], payment_attempt_id=item["payment_attempt_id"])
            requests = await rows(select(payment_refund_requests).where(
                payment_refund_requests.c.payment_order_id == order_id,
            ).order_by(payment_refund_requests.c.created_at))
            for item in requests:
                add("refund_request", item["created_at"], operator=item["operator"], reason=item["reason"],
                    amount_minor=item["amount_minor"], currency=item["currency"], status=item["status"])
            c = payment_checks.c
            checks = await rows(select(c.status, c.last_checked_at, c.last_reason, c.attempts, c.next_check_at)
                                .where(c.payment_order_id == order_id))
            check = checks[0] if checks else None
            if check:
                add("lookup", check["last_checked_at"], reason=check["last_reason"])
            for period in await rows(select(p.subscription_id, p.created_at, p.starts_at, p.expires_at, p.is_paid)
                                     .where(p.payment_order_id == order_id)):
                add("period", period.pop("created_at"), **period)
                vpn_ids = select(v.vpn_configuration_id).where(v.subscription_id == period["subscription_id"])
                confirmations = await rows(select(log.created_at, log.aggregate_id).where(
                    log.aggregate_type == "vpn_configuration", log.aggregate_id.in_(vpn_ids),
                    log.event_name == "vpn_configuration_activated",
                ))
                for item in confirmations:
                    add("access_confirmed", item["created_at"], configuration_id=item["aggregate_id"])
        if order_id or event_id:
            refs = [e.payment_order_id == order_id] if order_id else []
            if event_id:
                refs.append(e.payment_event_id == event_id)
            events = await rows(select(e.event_type, e.occurred_at, e.payment_event_id, e.status, e.amount_minor,
                                       e.currency, e.payload["source"].astext.label("source")).where(or_(*refs)))
            for item in events:
                add("observation", item.pop("occurred_at"), **item)
        add("reported", case["created_at"])
        add("closed", case["closed_at"], reason=case["resolution"])
        actions = await rows(select(log.event_name, log.created_at, log.payload).where(
            log.aggregate_type == "payment_case", log.aggregate_id == case["payment_case_id"],
        ).order_by(log.audit_event_id))
        for action in actions:
            add(action["event_name"], action["created_at"], **action["payload"])
        timeline.sort(key=lambda item: item["at"])
        return {"order": order, "check": check, "operations": operations, "requests": requests, "timeline": timeline}
