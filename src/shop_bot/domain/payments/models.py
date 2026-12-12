from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal


PaymentStatus = Literal["pending", "authorized", "paid", "failed", "expired", "cancelled"]


@dataclass(slots=True)
class PaymentIntent:
    provider: str
    provider_payment_id: str
    status: PaymentStatus
    payment_url: str | None
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class VerifiedPaymentEvent:
    provider: str
    event_key: str
    event_type: str
    status: PaymentStatus | None
    occurred_at: datetime
    provider_payment_id: str | None = None
    payment_order_id: int | None = None
    amount_minor: int | None = None
    currency: str | None = None
    payload: dict[str, Any] = field(default_factory=dict)
    provider_refund_id: str | None = None
    reported_provider: str | None = None


# Compatibility for the providers and callers that only handle notifications.
NormalizedWebhookEvent = VerifiedPaymentEvent


@dataclass(frozen=True, slots=True)
class RefundPage:
    refunds: tuple[VerifiedPaymentEvent, ...]
    next_cursor: str | None = None


@dataclass(frozen=True, slots=True)
class RefundObservation:
    provider_payment_id: str
    provider_refund_id: str
    status: Literal["pending", "succeeded", "canceled"]
    amount_minor: int
    currency: str
    event: VerifiedPaymentEvent | None = None


@dataclass(frozen=True, slots=True)
class StatementTotal:
    provider: str
    currency: str
    kind: str
    count: int
    amount_minor: int


class LookupIssue(StrEnum):
    NOT_FOUND = "not_found"
    TEMPORARY = "temporary"
    UNSUPPORTED = "unsupported"
    INVALID = "invalid_response"
    WRONG_ID = "wrong_operation"
    UNAVAILABLE = "not_configured"
    CURSOR = "invalid_cursor"


class PaymentLookupError(RuntimeError):
    def __init__(self, issue: LookupIssue) -> None:
        super().__init__(issue.value)
        self.issue = issue


class LedgerResult(StrEnum):
    INSERTED = "inserted"
    DUPLICATE = "duplicate"
    CONFLICT = "conflict"
