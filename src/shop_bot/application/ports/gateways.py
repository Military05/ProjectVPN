from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any, Protocol

from shop_bot.application.job_names import JobName
from shop_bot.domain.node_health import NodeHealthSnapshot
from shop_bot.domain.vpn.expiry import ExpiryClient, ExpiryReading, UpdateClient
from shop_bot.domain.payments.models import (
    NormalizedWebhookEvent, PaymentIntent, RefundObservation, RefundPage, StatementTotal, VerifiedPaymentEvent,
)


class PaymentGateway(Protocol):
    def invoice_fingerprint(self, order: Mapping[str, Any]) -> str | None: ...

    async def read_payment(self, provider_payment_id: str) -> VerifiedPaymentEvent: ...

    async def read_refund(self, provider_refund_id: str) -> RefundObservation: ...

    async def statement_totals(self, start: datetime, stop: datetime) -> tuple[StatementTotal, ...]: ...

    async def list_refunds(
        self, *, provider_payment_id: str | None = None, cursor: str | None = None,
        created_from: datetime | None = None, created_to: datetime | None = None, limit: int = 50,
    ) -> RefundPage: ...

    async def create_payment(self, *, order: Mapping[str, Any], return_url: str) -> PaymentIntent: ...

    async def verify_and_normalize_webhook(
        self,
        *,
        raw_body: bytes,
        headers: Mapping[str, str],
    ) -> NormalizedWebhookEvent: ...


class PaymentGatewayRegistry(Protocol):
    def get(self, provider: str) -> PaymentGateway: ...


class JobQueue(Protocol):
    async def enqueue(self, job_name: JobName, *args: Any) -> None: ...


class PanelGateway(Protocol):
    async def read_expiry(self, client: ExpiryClient) -> ExpiryReading: ...

    async def update_client(self, update: UpdateClient) -> ExpiryReading: ...

    async def provision(self, payload: dict[str, Any]) -> None: ...
    async def confirm_provision(self, payload: dict[str, Any]) -> bool: ...

    async def revoke(self, payload: dict[str, Any]) -> None: ...


class NodeGateway(Protocol):
    async def read_expiry(
        self, *, node: Mapping[str, Any], credential: Mapping[str, Any], client: ExpiryClient,
    ) -> ExpiryReading: ...

    async def update_client(
        self, *, node: Mapping[str, Any], credential: Mapping[str, Any], update: UpdateClient,
    ) -> ExpiryReading: ...

    async def get_snapshot(
        self,
        *,
        node: Mapping[str, Any],
        credential: Mapping[str, Any],
    ) -> NodeHealthSnapshot: ...

    async def retire_journal_record(
        self,
        *,
        node: Mapping[str, Any],
        credential: Mapping[str, Any],
        idempotency_key: str,
    ) -> dict[str, Any]: ...

    async def provision_client(
        self,
        *,
        node: Mapping[str, Any],
        credential: Mapping[str, Any],
        payload: dict[str, Any],
        idempotency_key: str,
    ) -> dict[str, Any]: ...

    async def revoke_client(
        self,
        *,
        node: Mapping[str, Any],
        credential: Mapping[str, Any],
        payload: dict[str, Any],
        idempotency_key: str,
    ) -> dict[str, Any]: ...

    async def get_health(self, *, node: Mapping[str, Any], credential: Mapping[str, Any]) -> dict[str, Any]: ...

    async def get_capabilities(self, *, node: Mapping[str, Any], credential: Mapping[str, Any]) -> dict[str, Any]: ...

    async def get_status(self, *, node: Mapping[str, Any], credential: Mapping[str, Any]) -> dict[str, Any]: ...
