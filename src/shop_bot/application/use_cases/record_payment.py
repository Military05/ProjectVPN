"""Persist authenticated provider evidence independently of the delivery channel."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from shop_bot.core.exceptions import WebhookPayloadError
from shop_bot.domain.payments.models import VerifiedPaymentEvent
from shop_bot.domain.repositories.interfaces import UnitOfWork


async def record_payment(
    uow: UnitOfWork, event: VerifiedPaymentEvent, *, provider: str, now: datetime,
    source: Literal["notification", "lookup", "refund_scan", "refund_check"], expected_attempt_id: int | None = None,
) -> int:
    if event.provider != provider or not event.event_key.strip():
        raise WebhookPayloadError("Payment provider or event reference mismatch")
    attempt = None
    if event.provider_payment_id:
        attempt = await uow.payments.get_attempt_entity_by_provider_payment_id(provider, event.provider_payment_id)
    if expected_attempt_id is not None and (attempt is None or attempt.id != expected_attempt_id):
        raise WebhookPayloadError("Payment lookup no longer belongs to the selected attempt")
    currency = event.currency.strip().upper() if event.currency else None
    payload: dict[str, Any] = {"source": source}
    if event.provider_refund_id:
        payload["provider_refund_id"] = event.provider_refund_id
    if event.reported_provider is not None:
        payload["reported_provider"] = event.reported_provider
    saved = await uow.payments.create_payment_event(
        payment_order_id=attempt.payment_order_id if attempt else None,
        payment_attempt_id=attempt.id if attempt else None, provider=provider,
        event_type=event.event_type, event_key=event.event_key,
        status="received", payload=payload, occurred_at=event.occurred_at,
        provider_payment_id=event.provider_payment_id, reported_payment_order_id=event.payment_order_id,
        payment_status=event.status, amount_minor=event.amount_minor, currency=currency or None,
    )
    event_id = int(saved["payment_event_id"])
    # Do not silently overwrite a previously verified observation on key reuse.
    identity = {
        "provider_payment_id": event.provider_payment_id, "reported_payment_order_id": event.payment_order_id,
        "amount_minor": event.amount_minor, "currency": currency or None, "payment_status": event.status,
        "event_type": event.event_type,
    }
    changed = [key for key, value in identity.items() if key in saved and saved[key] != value]
    previous = saved.get("payload") or {}
    for key in ("provider_refund_id", "reported_provider"):
        if key in previous and previous[key] != payload.get(key):
            changed.append(key)
    if changed:
        await uow.finance.report(
            key=f"event_conflict:{event_id}", kind="event_conflict", provider=provider, now=now,
            payment_id=event.provider_payment_id, refund_id=event.provider_refund_id,
            order_id=attempt.payment_order_id if attempt else None, attempt_id=attempt.id if attempt else None,
            event_id=event_id, details={"fields": changed},
        )
    return event_id
