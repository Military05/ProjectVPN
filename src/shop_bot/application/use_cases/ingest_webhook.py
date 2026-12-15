from __future__ import annotations

from shop_bot.core.telemetry import effect, link
from shop_bot.application.delivery import notify_committed
from shop_bot.application.job_names import JobName
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from shop_bot.application.ports import JobQueue, PaymentGatewayRegistry, UnitOfWorkFactory
from shop_bot.application.use_cases.record_payment import record_payment


@dataclass(slots=True)
class IngestWebhook:
    uow_factory: UnitOfWorkFactory
    payment_registry: PaymentGatewayRegistry
    job_queue: JobQueue
    default_currency: str
    clock: Callable[[], datetime]

    async def execute(
        self,
        *,
        provider: str,
        raw_body: bytes,
        headers: Mapping[str, str],
    ) -> dict[str, Any]:
        gateway = self.payment_registry.get(provider)

        # Security boundary: no UoW, persistence, or queueing before provider verification.
        normalized = await gateway.verify_and_normalize_webhook(
            raw_body=raw_body,
            headers=headers,
        )
        now = self.clock()

        async with self.uow_factory() as uow:
            inserted, inbox = await uow.payments.save_webhook_inbox(
                provider=provider,
                event_key=normalized.event_key,
                headers={},
                payload={"event_type": normalized.event_type, "provider_payment_id": normalized.provider_payment_id,
                         "provider_refund_id": normalized.provider_refund_id},
                status="received",
            )

            event_id = await record_payment(
                uow, normalized, provider=provider, now=now, source="notification",
            )
            await uow.payments.mark_webhook_inbox_status(
                int(inbox["webhook_inbox_id"]),
                "processed",
                processed_at=now,
            )

        link(event_id=event_id)
        if not inserted:
            effect("duplicate")
        await notify_committed(self.job_queue, JobName.PROCESS_PAYMENT_EVENT, event_id)
        return {
            "duplicate": not inserted,
            "event_key": normalized.event_key,
            "payment_event_id": event_id,
        }
