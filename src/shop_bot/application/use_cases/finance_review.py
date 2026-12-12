from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from shop_bot.application.delivery import notify_committed
from shop_bot.application.job_names import JobName
from shop_bot.application.ports import JobQueue, PaymentGatewayRegistry, UnitOfWorkFactory
from shop_bot.core.exceptions import ConflictError, NotFoundError, ValidationError
from shop_bot.domain.audit import AuditAggregateType, AuditEventName
from shop_bot.domain.payments.models import PaymentLookupError, StatementTotal
from shop_bot.domain.repositories.interfaces import UnitOfWork


@dataclass(slots=True)
class FinanceReview:
    uow_factory: UnitOfWorkFactory
    job_queue: JobQueue
    clock: Callable[[], datetime]
    checks_enabled: bool = False
    reports_enabled: bool = False
    statement_gateway: PaymentGatewayRegistry | None = None

    def _view(self, row: Mapping[str, Any]) -> dict[str, Any]:
        now = self.clock()
        return {
            **row, "age_seconds": max(0, int(((row["closed_at"] or now) - row["created_at"]).total_seconds())),
            "overdue": row["status"] != "closed" and row["due_at"] <= now,
        }

    async def search(self, *, query: str, state: str, limit: int, offset: int) -> list[dict[str, Any]]:
        async with self.uow_factory() as uow:
            rows = await uow.finance.search(query=query, state=state, limit=limit, offset=offset)
            return [self._view(row) for row in rows]

    async def detail(self, case_id: int) -> dict[str, Any]:
        async with self.uow_factory() as uow:
            case = await uow.finance.get(case_id)
            if not case:
                raise NotFoundError("Payment case not found")
            return {"case": self._view(case), **await uow.finance.history(case)}

    async def summary(self) -> dict[str, Any]:
        async with self.uow_factory() as uow:
            result = await uow.finance.summary(self.clock())
            return {**result, "enabled": self.reports_enabled, "checks_enabled": self.checks_enabled}

    async def act(
        self, case_id: int, *, action: str, operator: str,
        assignee: str | None = None, reason: str | None = None, request_id: UUID | None = None,
    ) -> dict[str, Any]:
        delivery: tuple[JobName, int] | None = None
        operator, reason, assignee = operator.strip(), (reason or "").strip(), (assignee or "").strip()
        if not operator or operator == "duty":
            raise ValidationError("A named operator is required")
        async with self.uow_factory() as uow:
            ref = await uow.finance.get(case_id)
            if not ref:
                raise NotFoundError("Payment case not found")
            if ref["payment_order_id"] is not None:
                await uow.payments.get_order_entity(ref["payment_order_id"], for_update=True)
            case = await uow.finance.get(case_id, lock=True)
            if not case or ref["payment_order_id"] != case["payment_order_id"]:
                raise ConflictError("Payment case has changed")
            now = self.clock()
            reason = reason or {"take": "assigned_for_review", "retry": "repeat_provider_check"}.get(action, "")
            if not reason:
                raise ValidationError("A documented reason is required")
            request_id = request_id or uuid4()
            new = await uow.finance.register_action(request_id, {
                "payment_case_id": case_id, "operator": operator, "action": action,
                "assignee": assignee or None, "reason": reason,
            }, now)
            if not new:
                return self._view(case)
            if case["status"] == "closed":
                raise ConflictError("Payment case is already closed")
            values: dict[str, Any] = {"updated_at": now}
            if action == "take":
                if case["status"] == "assigned" and case["assignee"] != operator:
                    raise ConflictError("Case already assigned")
                values.update(status="assigned", assignee=operator)
            elif case["status"] != "assigned" or case["assignee"] != operator:
                raise ConflictError("Only the assigned operator may act on this case")
            elif action == "transfer":
                if not assignee or assignee in {operator, "duty"} or len(reason) < 3:
                    raise ValidationError("Transfer needs another assignee and a reason")
                values.update(assignee=assignee)
            elif action == "close":
                if len(reason) < 3:
                    raise ValidationError("A documented resolution is required")
                values.update(status="closed", closed_at=now, resolution=reason)
            elif action == "retry":
                delivery = await self._retry(uow, case, now)
            else:
                raise ValidationError("Unknown payment case action")
            row = await uow.finance.amend(case_id, **values)
            await uow.audit.append(
                event_name=AuditEventName.FINANCE_CASE_ACTION, aggregate_type=AuditAggregateType.PAYMENT_CASE,
                aggregate_id=case_id, created_at=now,
                payload={"action": action, "operator": operator, "assignee": row["assignee"],
                         "reason": reason, "request_id": str(request_id)},
            )
        if delivery:
            await notify_committed(self.job_queue, *delivery)
        return self._view(row)

    async def _retry(
        self, uow: UnitOfWork, case: Mapping[str, Any], now: datetime,
    ) -> tuple[JobName, int]:
        if case["kind"] == "unknown_attempt" and case["payment_event_id"]:
            return JobName.PROCESS_PAYMENT_EVENT, case["payment_event_id"]
        if case["kind"] == "refund_request":
            raise ConflictError("Use the original refund request to check this operation")
        if not self.checks_enabled or not case["payment_order_id"]:
            raise ConflictError("Provider check unavailable for this case")
        order_id = case["payment_order_id"]
        check = await uow.checks.get(order_id)
        if not check or (case["payment_attempt_id"] and check["payment_attempt_id"] != case["payment_attempt_id"]):
            raise ConflictError("Cannot check a different payment attempt")
        if not await uow.checks.request(order_id, uuid4(), now=now, operator=True):
            raise ConflictError("A check is already in progress")
        return JobName.RECONCILE_PAYMENTS, order_id

    async def run_due(self) -> dict[str, Any]:
        now = self.clock()
        async with self.uow_factory() as uow:
            alerts = await uow.finance.alert(now)
            for row in alerts:
                await uow.audit.append(
                    event_name=AuditEventName.FINANCE_DUTY_ALERT, aggregate_type=AuditAggregateType.PAYMENT_CASE,
                    aggregate_id=row["payment_case_id"], created_at=now,
                    payload={"assignee": row["assignee"], "action": "alert"},
                )
        result = {"alerts": len(alerts), "reports": 0}
        if not self.reports_enabled:
            return result
        # The first run covers yesterday. Resume missed days in chronological order after downtime.
        midnight = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        if now < midnight + timedelta(minutes=5):
            return result
        lease = {"lease_name": "payments:daily-statement", "owner_token": uuid4()}
        async with self.uow_factory() as uow:
            start = await uow.reports.next_start(midnight - timedelta(days=1))
            if start >= midnight:
                return result
            if not self.statement_gateway:
                await self._report(uow, start, now)
                result["reports"] = 1
                return result
            if not await uow.maintenance.acquire_lease(**lease, now=now, lease_seconds=300):
                return result
        try:
            async with asyncio.timeout(200):
                statement = await self.statement_gateway.get("yookassa").statement_totals(start, start + timedelta(days=1))
        except (PaymentLookupError, TimeoutError) as exc:
            # Keep the lease until expiry to back off after a provider failure.
            async with self.uow_factory() as uow:
                if self.clock() < now + timedelta(seconds=300):
                    await uow.finance.report(
                        key="statement:yookassa", kind="statement_unavailable", provider="yookassa", now=self.clock(),
                        details={"reason": str(exc.issue) if isinstance(exc, PaymentLookupError) else "timeout",
                                 "period": start.date().isoformat()},
                    )
            return result
        async with self.uow_factory() as uow:
            if self.clock() >= now + timedelta(seconds=300) or not await uow.maintenance.release_lease(**lease):
                return result
            if await uow.reports.next_start(start) != start:
                return result
            await self._report(uow, start, self.clock(), statement=statement)
            await uow.finance.resolve("statement:yookassa", now=self.clock(), reason="statement_received")
            result["reports"] = 1
        return result

    @staticmethod
    async def _report(
        uow: UnitOfWork, start: datetime, now: datetime, *, statement: tuple[StatementTotal, ...] | None = None,
    ) -> None:
        stop = start + timedelta(days=1)
        totals, anomalies = await uow.reports.compare(start, stop)
        if statement is not None:
            indexed = {(r["provider"], r["currency"], r["kind"]): r for r in totals}
            for item in statement:
                key = (item.provider, item.currency, item.kind)
                row = indexed.setdefault(key, {
                    "provider": item.provider, "currency": item.currency, "kind": item.kind,
                    "observed_count": 0, "observed_minor": 0, "booked_count": 0, "booked_minor": 0,
                })
                row.update(statement_count=item.count, statement_minor=item.amount_minor)
            totals = [indexed[key] for key in sorted(indexed)]
            for row in totals:
                if row["provider"] == "yookassa":
                    row.setdefault("statement_count", 0)
                    row.setdefault("statement_minor", 0)
        count = len(anomalies)
        for row in totals:
            if (row["booked_minor"] == row["observed_minor"] == row.get("statement_minor", row["observed_minor"])
                    and row["booked_count"] == row["observed_count"] == row.get("statement_count", row["observed_count"])):
                continue
            count += 1
            await uow.finance.report(
                key=f"totals:{start.date()}:{row['provider']}:{row['currency']}:{row['kind']}",
                kind="unbalanced_day", provider=row["provider"], now=now,
                details={"period": start.date().isoformat(), **row},
            )
        for anomaly in anomalies:
            await uow.finance.report(
                key=f"{anomaly['kind']}:{anomaly['reference']}", kind=anomaly["kind"], provider=anomaly["provider"],
                order_id=anomaly["payment_order_id"], attempt_id=anomaly["payment_attempt_id"],
                event_id=anomaly["payment_event_id"], payment_id=anomaly["payment_id"], now=now,
                details={"period": start.date().isoformat(), "reference": anomaly["reference"]},
            )
        await uow.reports.save(
            start, stop, now=now, totals=totals, findings=count, statement_checked=statement is not None,
        )
