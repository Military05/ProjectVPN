from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from shop_bot.application.delivery import notify_committed
from shop_bot.application.job_names import JobName
from shop_bot.application.ports import JobQueue, PaymentGatewayRegistry, UnitOfWorkFactory
from shop_bot.application.use_cases.record_payment import record_payment
from shop_bot.domain.entities.payment import PaymentEventStatus
from shop_bot.domain.payments.models import LookupIssue, PaymentLookupError, RefundPage


@dataclass(slots=True)
class ScanRefunds:
    uow_factory: UnitOfWorkFactory
    payment_registry: PaymentGatewayRegistry
    job_queue: JobQueue
    clock: Callable[[], datetime]
    enabled: bool = False
    timeout: float = 15

    async def execute(self, *, pages: int = 5) -> dict[str, Any]:
        if not self.enabled:
            return {"status": "disabled", "pages": 0}
        completed = enqueued = 0
        status = "ok"
        for _ in range(min(pages, 5)):
            async with self.uow_factory() as uow:
                instant = self.clock()
                now = instant.replace(microsecond=instant.microsecond // 1000 * 1000)
                row = await uow.refunds.claim_scan("yookassa", now=now, lease_seconds=int(self.timeout) + 60)
            if not row:
                break
            try:
                async with asyncio.timeout(self.timeout):
                    page = await self.payment_registry.get(row["provider"]).list_refunds(
                        created_from=row["window_start"], created_to=row["window_end"],
                        cursor=row["page_cursor"], limit=50,
                    )
                if page.next_cursor and (page.next_cursor == row["page_cursor"] or row["page_number"] >= 10000):
                    raise PaymentLookupError(LookupIssue.CURSOR)
                if any(
                    e.provider != row["provider"] or e.event_type != "refund.succeeded"
                    or not e.provider_payment_id or not e.provider_refund_id for e in page.refunds
                ):
                    raise PaymentLookupError(LookupIssue.INVALID)
            except (PaymentLookupError, TimeoutError) as exc:
                issue = exc.issue if isinstance(exc, PaymentLookupError) else LookupIssue.TEMPORARY
                await self._save(row, issue=issue)
                status = str(issue)
                break
            ids = await self._save(row, page=page)
            if ids is None:
                status = "stale"
                break
            completed += 1
            for event_id in ids:
                await notify_committed(self.job_queue, JobName.PROCESS_PAYMENT_EVENT, event_id)
                enqueued += 1
            if not page.next_cursor:
                break
        return {"status": status, "pages": completed, "events": enqueued}

    async def _save(
        self, claim: Mapping[str, Any], *, issue: LookupIssue | None = None, page: RefundPage | None = None,
    ) -> list[int] | None:
        provider = claim["provider"]
        key = f"refund_scan:{provider}"
        async with self.uow_factory() as uow:
            row = await uow.refunds.get_scan(provider)
            now = self.clock()
            if not row or row["lease_token"] != claim["lease_token"] or row["lease_expires_at"] <= now:
                return None
            if issue:
                await uow.refunds.finish_scan(row, now=now, issue=str(issue))
                if row["failures"] >= 2 or issue in {LookupIssue.INVALID, LookupIssue.UNAVAILABLE}:
                    await uow.finance.report(
                        key=key, kind="refund_scan", provider=provider, now=now,
                        details={"reason": str(issue), "failures": row["failures"] + 1},
                    )
                return []
            assert page is not None
            ids: dict[int, None] = {}
            for event in page.refunds:
                event_id = await record_payment(uow, event, provider=provider, now=now, source="refund_scan")
                saved = await uow.payments.get_event_entity(event_id)
                if saved and saved.status == PaymentEventStatus.RECEIVED:
                    ids[event_id] = None
            await uow.refunds.finish_scan(row, now=self.clock(), cursor=page.next_cursor)
            if not page.next_cursor:
                await uow.finance.resolve(key, now=now, reason="refund_window_completed")
            return list(ids)
