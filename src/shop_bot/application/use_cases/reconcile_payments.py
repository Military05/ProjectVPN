"""Recover missing observations. Only ProcessPayment can settle them."""
from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

from shop_bot.application.delivery import notify_committed
from shop_bot.application.job_names import JobName
from shop_bot.application.ports import JobQueue, UnitOfWorkFactory
from shop_bot.application.use_cases.create_payment import CreatePayment, PreparedPaymentOrder
from shop_bot.application.use_cases.record_payment import record_payment
from shop_bot.domain.entities.payment import PaymentAttempt, PaymentOrder, PaymentStatus
from shop_bot.domain.payments.models import LookupIssue, PaymentLookupError, VerifiedPaymentEvent
from shop_bot.domain.repositories.interfaces import UnitOfWork

logger = logging.getLogger(__name__)
Claim = Mapping[str, Any]


@dataclass(slots=True)
class ReconcilePayments:
    uow_factory: UnitOfWorkFactory
    create: CreatePayment
    job_queue: JobQueue
    clock: Callable[[], datetime]
    enabled: bool = False
    replay_enabled: bool = False
    max_attempts: int = 24
    timeout: float = 15

    async def execute(self, *, order_id: int | None = None, limit: int = 50) -> dict[str, Any]:
        if not self.enabled:
            return {"status": "disabled", "checked": 0}
        results: Counter[str] = Counter()
        remaining = 1 if order_id is not None else min(limit, 50)
        while remaining > 0:
            async with self.uow_factory() as uow:
                claims = await uow.checks.claim(
                    now=self.clock(), order_id=order_id, limit=remaining,
                    lease_seconds=max(60, self.create.creation_lease_seconds * 2 + 10),
                )
            if not claims:
                break
            results.update(await asyncio.gather(*(self._check(row) for row in claims)))
            remaining -= len(claims)
        return {"status": "ok", "checked": sum(results.values()), "outcomes": dict(results)}

    @staticmethod
    async def _owned(uow: UnitOfWork, row: Claim, now: datetime) -> bool:
        current = await uow.checks.get(row["payment_order_id"], for_update=True)
        return bool(
            current and current["payment_attempt_id"] == row["payment_attempt_id"]
            and current["lease_token"] == row["lease_token"] and current["lease_expires_at"] > now
        )

    async def _prepare(
        self, row: Claim,
    ) -> tuple[PaymentOrder, PaymentAttempt, PreparedPaymentOrder | None] | str:
        # Same lock order as invoice creation. Never hold a connection during provider I/O.
        async with self.uow_factory() as uow:
            order = await uow.payments.get_order_entity(row["payment_order_id"], for_update=True)
            attempt = await uow.payments.get_attempt_entity(row["payment_attempt_id"], for_update=True)
            now = self.clock()
            if not order or not attempt or not await self._owned(uow, row, now):
                return "stale"
            if attempt.payment_order_id != order.id or order.provider != attempt.provider:
                return await self._finish(uow, row, order, attempt, now, "wrong_attempt", review=True)
            if order.status != PaymentStatus.PENDING and row["requested_by"] != "operator":
                return await self._finish(uow, row, order, attempt, now, str(order.status), done=True)
            if attempt.provider_payment_id:
                return order, attempt, None
            if attempt.creation_claim_is_active(now):
                return await self._finish(uow, row, order, attempt, now, "creation_in_progress")
            if not self.replay_enabled or not self.create.can_replay(order, attempt, now):
                return await self._finish(uow, row, order, attempt, now, "invoice_uncertain", review=True)
            token = uuid4()
            attempt.status = PaymentStatus.CREATED
            attempt.claim_creation(
                now=now, lease_token=token, lease_expires_at=now + timedelta(seconds=self.create.creation_lease_seconds),
            )
            await uow.payments.save_attempt_entity(attempt)
            return order, attempt, PreparedPaymentOrder(order, "", attempt, True, token)

    async def _check(self, row: Claim) -> str:
        try:
            prepared = await self._prepare(row)
            if isinstance(prepared, str):
                return prepared
            order, attempt, replay = prepared
            try:
                if replay:
                    async with asyncio.timeout(self.timeout):
                        attempt = await self.create.send_claim(replay)
                if not attempt.provider_payment_id:
                    raise PaymentLookupError(LookupIssue.TEMPORARY)
                gateway = self.create.payment_registry.get(order.provider)
                async with asyncio.timeout(self.timeout):
                    event = await gateway.read_payment(attempt.provider_payment_id)
            except PaymentLookupError as exc:
                return await self._store(row, issue=exc.issue)
            except Exception as exc:
                logger.warning("payment_check_failed order=%s error=%s", order.id, type(exc).__name__)
                return await self._store(row, issue=LookupIssue.TEMPORARY)
            return await self._store(row, event=event)
        except Exception as exc:
            # Transaction/queue failure affects only this order. The lease or inbox is durable.
            logger.error("payment_check_deferred order=%s error=%s", row["payment_order_id"], type(exc).__name__)
            return "deferred"

    async def _store(
        self, row: Claim, *, event: VerifiedPaymentEvent | None = None, issue: LookupIssue | None = None,
    ) -> str:
        async with self.uow_factory() as uow:
            order = await uow.payments.get_order_entity(row["payment_order_id"], for_update=True)
            attempt = await uow.payments.get_attempt_entity(row["payment_attempt_id"], for_update=True)
            now = self.clock()
            if not order or not attempt or not await self._owned(uow, row, now):
                return "stale"
            if issue:
                return await self._finish(
                    uow, row, order, attempt, now, str(issue),
                    review=issue not in {LookupIssue.TEMPORARY, LookupIssue.NOT_FOUND},
                )
            assert event is not None
            if (event.provider != order.provider or attempt.provider != order.provider
                    or attempt.payment_order_id != order.id or not event.provider_payment_id
                    or event.provider_payment_id != attempt.provider_payment_id or event.provider_refund_id):
                return await self._finish(uow, row, order, attempt, now, "wrong_operation", review=True)
            event_id = await record_payment(
                uow, event, provider=order.provider, now=now, source="lookup", expected_attempt_id=attempt.id,
            )
            terminal = event.status in {"paid", "cancelled", "expired", "failed"}
            outcome = await self._finish(uow, row, order, attempt, now, str(event.status), done=terminal)
        await notify_committed(self.job_queue, JobName.PROCESS_PAYMENT_EVENT, event_id)
        return outcome

    async def _finish(
        self, uow: UnitOfWork, row: Claim, order: PaymentOrder, attempt: PaymentAttempt, now: datetime,
        reason: str, *, done: bool = False, review: bool = False,
    ) -> str:
        count = row["attempts"]
        review = review or (not done and count >= self.max_attempts)
        status = "review" if review else "done" if done else "waiting"
        delay = min(3600, 60 * 2 ** min(count - 1, 6))
        due = now + timedelta(seconds=delay) if status == "waiting" else None
        if not await uow.checks.finish(
            row["payment_order_id"], row["lease_token"], now=now, status=status, reason=reason, due=due,
        ):
            return "stale"
        if review:
            await uow.finance.report(
                key=f"check:{order.id}", kind="invoice_uncertain" if not attempt.provider_payment_id else "check_required",
                provider=order.provider, now=now, order_id=order.id, attempt_id=attempt.id,
                payment_id=attempt.provider_payment_id,
                details={"reason": reason, "checks": count,
                         "waiting_seconds": max(0, int((now - row["started_at"]).total_seconds()))},
            )
        return status
