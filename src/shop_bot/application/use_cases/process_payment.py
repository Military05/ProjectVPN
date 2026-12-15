from __future__ import annotations

from shop_bot.application.use_cases.fulfillment import accept_paid_order, cancel_delivery, pending_access
from shop_bot.core.telemetry import effect, link
from shop_bot.application.delivery import notify_committed
from shop_bot.application.use_cases.notifications import payment_notice
from shop_bot.application.job_names import JobName
from shop_bot.application.use_cases.sync_vpn_expiry import ExpiryPolicy, notify_expiry
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable

from shop_bot.application.ports import JobQueue, UnitOfWorkFactory
from shop_bot.application.use_cases.activate_subscription import ActivateSubscription
from shop_bot.domain.audit import AuditAggregateType, AuditEventName
from shop_bot.domain.entities.payment import (
    PaymentAttempt,
    PaymentEvent,
    PaymentEventStatus,
    PaymentOrder,
    PaymentStatus,
    PaymentTransitionResult,
)
from shop_bot.domain.errors import PaymentInvariantViolation
from shop_bot.domain.payments.models import LedgerResult
from shop_bot.domain.repositories.interfaces import UnitOfWork
from shop_bot.domain.services.payment_settlement import settlement_differences, validate_paid_settlement
from shop_bot.domain.services.subscription_policy import SubscriptionActivation


@dataclass(frozen=True, slots=True)
class PaymentProcessingContext:
    event: PaymentEvent
    order: PaymentOrder
    attempt: PaymentAttempt | None


@dataclass(slots=True)
class ProcessPayment:
    uow_factory: UnitOfWorkFactory
    activate_subscription: ActivateSubscription
    job_queue: JobQueue
    clock: Callable[[], datetime]
    expiry_policy: ExpiryPolicy = ExpiryPolicy()

    async def execute(self, *, payment_event_id: int) -> dict[str, Any]:
        now = self.clock()
        expiry_task_id: int | None = None
        provision_subscription_id: int | None = None
        revoke_vpn_configuration_id: int | None = None
        async with self.uow_factory() as uow:
            event = await uow.payments.get_event_entity(payment_event_id, for_update=True)
            if event is None:
                return {"status": "missing"}
            link(event_id=event.id, order_id=event.payment_order_id)
            if event.status in {PaymentEventStatus.PROCESSED, PaymentEventStatus.IGNORED}:
                effect("duplicate")
                return {"status": str(event.status)}

            if event.status == PaymentEventStatus.FAILED:
                return {"status": "rejected"}
            if event.payment_attempt_id is None and event.provider_payment_id:
                linked = await uow.payments.get_attempt_entity_by_provider_payment_id(
                    event.provider, event.provider_payment_id,
                )
                if linked is None:
                    # An authenticated notification can race invoice finalization.
                    # Never use the order number in metadata as a substitute.
                    event.status = PaymentEventStatus.PROCESSING
                    event.error_message = "awaiting_attempt"
                    await uow.payments.save_event_entity(event)
                    await self._report(uow, event, now, "unknown_attempt", ["provider_payment_id"])
                    return {"status": "pending"}
                if event.payment_order_id is not None and event.payment_order_id != linked.payment_order_id:
                    return await self._reject_paid_event(uow, event, now, "payment_order_id")
                event.payment_order_id, event.payment_attempt_id = linked.payment_order_id, linked.id
                await uow.finance.resolve(f"unknown_attempt:{event.id}", now=now, reason="attempt_linked")

            link(order_id=event.payment_order_id)
            if event.event_type == "refund.succeeded":
                refund_result = await self._process_refund(uow, event=event, now=now)
                revoke_vpn_configuration_id = refund_result.pop("revoke_vpn_configuration_id", None)
                refund_subscription = refund_result.pop("expiry_subscription_id", None)
                if refund_subscription is not None:
                    expiry_task_id = await self.expiry_policy.plan_subscription(
                        uow, refund_subscription, event_key=f"refund:{payment_event_id}", now=now,
                    )
                result = refund_result
            else:
                resolved = await self._resolve_context(uow, event=event, now=now)
                if isinstance(resolved, dict):
                    return resolved
                status = resolved.event.normalized_payment_status()
                if status is PaymentStatus.PAID:
                    paid_result = await self._process_paid(uow, context=resolved, now=now)
                    if isinstance(paid_result, dict):
                        result = paid_result
                    else:
                        provision_subscription_id = paid_result
                        if provision_subscription_id is not None:
                            expiry_task_id = await self.expiry_policy.plan_subscription(
                                uow, provision_subscription_id, event_key=f"payment:{payment_event_id}", now=now,
                            )
                        result = {"status": "processed", "subscription_id": provision_subscription_id}
                elif status in {PaymentStatus.FAILED, PaymentStatus.EXPIRED, PaymentStatus.CANCELLED}:
                    result = await self._process_unsuccessful(uow, context=resolved, status=status, now=now)
                else:
                    resolved.event.ignore(now)
                    await uow.payments.save_event_entity(resolved.event)
                    result = {"status": "processed", "subscription_id": None}

        if provision_subscription_id is not None:
            await notify_committed(self.job_queue, JobName.PROVISION_SUBSCRIPTION, provision_subscription_id)
        if revoke_vpn_configuration_id is not None:
            await notify_committed(self.job_queue, JobName.REVOKE_VPN_CONFIGURATION, revoke_vpn_configuration_id, "expiration")
        await notify_expiry(self.job_queue, expiry_task_id)
        return result

    async def _process_refund(
        self, uow: UnitOfWork, *, event: PaymentEvent, now: datetime
    ) -> dict[str, Any]:
        if event.payment_attempt_id is None:
            return await self._reject_paid_event(uow, event, now, "refund has no original payment attempt")
        attempt = await uow.payments.get_attempt_entity(event.payment_attempt_id)
        if attempt is None:
            return await self._reject_paid_event(uow, event, now, "refund original payment attempt is missing")
        order = await uow.payments.get_order_entity(attempt.payment_order_id, for_update=True)
        if order is None:
            return await self._reject_paid_event(uow, event, now, "refund payment order is missing")
        attempt = await uow.payments.get_attempt_entity(event.payment_attempt_id, for_update=True)
        if attempt is None:
            return await self._reject_paid_event(uow, event, now, "refund original payment attempt is missing")
        fields = settlement_differences(event, attempt, order, refund=True)
        if not event.refund_id:
            fields.append("provider_refund_id")
        if fields:
            return await self._reject_paid_event(uow, event, now, ", ".join(fields))
        assert event.amount_minor is not None and event.currency and event.refund_id
        ledger = await uow.payments.create_provider_transaction(
            payment_order_id=int(order.id), payment_attempt_id=attempt.id,
            provider=event.provider, transaction_type="refund_succeeded",
            provider_transaction_key=event.event_key, operation_id=event.refund_id,
            transaction_status="succeeded", amount_minor=event.amount_minor,
            currency=event.currency, payload=event.payload,
        )
        if ledger == LedgerResult.CONFLICT:
            return await self._reject_paid_event(uow, event, now, "provider_refund_id")
        matched = await uow.refunds.match(
            event.provider, event.refund_id, attempt_id=int(attempt.id), amount_minor=event.amount_minor,
            currency=event.currency, event_id=int(event.id), now=now,
        )
        if matched == "mismatch":
            await self._report(uow, event, now, "refund_request_mismatch", ["provider_refund_id", "amount_minor"])
        elif matched:
            await uow.finance.resolve(f"refund_request:{matched}", now=now, reason="refund_verified")
        if ledger == LedgerResult.DUPLICATE:
            effect("duplicate")
            return await self._ignore_event(uow, event, now)
        link(order_id=order.id)
        effect("refund")
        cumulative = await self._refunded(uow, order, attempt)
        if cumulative > order.amount.minor:
            await self._report(uow, event, now, "refund_excess", ["amount_minor"])
        if order.status != PaymentStatus.PAID:
            await uow.finance.report(
                key=f"early_refund:{attempt.id}", kind="early_refund", provider=order.provider,
                now=now, order_id=order.id, attempt_id=attempt.id, event_id=event.id,
                payment_id=event.provider_payment_id, refund_id=event.refund_id,
                details={"refunded_minor": cumulative, "currency": order.amount.currency},
            )
        elif (
            (owner := await uow.payments.settled_attempt_id(int(order.id))) is not None
            and owner != attempt.id
        ) or (attempt.status != PaymentStatus.PAID and "manual_settlement" not in order.metadata):
            await self._report(uow, event, now, "refund_wrong_attempt", ["payment_attempt_id"])
            event.mark_processed(now)
            await uow.payments.save_event_entity(event)
            return {"status": "processed", "subscription_id": None}
        expiry_subscription_id: int | None = None
        revoke_id: int | None = None
        if cumulative <= order.amount.minor and order.status == PaymentStatus.PAID:
            await payment_notice(uow, order, now, refund_total=cumulative)
        if cumulative == order.amount.minor and order.status == PaymentStatus.PAID:
            # Renewal also locks subscription before period. The unlocked
            # reference only tells us which subscription to lock first.
            order_id = int(order.id)
            if "capacity" in order.metadata:
                stopped, revoke_id = await cancel_delivery(uow, order, now)
                if stopped:
                    event.mark_processed(now)
                    await uow.payments.save_event_entity(event)
                    return {"status": "processed", "subscription_id": None, "revoke_vpn_configuration_id": revoke_id}
            ref = await uow.subscriptions.get_period_by_payment_order_id(order_id)
            subscription = period = None
            if ref is not None and ref.subscription_id is not None:
                subscription = await uow.subscriptions.get_entity(ref.subscription_id, for_update=True)
                period = await uow.subscriptions.get_period_by_payment_order_id(order_id, for_update=True)
            if (
                ref is None or subscription is None or period is None
                or subscription.user_id != order.user_id
                or subscription.id != ref.subscription_id or period.subscription_id != subscription.id
                or period.id != ref.id or period.payment_order_id != order_id
            ):
                await self._report(uow, event, now, "unmapped_refund", ["subscription_period_id"])
                await uow.audit.append(
                    event_name=AuditEventName.REFUND_ENTITLEMENT_RECONCILIATION_REQUIRED,
                    aggregate_type=AuditAggregateType.PAYMENT_ORDER,
                    aggregate_id=int(order.id),
                    payload={"payment_order_id": int(order.id), "refund_event_key": event.event_key},
                )
            else:
                expiry_subscription_id = int(period.subscription_id)
                period.is_paid = False
                await uow.subscriptions.save_period_entity(period)
                current = await uow.subscriptions.get_current_period_entity(int(period.subscription_id), now)
                if current is None:
                    active_vpn = await uow.vpn.get_active_entity_for_subscription(int(period.subscription_id))
                    if active_vpn is not None and active_vpn.id is not None:
                        revoke_id = int(active_vpn.id)
                if (not await uow.subscriptions.has_funded_period_after(int(period.subscription_id), now)
                        and not await pending_access(uow, int(period.subscription_id))):
                    subscription.expire(now)
                    await uow.subscriptions.save_entity(subscription)
        event.mark_processed(now)
        await uow.payments.save_event_entity(event)
        return {
            "status": "processed", "subscription_id": None,
            "revoke_vpn_configuration_id": revoke_id, "expiry_subscription_id": expiry_subscription_id,
        }

    @staticmethod
    async def _refunded(uow: UnitOfWork, order: PaymentOrder, attempt: PaymentAttempt) -> int:
        assert order.id is not None and attempt.id is not None
        return await uow.payments.sum_provider_transactions(
            payment_order_id=order.id, payment_attempt_id=attempt.id, provider=order.provider,
            transaction_type="refund_succeeded", transaction_status="succeeded",
        )

    async def _resolve_context(
        self,
        uow: UnitOfWork,
        *,
        event: PaymentEvent,
        now: datetime,
    ) -> PaymentProcessingContext | dict[str, str]:
        status = event.normalized_payment_status()
        if status is PaymentStatus.PAID:
            return await self._resolve_paid_context(uow, event=event, now=now)

        attempt_id = event.payment_attempt_id
        order_id = event.payment_order_id
        if order_id is None and attempt_id is not None:
            reference = await uow.payments.get_attempt_entity(attempt_id)
            order_id = reference.payment_order_id if reference else None
        if order_id is None:
            return await self._ignore_event(uow, event, now)
        order = await uow.payments.get_order_entity(order_id, for_update=True)
        if order is None or order.provider != event.provider:
            return await self._ignore_event(uow, event, now)
        if attempt_id is None:
            # Legacy order-only events still require a locked, freshly read attempt.
            latest = await uow.payments.get_latest_attempt_entity(order_id)
            attempt_id = latest.id if latest else None
        attempt = None
        if attempt_id is not None:
            attempt = await uow.payments.get_attempt_entity(attempt_id, for_update=True)
            if (
                attempt is None or attempt.payment_order_id != order_id
                or attempt.provider != event.provider
                or (event.provider_payment_id and event.provider_payment_id != attempt.provider_payment_id)
            ):
                return await self._ignore_event(uow, event, now)
        if event.provider == "yookassa":
            fields = settlement_differences(event, attempt, order)
            if fields:
                return await self._reject_paid_event(uow, event, now, ", ".join(fields))
        return PaymentProcessingContext(event=event, order=order, attempt=attempt)

    async def _resolve_paid_context(
        self,
        uow: UnitOfWork,
        *,
        event: PaymentEvent,
        now: datetime,
    ) -> PaymentProcessingContext | dict[str, str]:
        if event.payment_attempt_id is None:
            return await self._reject_paid_event(uow, event, now, "paid event has no exact payment attempt")
        attempt = await uow.payments.get_attempt_entity(event.payment_attempt_id)
        if attempt is None:
            return await self._reject_paid_event(uow, event, now, "exact payment attempt is missing")
        order = await uow.payments.get_order_entity(attempt.payment_order_id, for_update=True)
        if order is None:
            return await self._reject_paid_event(uow, event, now, "payment order is missing")
        # Re-read after acquiring the canonical order lock to avoid stale state.
        attempt = await uow.payments.get_attempt_entity(event.payment_attempt_id, for_update=True)
        if attempt is None:
            return await self._reject_paid_event(uow, event, now, "exact payment attempt is missing")
        return PaymentProcessingContext(event=event, order=order, attempt=attempt)

    @staticmethod
    async def _ignore_event(uow: UnitOfWork, event: PaymentEvent, now: datetime) -> dict[str, str]:
        event.ignore(now)
        await uow.payments.save_event_entity(event)
        return {"status": "ignored"}

    @staticmethod
    async def _report(
        uow: UnitOfWork, event: PaymentEvent, now: datetime, kind: str, fields: list[str],
    ) -> None:
        await uow.finance.report(
            key=f"{kind}:{event.id}", kind=kind, provider=event.provider,
            now=now, order_id=event.payment_order_id, attempt_id=event.payment_attempt_id,
            event_id=event.id, payment_id=event.provider_payment_id, refund_id=event.refund_id,
            details={"fields": fields, "reported_order": event.reported_payment_order_id,
                     "amount_minor": event.amount_minor, "currency": event.currency},
        )

    @staticmethod
    async def _reject_paid_event(
        uow: UnitOfWork,
        event: PaymentEvent,
        now: datetime,
        reason: str,
    ) -> dict[str, str]:
        effect("payment_rejected")
        await ProcessPayment._report(uow, event, now, "settlement_mismatch", reason.split(", "))
        event.fail(now, reason)
        await uow.payments.save_event_entity(event)
        return {"status": "rejected"}

    async def _process_paid(
        self,
        uow: UnitOfWork,
        *,
        context: PaymentProcessingContext,
        now: datetime,
    ) -> int | None | dict[str, str]:
        event, order, attempt = context.event, context.order, context.attempt
        try:
            validate_paid_settlement(event=event, attempt=attempt, order=order)
        except PaymentInvariantViolation as exc:
            return await self._reject_paid_event(uow, event, now, str(exc))

        assert attempt is not None
        assert event.amount_minor is not None
        assert event.currency is not None

        transition = attempt.apply_provider_status(PaymentStatus.PAID, payload=event.payload)
        if transition is PaymentTransitionResult.STALE:
            await self._report(uow, event, now, "stale_payment", ["status"])
            event.error_message = f"stale paid event for attempt already {attempt.status}"
            event.ignore(now, event.error_message)
            await uow.payments.save_event_entity(event)
            return {"status": "ignored"}
        ledger = await uow.payments.create_provider_transaction(
            payment_order_id=int(order.id), payment_attempt_id=attempt.id,
            provider=event.provider, transaction_type="payment_paid",
            provider_transaction_key=event.event_key, operation_id=event.provider_payment_id,
            transaction_status="paid", amount_minor=event.amount_minor,
            currency=event.currency.strip().upper(), payload=event.payload,
        )
        if ledger == LedgerResult.CONFLICT:
            return await self._reject_paid_event(uow, event, now, "provider_payment_id")
        await uow.finance.resolve(f"check:{order.id}", now=now, reason="payment_verified")
        link(order_id=order.id)
        if ledger == LedgerResult.DUPLICATE:
            effect("duplicate")
            event.mark_processed(now)
            await uow.payments.save_event_entity(event)
            return {"status": "processed"}
        await uow.payments.save_attempt_entity(attempt)
        refunded = await self._refunded(uow, order, attempt)
        if refunded:
            await uow.finance.resolve(f"early_refund:{attempt.id}", now=now, reason="payment_verified")
        subscription_id = None
        if not order.mark_paid(now):
            if "manual_settlement" not in order.metadata:
                await self._report(uow, event, now, "extra_payment", ["provider_payment_id"])
        else:
            await uow.payments.save_order_entity(order)
            effect("payment")
            if 0 < refunded <= order.amount.minor:
                await payment_notice(uow, order, now, refund_total=refunded)
            if refunded >= order.amount.minor:
                if "capacity" in order.metadata:
                    if order.metadata["capacity"].get("transition_id"):
                        await cancel_delivery(uow, order, now)
                    else:
                        await uow.capacity.release(int(order.id), now=now)
                        await uow.capacity.amend(int(order.id), now=now, status="cancelled")
                event.mark_processed(now)
                await uow.payments.save_event_entity(event)
                return {"status": "processed", "subscription_id": None}
            await payment_notice(uow, order, now)
            if "capacity" in order.metadata:
                subscription_id = await accept_paid_order(uow, order, now)
            else:
                activation = await self.activate_subscription.execute(
                    repository=uow.subscriptions,
                    user_id=order.user_id,
                    tariff_id=order.tariff_id,
                    period_days=order.requested_period_days,
                    now=now,
                    payment_order_id=int(order.id),
                )
                if activation.subscription.id is None or activation.period.id is None:
                    raise RuntimeError("Subscription activation was not persisted")
                subscription_id = activation.subscription.id
                link(period_id=activation.period.id, subscription_id=subscription_id)
                effect("issued" if activation.created_new_subscription else "renewal")
                await self._emit_subscription_activated(uow, activation)

        event.mark_processed(now)
        await uow.payments.save_event_entity(event)
        return subscription_id

    @staticmethod
    async def _emit_subscription_activated(
        uow: UnitOfWork,
        activation: SubscriptionActivation,
    ) -> None:
        await uow.audit.append(
            event_name=AuditEventName.SUBSCRIPTION_ACTIVATED,
            aggregate_type=AuditAggregateType.SUBSCRIPTION,
            aggregate_id=activation.subscription.id,
            payload={
                "subscription_id": activation.subscription.id,
                "subscription_period_id": activation.period.id,
                "starts_at": activation.period.starts_at.isoformat(),
                "expires_at": activation.period.expires_at.isoformat(),
            },
        )

    @staticmethod
    async def _process_unsuccessful(
        uow: UnitOfWork,
        *,
        context: PaymentProcessingContext,
        status: PaymentStatus,
        now: datetime,
    ) -> dict[str, Any]:
        event, order, attempt = context.event, context.order, context.attempt
        if attempt is not None:
            transition = attempt.apply_provider_status(status, payload=event.payload)
            if transition is PaymentTransitionResult.STALE:
                event.error_message = f"stale provider status {status} for attempt already {attempt.status}"
                event.ignore(now, event.error_message)
                await uow.payments.save_event_entity(event)
                return {"status": "ignored"}
            if transition is PaymentTransitionResult.DUPLICATE and order.status is status:
                return await ProcessPayment._ignore_event(uow, event, now)
            if transition is PaymentTransitionResult.APPLIED:
                await uow.payments.save_attempt_entity(attempt)
        if order.apply_external_status(status, now):
            await uow.payments.save_order_entity(order)
            if "capacity" in order.metadata:
                if order.metadata["capacity"].get("transition_id"):
                    await cancel_delivery(uow, order, now)
                else:
                    await uow.capacity.release(int(order.id), now=now)
                    await uow.capacity.amend(int(order.id), now=now, status="cancelled")
            await uow.finance.resolve(f"check:{order.id}", now=now, reason="final_status_verified")
        await uow.audit.append(
            event_name=AuditEventName(f"payment_{status}"),
            aggregate_type=AuditAggregateType.PAYMENT_ORDER,
            aggregate_id=int(order.id),
            payload={"payment_order_id": order.id, "status": str(status)},
        )
        event.mark_processed(now)
        await uow.payments.save_event_entity(event)
        return {"status": "processed", "subscription_id": None}
