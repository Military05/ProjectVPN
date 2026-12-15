from __future__ import annotations

import asyncio
import hashlib
import json
import re
from base64 import b64encode
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from shop_bot.core.config import Settings
from shop_bot.core.exceptions import WebhookAuthenticationError, WebhookPayloadError
from shop_bot.domain.payments.models import (
    LookupIssue, PaymentIntent, PaymentLookupError, PaymentStatus, RefundObservation, RefundPage, StatementTotal, VerifiedPaymentEvent,
)
from shop_bot.infrastructure.payments.base import PaymentAdapter


class YooKassaAdapter(PaymentAdapter):
    provider = "yookassa"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def _invoice(self, order: Mapping[str, Any]) -> dict[str, Any]:
        amount = Decimal(order["amount_minor"]) / Decimal("100")
        return {
            "amount": {"value": f"{amount:.2f}", "currency": order["currency"]},
            "capture": True,
            "confirmation": {"type": "redirect", "return_url": str(self.settings.yookassa_return_url)},
            "description": f"Subscription order {order['payment_order_id']}",
            "metadata": {"payment_order_id": int(order["payment_order_id"]), "provider": self.provider},
        }

    def invoice_fingerprint(self, order: Mapping[str, Any]) -> str | None:
        if not self.settings.yookassa_shop_id or not self.settings.yookassa_secret_key:
            return None
        obj = ["POST /v3/payments", self.settings.yookassa_shop_id, order["idempotency_key"], self._invoice(order)]
        return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    async def verify_merchant(self) -> None:
        """Fail closed before creating an invoice with a mismatched shop or environment."""
        info = await self._fetch("me")
        expected_test = not self.settings.is_production
        if (info.get("account_id") != self.settings.yookassa_shop_id
                or info.get("status") != "enabled"
                or info.get("test") is not expected_test):
            raise PaymentLookupError(LookupIssue.INVALID)

    def _check_payment_mode(self, obj: Any) -> None:
        expected_test = not self.settings.is_production
        if self.settings.closed_beta_enabled and (
            not isinstance(obj, dict) or obj.get("test") is not expected_test
        ):
            raise PaymentLookupError(LookupIssue.INVALID)

    async def create_payment(self, *, order: Mapping[str, Any], return_url: str) -> PaymentIntent:
        del return_url
        if not self.settings.yookassa_shop_id or not self.settings.yookassa_secret_key:
            raise RuntimeError("YooKassa credentials are not configured")
        if self.settings.closed_beta_enabled:
            async with asyncio.timeout(min(5.0, self.settings.request_timeout_seconds)):
                await self.verify_merchant()
        payload = self._invoice(order)
        async with httpx.AsyncClient(timeout=self.settings.request_timeout_seconds) as client:
            response = await client.post(
                "https://api.yookassa.ru/v3/payments",
                json=payload,
                headers={"Authorization": f"Basic {self._basic_auth()}", "Idempotence-Key": str(order["idempotency_key"])},
            )
            response.raise_for_status()
            body = response.json()
        self._check_payment_mode(body)
        return PaymentIntent(
            provider=self.provider,
            provider_payment_id=self._object_id(body.get("id")),
            status=self._normalize_status(str(body.get("status", ""))),
            payment_url=body.get("confirmation", {}).get("confirmation_url"),
            payload={"id": body["id"], "status": body["status"]},
        )

    async def _fetch(self, resource: str, params: dict[str, str] | None = None) -> dict[str, Any]:
        if not self.settings.yookassa_shop_id or not self.settings.yookassa_secret_key:
            raise PaymentLookupError(LookupIssue.UNAVAILABLE)
        try:
            async with httpx.AsyncClient(timeout=self.settings.request_timeout_seconds) as client:
                response = await client.get(
                    f"https://api.yookassa.ru/v3/{resource}",
                    headers={"Authorization": f"Basic {self._basic_auth()}"},
                    **({"params": params} if params else {}),
                )
                response.raise_for_status()
                result = response.json()
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code
            if code == 404:
                issue = LookupIssue.NOT_FOUND
            elif code in (408, 429) or code >= 500:
                issue = LookupIssue.TEMPORARY
            elif code in (401, 403):
                issue = LookupIssue.UNAVAILABLE
            elif code == 400 and params and "cursor" in params:
                issue = LookupIssue.CURSOR
            else:
                issue = LookupIssue.INVALID
            raise PaymentLookupError(issue) from exc
        except httpx.HTTPError as exc:
            raise PaymentLookupError(LookupIssue.TEMPORARY) from exc
        except ValueError as exc:
            raise PaymentLookupError(LookupIssue.INVALID) from exc
        if not isinstance(result, dict):
            raise PaymentLookupError(LookupIssue.INVALID)
        return result

    @staticmethod
    def _object_id(raw: Any) -> str:
        if not isinstance(raw, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", raw):
            raise PaymentLookupError(LookupIssue.INVALID)
        return raw

    async def read_payment(self, provider_payment_id: str) -> VerifiedPaymentEvent:
        payment_id = self._object_id(provider_payment_id)
        obj = await self._fetch(f"payments/{payment_id}")
        if obj.get("id") != payment_id:
            raise PaymentLookupError(LookupIssue.WRONG_ID)
        try:
            return self._normalize_payment(obj)
        except WebhookPayloadError as exc:
            raise PaymentLookupError(LookupIssue.INVALID) from exc

    async def read_refund(self, provider_refund_id: str) -> RefundObservation:
        refund_id = self._object_id(provider_refund_id)
        obj = await self._fetch(f"refunds/{refund_id}")
        if obj.get("id") != refund_id:
            raise PaymentLookupError(LookupIssue.WRONG_ID)
        status, amount = obj.get("status"), obj.get("amount")
        if status not in ("pending", "succeeded", "canceled") or not isinstance(amount, dict):
            raise PaymentLookupError(LookupIssue.INVALID)
        try:
            value = self._money_to_minor(amount.get("value"))
            currency = self._optional_currency(amount.get("currency"))
            if not value or not currency:
                raise PaymentLookupError(LookupIssue.INVALID)
            return RefundObservation(
                provider_payment_id=self._object_id(obj.get("payment_id")), provider_refund_id=refund_id,
                amount_minor=value, currency=currency, status=status,
                event=self._normalize_refund(obj) if status == "succeeded" else None,
            )
        except WebhookPayloadError as exc:
            raise PaymentLookupError(LookupIssue.INVALID) from exc

    async def statement_totals(self, start: datetime, stop: datetime) -> tuple[StatementTotal, ...]:
        """Read an independent daily statement. Do not book or activate anything from this report."""
        if start.utcoffset() is None or stop.utcoffset() is None or start >= stop:
            raise ValueError("Invalid statement window")
        totals: dict[tuple[str, str], list[int]] = {}
        for resource, field, kind in (
            ("payments", "captured_at", "payment_paid"), ("refunds", "created_at", "refund_succeeded"),
        ):
            params = {
                "limit": "100", "status": "succeeded",
                f"{field}.gte": start.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                f"{field}.lt": stop.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            }
            seen: dict[str, tuple[int, str]] = {}
            cursors: set[str] = set()
            while True:
                data = await self._fetch(resource, params)
                objects, cursor = data.get("items"), data.get("next_cursor")
                if not isinstance(objects, list) or len(objects) > 100:
                    raise PaymentLookupError(LookupIssue.INVALID)
                for obj in objects:
                    if not isinstance(obj, dict) or obj.get("status") != "succeeded" or not obj.get(field):
                        raise PaymentLookupError(LookupIssue.INVALID)
                    try:
                        event = self._normalize_payment(obj) if resource == "payments" else self._normalize_refund(obj)
                    except WebhookPayloadError as exc:
                        raise PaymentLookupError(LookupIssue.INVALID) from exc
                    if not event.currency or not event.amount_minor or not start <= event.occurred_at < stop:
                        raise PaymentLookupError(LookupIssue.INVALID)
                    identity = (event.amount_minor, event.currency)
                    if obj["id"] in seen:
                        if seen[obj["id"]] != identity:
                            raise PaymentLookupError(LookupIssue.INVALID)
                        continue
                    seen[obj["id"]] = identity
                    item = totals.setdefault((kind, event.currency), [0, 0])
                    item[0] += 1
                    item[1] += event.amount_minor
                if cursor is None:
                    break
                if (not isinstance(cursor, str) or not cursor.strip() or len(cursor) > 1024
                        or cursor in cursors or len(cursors) >= 999):
                    raise PaymentLookupError(LookupIssue.CURSOR)
                cursors.add(cursor)
                params["cursor"] = cursor
        return tuple(StatementTotal(self.provider, currency, kind, n, amount)
                     for (kind, currency), (n, amount) in sorted(totals.items()))

    async def list_refunds(
        self, *, provider_payment_id: str | None = None, cursor: str | None = None,
        created_from: datetime | None = None, created_to: datetime | None = None, limit: int = 50,
    ) -> RefundPage:
        if not 1 <= limit <= 100:
            raise ValueError("Invalid refund page size")
        params = {"limit": str(limit), "status": "succeeded"}
        if provider_payment_id is not None:
            params["payment_id"] = self._object_id(provider_payment_id)
        if cursor:
            params["cursor"] = cursor
        for key, instant in (("created_at.gte", created_from), ("created_at.lt", created_to)):
            if instant is not None:
                if instant.utcoffset() is None:
                    raise ValueError("Refund range needs UTC instants")
                params[key] = instant.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        data = await self._fetch("refunds", params)
        items, following = data.get("items"), data.get("next_cursor")
        if not isinstance(items, list) or len(items) > limit:
            raise PaymentLookupError(LookupIssue.INVALID)
        if following is not None and (
            not isinstance(following, str) or not following.strip() or following == cursor or len(following) > 1024
        ):
            raise PaymentLookupError(LookupIssue.CURSOR)
        results = []
        for obj in items:
            if not isinstance(obj, dict):
                raise PaymentLookupError(LookupIssue.INVALID)
            if provider_payment_id is not None and obj.get("payment_id") != provider_payment_id:
                raise PaymentLookupError(LookupIssue.WRONG_ID)
            try:
                results.append(self._normalize_refund(obj))
            except WebhookPayloadError as exc:
                raise PaymentLookupError(LookupIssue.INVALID) from exc
        return RefundPage(tuple(results), following)

    async def verify_and_normalize_webhook(self, *, raw_body: bytes, headers: Mapping[str, str]) -> VerifiedPaymentEvent:
        del headers
        inbound = self._parse_json(raw_body)
        event_type = inbound.get("event")
        obj = inbound.get("object")
        if not isinstance(obj, dict) or not obj.get("id"):
            raise WebhookPayloadError("YooKassa webhook object id is missing")
        try:
            object_id = self._object_id(obj["id"])
            if event_type == "refund.succeeded":
                refund = await self._fetch(f"refunds/{object_id}")
                if refund.get("id") != object_id:
                    raise PaymentLookupError(LookupIssue.WRONG_ID)
                return self._normalize_refund(refund)
            if not isinstance(event_type, str) or not event_type.startswith("payment."):
                raise WebhookPayloadError("Unsupported YooKassa event")
            return await self.read_payment(object_id)
        except PaymentLookupError as exc:
            raise WebhookAuthenticationError("YooKassa webhook verification failed") from exc

    def _normalize_refund(self, obj: dict[str, Any]) -> VerifiedPaymentEvent:
        if obj.get("status") != "succeeded":
            raise PaymentLookupError(LookupIssue.INVALID)
        refund_id = self._object_id(obj.get("id"))
        payment_id = self._object_id(obj.get("payment_id"))
        amount = obj.get("amount")
        if not isinstance(amount, dict):
            raise WebhookPayloadError("Invalid refund amount")
        return VerifiedPaymentEvent(
            provider=self.provider, event_key=f"yookassa:refund:{refund_id}:succeeded",
            event_type="refund.succeeded", status=None, occurred_at=self._occurred_at(obj),
            provider_payment_id=payment_id, provider_refund_id=refund_id,
            amount_minor=self._money_to_minor(amount.get("value")),
            currency=self._optional_currency(amount.get("currency")),
            payload={"object": {"id": refund_id, "payment_id": payment_id, "status": "succeeded"}},
        )

    def _normalize_payment(self, obj: dict[str, Any]) -> VerifiedPaymentEvent:
        self._check_payment_mode(obj)
        payment_id = self._object_id(obj.get("id"))
        raw_status = str(obj.get("status") or "").lower()
        status = self._normalize_status(raw_status)
        if status == "paid" and obj.get("paid") is not True:
            raise PaymentLookupError(LookupIssue.INVALID)
        amount, metadata = obj.get("amount", {}), obj.get("metadata", {})
        if not isinstance(amount, dict) or not isinstance(metadata, dict):
            raise WebhookPayloadError("Invalid payment data")
        return VerifiedPaymentEvent(
            provider=self.provider, event_key=f"yookassa:{payment_id}:payment.{raw_status}:{raw_status}",
            event_type=f"payment.{raw_status}", status=status, occurred_at=self._occurred_at(obj),
            provider_payment_id=payment_id, payment_order_id=self._optional_int(metadata.get("payment_order_id")),
            reported_provider=str(metadata["provider"]) if "provider" in metadata else None,
            amount_minor=self._money_to_minor(amount.get("value")),
            currency=self._optional_currency(amount.get("currency")),
            payload={"object": {"id": payment_id, "status": raw_status}},
        )

    def _basic_auth(self) -> str:
        if not self.settings.yookassa_shop_id or not self.settings.yookassa_secret_key:
            raise WebhookAuthenticationError("YooKassa credentials are missing")
        return b64encode(f"{self.settings.yookassa_shop_id}:{self.settings.yookassa_secret_key}".encode()).decode("ascii")

    @staticmethod
    def _parse_json(raw_body: bytes) -> dict[str, Any]:
        try:
            payload = json.loads(raw_body)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WebhookPayloadError("YooKassa webhook payload is invalid") from exc
        if not isinstance(payload, dict):
            raise WebhookPayloadError("YooKassa webhook payload is invalid")
        return payload

    @staticmethod
    def _normalize_status(value: str) -> PaymentStatus:
        statuses: dict[str, PaymentStatus] = {
            "succeeded": "paid", "pending": "pending", "waiting_for_capture": "authorized", "canceled": "cancelled",
        }
        if value not in statuses:
            raise PaymentLookupError(LookupIssue.INVALID)
        return statuses[value]

    @staticmethod
    def _optional_int(value: Any) -> int | None:
        if value in (None, ""):
            return None
        try:
            number = int(str(value))
            if not 0 < number < 2**63:
                raise ValueError
            return number
        except (TypeError, ValueError) as exc:
            raise WebhookPayloadError("YooKassa order reference is invalid") from exc

    @staticmethod
    def _money_to_minor(value: Any) -> int | None:
        if value in (None, ""):
            return None
        try:
            if not re.fullmatch(r"[0-9]{1,17}(?:\.[0-9]{1,2})?", str(value)):
                raise ValueError
            amount = Decimal(str(value)) * Decimal("100")
        except (InvalidOperation, ValueError) as exc:
            raise WebhookPayloadError("YooKassa amount is invalid") from exc
        integral = amount.to_integral_value()
        if amount != integral or not 0 < integral < 2**63:
            raise WebhookPayloadError("YooKassa amount has unsupported precision")
        return int(integral)

    @staticmethod
    def _optional_currency(value: Any) -> str | None:
        if value is None:
            return None
        normalized = str(value).strip().upper()
        return normalized or None

    @staticmethod
    def _occurred_at(provider_object: dict[str, Any]) -> datetime:
        for field in ("captured_at", "created_at"):
            raw = provider_object.get(field)
            if isinstance(raw, str) and raw:
                try:
                    instant = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                    if instant.utcoffset() is None:
                        raise ValueError
                    return instant.astimezone(UTC)
                except (OverflowError, ValueError) as exc:
                    raise WebhookPayloadError("Invalid provider timestamp") from exc
        return datetime.now(UTC)
