from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable
from uuid import UUID, uuid4

from shop_bot.application.use_cases.capacity import Capacity
from shop_bot.core.telemetry import effect, link
from shop_bot.application.delivery import notify_committed
from shop_bot.application.job_names import JobName
from shop_bot.application.ports import JobQueue, PaymentGatewayRegistry, UnitOfWorkFactory
from shop_bot.core.exceptions import ConflictError, NotFoundError, OfferChanged, ValidationError
from shop_bot.domain.services.offer import offer_tag
from shop_bot.domain.entities.payment import PaymentAttempt, PaymentOrder, PaymentStatus
from shop_bot.domain.payments.models import PaymentIntent


@dataclass(frozen=True, slots=True)
class PreparedPaymentOrder:
    order: PaymentOrder
    tariff_name: str
    attempt: PaymentAttempt
    owns_creation_claim: bool
    creation_lease_token: UUID | None = None


@dataclass(slots=True)
class CreatePayment:
    uow_factory: UnitOfWorkFactory
    payment_registry: PaymentGatewayRegistry
    default_provider: str
    return_url: str
    creation_lease_seconds: int = 30
    clock: Callable[[], datetime] | None = None
    job_queue: JobQueue | None = None
    capacity: Capacity | None = None

    async def execute(
        self,
        *,
        telegram_id: int,
        tariff_id: int,
        provider: str | None = None,
        idempotency_key: str | None = None,
        username: str | None = None,
        name_or_nick: str | None = None,
        server_id: int | None = None,
        transition_id: UUID | None = None,
        confirmed_offer: str | None = None,
    ) -> dict[str, Any]:
        provider_name = provider or self.default_provider
        prepared = await self._prepare_order(
            telegram_id=telegram_id,
            tariff_id=tariff_id,
            provider=provider_name,
            idempotency_key=idempotency_key or uuid4().hex,
            username=username,
            name_or_nick=name_or_nick,
            server_id=server_id, transition_id=transition_id, confirmed_offer=confirmed_offer,
        )
        link(order_id=prepared.order.id)
        if not prepared.owns_creation_claim:
            effect("duplicate")
            return self._response(prepared.order, prepared.tariff_name, prepared.attempt)

        attempt = await self.send_claim(prepared)
        return self._response(prepared.order, prepared.tariff_name, attempt)

    async def send_claim(self, prepared: PreparedPaymentOrder) -> PaymentAttempt:
        try:
            return await self._send_owned_claim(prepared)
        except asyncio.CancelledError:
            # The remote call may already have succeeded. Its lease and request proof survive cancellation.
            try:
                async with asyncio.timeout(3):
                    await self._record_interruption(prepared)
            except Exception as exc:
                logging.getLogger(__name__).warning(
                    "invoice_recovery_deferred order=%s error=%s", prepared.order.id, type(exc).__name__,
                )
            raise

    async def _record_interruption(self, prepared: PreparedPaymentOrder) -> None:
        token, order_id, attempt_id = prepared.creation_lease_token, prepared.order.id, prepared.attempt.id
        if not token or not order_id or not attempt_id:
            return
        async with self.uow_factory() as uow:
            order = await uow.payments.get_order_entity(order_id, for_update=True)
            attempt = await uow.payments.get_attempt_entity(attempt_id, for_update=True)
            if (not order or order.status is not PaymentStatus.PENDING or not attempt
                    or attempt.payment_order_id != order_id or not attempt.owns_creation_claim(token)):
                return
            now = self._now()
            attempt.payload = {**attempt.payload, "creation_interrupted": True}
            attempt.updated_at = now
            await uow.payments.save_attempt_entity(attempt)
            await uow.finance.report(
                key=f"check:{order_id}", kind="invoice_uncertain", provider=order.provider,
                now=now, order_id=order_id, attempt_id=attempt_id, details={"reason": "shutdown_in_flight"},
            )
            # YooKassa polling was registered atomically with the creation claim.
            # Other providers need a human decision before issuing another invoice.

    async def _send_owned_claim(self, prepared: PreparedPaymentOrder) -> PaymentAttempt:
        token = prepared.creation_lease_token
        if token is None:
            raise RuntimeError("Owned payment creation claim has no lease token")

        gateway = self.payment_registry.get(prepared.order.provider)
        try:
            intent = await gateway.create_payment(
                order=self._gateway_order(prepared.order),
                return_url=self.return_url,
            )
        except Exception as exc:
            try:
                await self._fail_owned_claim(prepared.attempt.id, token)
            except Exception as cleanup_exc:  # preserve the original provider/application failure
                exc.add_note(f"Failed to persist payment creation failure: {type(cleanup_exc).__name__}")
            raise

        return await self._finalize_owned_claim(
            order=prepared.order,
            payment_attempt_id=prepared.attempt.id,
            lease_token=token,
            intent=intent,
        )

    def can_replay(self, order: PaymentOrder, attempt: PaymentAttempt, now: datetime) -> bool:
        if order.provider != "yookassa" or attempt.provider != order.provider or attempt.provider_payment_id:
            return False
        if order.status != PaymentStatus.PENDING or attempt.status not in {PaymentStatus.CREATED, PaymentStatus.FAILED}:
            return False
        try:
            started = datetime.fromisoformat(attempt.payload["first_request_at"])
            elapsed = now - started
            hold = order.metadata.get("capacity", {}).get("held_until")
            if hold and datetime.fromisoformat(hold) <= now:
                return False
        except (ValueError, KeyError, TypeError):
            return False
        if not timedelta(0) <= elapsed < timedelta(hours=23):
            return False
        fingerprint = self.payment_registry.get(order.provider).invoice_fingerprint(self._gateway_order(order))
        return fingerprint is not None and fingerprint == attempt.payload.get("request_fingerprint")

    async def _prepare_order(
        self,
        *,
        telegram_id: int,
        tariff_id: int,
        provider: str,
        idempotency_key: str,
        username: str | None,
        name_or_nick: str | None,
        server_id: int | None = None,
        transition_id: UUID | None = None,
        confirmed_offer: str | None = None,
    ) -> PreparedPaymentOrder:
        async with self.uow_factory() as uow:
            user = await uow.users.get_entity_by_contact("telegram_id", str(telegram_id))
            if user is None:
                user = await uow.users.register_telegram_entity(
                    telegram_id,
                    username,
                    name_or_nick or username or f"telegram-{telegram_id}",
                )
            tariff = (await uow.admin.get_tariff_entity(tariff_id, lock=True) if confirmed_offer
                      else await uow.admin.get_tariff_entity(tariff_id))
            if confirmed_offer and (not tariff or not tariff.is_enabled or confirmed_offer != offer_tag(
                telegram_id, tariff_id, server_id, tariff.name, tariff.price.minor,
                tariff.price.currency, tariff.period_days,
            )):
                raise OfferChanged("Offer changed, request a fresh quote")
            if tariff is None:
                raise NotFoundError("Tariff was not found")
            if not tariff.is_enabled:
                raise ValidationError("Tariff is disabled")
            if user.id is None or tariff.id is None:
                raise RuntimeError("Persisted user and tariff must have identifiers")

            candidate = PaymentOrder(
                id=None,
                user_id=user.id,
                tariff_id=tariff.id,
                provider=provider,
                status=PaymentStatus.PENDING,
                amount=tariff.price,
                requested_period_days=tariff.period_days,
                idempotency_key=idempotency_key,
                metadata={"telegram_id": telegram_id, "tariff_name": tariff.name},
            )
            resolved = await uow.payments.add_order_entity(candidate)
            if resolved.id is None:
                raise RuntimeError("Payment order was not persisted")
            order = await uow.payments.get_order_entity(resolved.id, for_update=True)
            if order is None:
                raise RuntimeError("Payment order disappeared during creation")
            if not order.has_same_creation_identity(candidate):
                raise ConflictError("Idempotency key is already used by another payment request")

            now = self._now()
            attempt = await uow.payments.get_latest_attempt_entity(order.id)
            if attempt is not None and order.metadata.get("capacity", {}).get("server_id") != server_id:
                raise ConflictError("The original order selected a different location")
            if attempt is not None and order.metadata.get("capacity", {}).get("transition_id") != (
                str(transition_id) if transition_id else None
            ):
                raise ConflictError("The original order selected different transition terms")
            if attempt is None:
                if self.capacity:
                    await self.capacity.allow_during_pause(
                        uow, order, server_id=server_id, transition_id=transition_id,
                    )
                if self.capacity and self.capacity.policy.enabled:
                    await self.capacity.checkout(uow, order, server_id=server_id, transition_id=transition_id)
                    now = self._now()
                elif server_id is not None or transition_id:
                    raise ValidationError("Location selection is disabled")
            proof: dict[str, Any] = {}
            if attempt is not None:
                if (order.status != PaymentStatus.PENDING or attempt.creation_claim_is_active(now)
                        or attempt.payload.get("creation_interrupted")):
                    return PreparedPaymentOrder(order, tariff.name, attempt, False)
                if provider == "yookassa" and not attempt.provider_payment_id:
                    if not self.can_replay(order, attempt, now):
                        await uow.finance.report(
                            key=f"check:{order.id}", kind="invoice_uncertain", provider=provider,
                            now=now, order_id=order.id, attempt_id=attempt.id,
                            details={"reason": "unverified_replay"},
                        )
                        return PreparedPaymentOrder(order, tariff.name, attempt, False)
                    proof = {key: attempt.payload[key] for key in ("first_request_at", "request_fingerprint")}
                if attempt.status is PaymentStatus.CREATED:
                    attempt.fail_creation(now=now, diagnostic="creation_claim_abandoned")
                    await uow.payments.save_attempt_entity(attempt)
                elif not (
                    attempt.status is PaymentStatus.FAILED
                    and attempt.provider_payment_id is None
                ):
                    return PreparedPaymentOrder(order, tariff.name, attempt, False)

            if order.status != PaymentStatus.PENDING:
                raise ConflictError("Closed order has no invoice")
            if provider == "yookassa" and attempt is None:
                proof = {
                    "first_request_at": now.isoformat(),
                    "request_fingerprint": self.payment_registry.get(provider).invoice_fingerprint(self._gateway_order(order)),
                }
            token = uuid4()
            claim = PaymentAttempt(
                id=None,
                payment_order_id=order.id,
                provider=order.provider,
                status=PaymentStatus.CREATED,
                payload={"creation_state": "claimed", **proof},
            )
            claim.claim_creation(
                now=now,
                lease_expires_at=now + timedelta(seconds=self.creation_lease_seconds),
                lease_token=token,
            )
            claim = await uow.payments.add_attempt_entity(claim)
            if provider == "yookassa":
                assert claim.id is not None
                await uow.checks.schedule(
                    order.id, claim.id, now=now, due=now + timedelta(seconds=self.creation_lease_seconds),
                )
            return PreparedPaymentOrder(order, tariff.name, claim, True, token)

    async def _finalize_owned_claim(
        self,
        *,
        order: PaymentOrder,
        payment_attempt_id: int | None,
        lease_token: UUID,
        intent: PaymentIntent,
    ) -> PaymentAttempt:
        if payment_attempt_id is None or order.id is None:
            raise RuntimeError("Payment creation claim must be persisted before finalization")
        if intent.provider != order.provider or not intent.provider_payment_id:
            raise ConflictError("Unexpected provider invoice")
        waiting: list[int] = []
        async with self.uow_factory() as uow:
            await uow.payments.get_order_entity(order.id, for_update=True)
            attempt = await uow.payments.get_attempt_entity(payment_attempt_id, for_update=True)
            if attempt is None:
                raise RuntimeError("Payment creation claim disappeared before finalization")
            if not attempt.owns_creation_claim(lease_token):
                current = await uow.payments.get_latest_attempt_entity(order.id)
                if current is None:
                    raise ConflictError("Payment creation ownership was lost")
                return current

            now = self._now()
            attempt.finalize_creation(
                status=PaymentStatus(intent.status),
                provider_payment_id=intent.provider_payment_id,
                payment_url=intent.payment_url,
                payload=intent.payload,
                now=now,
            )
            await uow.payments.save_attempt_entity(attempt)
            await uow.payments.create_provider_transaction(
                payment_order_id=order.id,
                payment_attempt_id=attempt.id,
                provider=order.provider,
                transaction_type="invoice_created",
                provider_transaction_key=intent.provider_payment_id,
                transaction_status=str(intent.status),
                amount_minor=order.amount.minor,
                currency=order.amount.currency,
                payload=intent.payload,
            )
            if self.job_queue is not None:
                waiting = await uow.payments.awaiting_link(order.provider, intent.provider_payment_id)
        if self.job_queue is not None:
            for event_id in waiting:
                await notify_committed(self.job_queue, JobName.PROCESS_PAYMENT_EVENT, event_id)
        return attempt

    async def _fail_owned_claim(self, payment_attempt_id: int | None, lease_token: UUID) -> None:
        if payment_attempt_id is None:
            return
        async with self.uow_factory() as uow:
            attempt = await uow.payments.get_attempt_entity(payment_attempt_id, for_update=True)
            if attempt is None or not attempt.owns_creation_claim(lease_token):
                return
            attempt.fail_creation(now=self._now(), diagnostic="provider_create_failed")
            await uow.payments.save_attempt_entity(attempt)

    def _now(self) -> datetime:
        if self.clock is None:
            from shop_bot.core.time import utcnow

            return utcnow()
        return self.clock()

    @staticmethod
    def _gateway_order(order: PaymentOrder) -> dict[str, Any]:
        return {
            "payment_order_id": order.id,
            "user_id": order.user_id,
            "tariff_id": order.tariff_id,
            "provider": order.provider,
            "status": str(order.status),
            "amount_minor": order.amount.minor,
            "currency": order.amount.currency,
            "requested_period_days": order.requested_period_days,
            "idempotency_key": order.idempotency_key,
            "metadata": order.metadata,
        }

    @staticmethod
    def _response(order: PaymentOrder, tariff_name: str, attempt: PaymentAttempt) -> dict[str, Any]:
        return {
            "payment_order_id": order.id,
            "provider": order.provider,
            "status": str(order.status),
            "amount_minor": order.amount.minor,
            "currency": order.amount.currency,
            "payment_url": attempt.payment_url,
            "provider_payment_id": attempt.provider_payment_id,
            "tariff_name": order.metadata.get("tariff_name", tariff_name),
            "period_days": order.requested_period_days,
            **({"purchase_kind": order.metadata["capacity"]["kind"],
                "switch_at": order.metadata["capacity"].get("switch_at"),
                "reserved_until": order.metadata["capacity"]["held_until"]} if "capacity" in order.metadata else {}),
        }
