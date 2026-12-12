"""Record an operator's request and check its outcome. No money movement endpoint."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from shop_bot.application.delivery import notify_committed
from shop_bot.application.job_names import JobName
from shop_bot.application.ports import JobQueue, PaymentGatewayRegistry, UnitOfWorkFactory
from shop_bot.application.use_cases.record_payment import record_payment
from shop_bot.core.exceptions import ConflictError, NotFoundError
from shop_bot.domain.audit import AuditAggregateType, AuditEventName
from shop_bot.domain.entities.payment import PaymentStatus
from shop_bot.domain.payments.models import PaymentLookupError, RefundObservation


@dataclass(slots=True)
class RefundRequests:
    uow_factory: UnitOfWorkFactory
    payment_registry: PaymentGatewayRegistry
    job_queue: JobQueue
    clock: Callable[[], datetime]
    enabled: bool = False

    async def register(
        self, *, order_id: int, request_id: UUID, amount_minor: int, operator: str,
        reason: str, provider_refund_id: str | None = None,
    ) -> dict[str, Any]:
        async with self.uow_factory() as uow:
            order = await uow.payments.get_order_entity(order_id, for_update=True)
            if not order:
                raise NotFoundError("Order not found")
            existing = await uow.refunds.get_request(request_id, lock=True)
            if existing:
                if (order_id != existing["payment_order_id"] or amount_minor != existing["amount_minor"]
                        or operator != existing["operator"] or reason != existing["reason"]
                        or (provider_refund_id and provider_refund_id != existing["provider_refund_id"])):
                    raise ConflictError("Refund request identity changed")
                return dict(existing)
            attempt_id = await uow.payments.settled_attempt_id(order_id)
            if order.status != PaymentStatus.PAID or order.provider != "yookassa" or not attempt_id:
                raise ConflictError("A confirmed original provider payment is required")
            attempt = await uow.payments.get_attempt_entity(attempt_id, for_update=True)
            if (not attempt or attempt.payment_order_id != order_id or attempt.provider != order.provider
                    or not attempt.provider_payment_id or attempt.status != PaymentStatus.PAID):
                raise ConflictError("Original payment attempt cannot be identified")
            refunded = await uow.payments.sum_provider_transactions(
                payment_order_id=order_id, payment_attempt_id=attempt_id, provider=order.provider,
                transaction_type="refund_succeeded", transaction_status="succeeded",
            )
            if amount_minor <= 0 or amount_minor + refunded > order.amount.minor:
                raise ConflictError("Requested amount exceeds the remaining payment")
            now = self.clock()
            row = await uow.refunds.add_request({
                "request_id": request_id, "payment_order_id": order_id, "payment_attempt_id": attempt_id,
                "provider": order.provider, "provider_payment_id": attempt.provider_payment_id,
                "provider_refund_id": provider_refund_id, "amount_minor": amount_minor, "currency": order.amount.currency,
                "operator": operator, "reason": reason, "created_at": now,
            })
            await uow.audit.append(
                event_name=AuditEventName.REFUND_REQUEST_RECORDED, aggregate_type=AuditAggregateType.PAYMENT_ORDER,
                aggregate_id=order_id, created_at=now,
                payload={"request_id": str(request_id), "operator": operator, "amount_minor": amount_minor, "reason": reason},
            )
            await uow.finance.report(
                key=f"refund_request:{request_id}", kind="refund_request", provider=order.provider, now=now,
                order_id=order_id, attempt_id=attempt_id, payment_id=attempt.provider_payment_id,
                refund_id=provider_refund_id, details={"request_id": str(request_id), "amount_minor": amount_minor},
            )
            return dict(row)

    async def check(
        self, *, request_id: UUID, operator: str, provider_refund_id: str | None = None,
    ) -> dict[str, Any]:
        async with self.uow_factory() as uow:
            row = await uow.refunds.get_request(request_id)
            if not row:
                raise NotFoundError("Refund request not found")
            if provider_refund_id and row["provider_refund_id"] not in (None, provider_refund_id):
                raise ConflictError("Only the original provider refund can be checked")
            if row["status"] != "waiting":
                return dict(row)
        if not self.enabled:
            raise ConflictError("Provider lookup is disabled")
        refund_id = row["provider_refund_id"] or provider_refund_id
        if not refund_id:
            raise ConflictError("The provider refund ID is required for verification")
        observed = None
        try:
            observed = await self.payment_registry.get(row["provider"]).read_refund(refund_id)
            issue = self._issue(row, observed, refund_id)
        except PaymentLookupError as exc:
            issue = str(exc.issue)
        event_id = None
        async with self.uow_factory() as uow:
            order_id = row["payment_order_id"]
            await uow.payments.get_order_entity(order_id, for_update=True)
            current = await uow.refunds.get_request(request_id, lock=True)
            if not current:
                raise NotFoundError("Refund request not found")
            if current["provider_refund_id"] not in (None, refund_id):
                raise ConflictError("Refund request has already been linked")
            if current["status"] != "waiting":
                return dict(current)
            now = self.clock()
            change: dict[str, Any] = {"last_issue": issue, "last_checked_at": now}
            if not issue and observed:
                change["provider_refund_id"] = refund_id
                if observed.status == "canceled":
                    change["status"] = "cancelled"
                elif observed.event:
                    event_id = await record_payment(
                        uow, observed.event, provider=row["provider"], now=now, source="refund_check",
                        expected_attempt_id=row["payment_attempt_id"],
                    )
                    if await uow.refunds.has_effect(
                        row["provider"], refund_id, attempt_id=row["payment_attempt_id"],
                        amount_minor=row["amount_minor"], currency=row["currency"],
                    ):
                        change.update(status="confirmed", payment_event_id=event_id)
            result = await uow.refunds.change_request(request_id, **change)
            key = f"refund_request:{request_id}"
            if result["status"] != "waiting":
                await uow.finance.resolve(key, now=now, reason=f"refund_{result['status']}")
            else:
                await uow.finance.report(
                    key=key, kind="refund_request", provider=row["provider"], now=now, order_id=order_id,
                    attempt_id=row["payment_attempt_id"], payment_id=row["provider_payment_id"],
                    refund_id=result["provider_refund_id"], event_id=event_id,
                    details={"request_id": str(request_id), "amount_minor": row["amount_minor"],
                             "reason": issue or ("processing" if event_id else "pending")},
                )
            await uow.audit.append(
                event_name=AuditEventName.REFUND_REQUEST_CHECKED, aggregate_type=AuditAggregateType.PAYMENT_ORDER,
                aggregate_id=order_id, created_at=now,
                payload={"request_id": str(request_id), "operator": operator, "result": issue or result["status"]},
            )
        if event_id and result["status"] == "waiting":
            await notify_committed(self.job_queue, JobName.PROCESS_PAYMENT_EVENT, event_id)
        return dict(result)

    @staticmethod
    def _issue(row: Mapping[str, Any], result: RefundObservation, refund_id: str) -> str | None:
        if result.provider_refund_id != refund_id or result.provider_payment_id != row["provider_payment_id"]:
            return "wrong_operation"
        if result.amount_minor != row["amount_minor"] or result.currency != row["currency"]:
            return "wrong_amount"
        if result.status == "succeeded" and result.event is None:
            return "invalid_response"
        return None
