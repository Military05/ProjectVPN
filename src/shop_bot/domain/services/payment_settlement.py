from __future__ import annotations

from shop_bot.domain.entities.payment import PaymentAttempt, PaymentEvent, PaymentOrder
from shop_bot.domain.errors import PaymentInvariantViolation


def settlement_differences(
    event: PaymentEvent, attempt: PaymentAttempt | None, order: PaymentOrder, *, refund: bool = False,
) -> list[str]:
    if attempt is None:
        return ["payment_attempt_id"]
    fields = []
    if (
        event.provider != order.provider or event.provider != attempt.provider
        or event.payload.get("reported_provider", event.provider) != event.provider
    ):
        fields.append("provider")
    if attempt.id is None or event.payment_attempt_id != attempt.id:
        fields.append("payment_attempt_id")
    if not event.provider_payment_id or event.provider_payment_id != attempt.provider_payment_id:
        fields.append("provider_payment_id")
    if (
        order.id is None or attempt.payment_order_id != order.id or event.payment_order_id != order.id
        or (event.reported_payment_order_id is not None and event.reported_payment_order_id != order.id)
    ):
        fields.append("payment_order_id")
    if (
        event.amount_minor is None or event.amount_minor <= 0
        or (event.amount_minor > order.amount.minor if refund else event.amount_minor != order.amount.minor)
    ):
        fields.append("amount_minor")
    if not event.currency or event.currency.strip().upper() != order.amount.currency:
        fields.append("currency")
    return fields


def validate_paid_settlement(
    *, event: PaymentEvent, attempt: PaymentAttempt | None, order: PaymentOrder,
) -> None:
    differences = settlement_differences(event, attempt, order)
    if differences:
        raise PaymentInvariantViolation(", ".join(differences))
