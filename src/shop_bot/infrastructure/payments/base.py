from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from shop_bot.domain.payments.models import (
    LookupIssue, PaymentLookupError, NormalizedWebhookEvent, PaymentIntent, RefundObservation, RefundPage, StatementTotal, VerifiedPaymentEvent,
)


class PaymentAdapter(ABC):
    provider: str

    def invoice_fingerprint(self, order: Mapping[str, Any]) -> str | None:
        return None

    async def read_payment(self, provider_payment_id: str) -> VerifiedPaymentEvent:
        raise PaymentLookupError(LookupIssue.UNSUPPORTED)

    async def read_refund(self, provider_refund_id: str) -> RefundObservation:
        raise PaymentLookupError(LookupIssue.UNSUPPORTED)

    async def statement_totals(self, start: datetime, stop: datetime) -> tuple[StatementTotal, ...]:
        raise PaymentLookupError(LookupIssue.UNSUPPORTED)

    async def list_refunds(
        self, *, provider_payment_id: str | None = None, cursor: str | None = None,
        created_from: datetime | None = None, created_to: datetime | None = None, limit: int = 50,
    ) -> RefundPage:
        raise PaymentLookupError(LookupIssue.UNSUPPORTED)

    @abstractmethod
    async def create_payment(
        self,
        *,
        order: Mapping[str, Any],
        return_url: str,
    ) -> PaymentIntent:
        raise NotImplementedError

    @abstractmethod
    async def verify_and_normalize_webhook(
        self,
        *,
        raw_body: bytes,
        headers: Mapping[str, str],
    ) -> NormalizedWebhookEvent:
        raise NotImplementedError
