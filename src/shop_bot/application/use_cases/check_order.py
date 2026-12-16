from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from shop_bot.application.delivery import notify_committed
from shop_bot.application.job_names import JobName
from shop_bot.application.ports import JobQueue, UnitOfWorkFactory
from shop_bot.core.exceptions import ConflictError, NotFoundError
from shop_bot.domain.audit import AuditAggregateType, AuditEventName
from shop_bot.domain.entities.payment import PaymentStatus


YOO_KASSA_CHECKOUT = re.compile(
    r"https://yoomoney\.ru/(?:api-pages/v2/payment-confirm/epl|checkout/payments/v2/contract)"
    r"\?orderId=([a-zA-Z0-9_-]{1,128})"
)


ANSWERS = {
    "review": "Сотрудник проверяет платёж. Не оплачивайте заказ повторно.",
    "profile": "Откройте «Мой VPN» и обновите данные профиля. При ошибке сообщите номер заказа.",
    "refund": "Откройте историю заказов и проверьте сумму возврата. Срок зачисления уточните в банке.",
    "contact": "Для проверки напишите сотруднику и укажите номер заказа. Ключ и реквизиты отправлять не нужно.",
}


def _public_ticket(ticket: Mapping[str, Any]) -> dict[str, Any]:
    return {"status": ticket["status"], "reply": ANSWERS.get(ticket.get("answer"))}


@dataclass(slots=True)
class CheckOrder:
    uow_factory: UnitOfWorkFactory
    job_queue: JobQueue
    clock: Callable[[], datetime]
    enabled: bool
    support_username: str | None
    pilot: bool = False

    async def by_intent(self, *, telegram_id: int, tariff_id: int, intent_id: str) -> int | None:
        """Recover an accepted request even if prices have changed since the first commit."""
        async with self.uow_factory() as uow:
            owner = await uow.users.get_user_by_contact("telegram_id", str(telegram_id))
            if not owner:
                return None
            order = await uow.payments.get_order_entity_by_idempotency(
                f"tg-ui2:{telegram_id}:{tariff_id}:{intent_id}"
            )
            if order and order.user_id == owner["user_id"] and order.tariff_id == tariff_id:
                return order.id
            return None

    async def checkout_link(self, *, telegram_id: int, order_id: int) -> str:
        """Read the recorded confirmation URL for a pending order owned by this customer."""
        async with self.uow_factory() as uow:
            owner = await uow.users.get_user_by_contact("telegram_id", str(telegram_id))
            rows = await uow.checks.for_owner(owner["user_id"], order_id=order_id, lock=True) if owner else []
            if not rows:
                raise NotFoundError("Checkout unavailable")
            row = rows[0]
            if (
                row["status"] != PaymentStatus.PENDING
                or row["provider"] != "yookassa"
                or row["disputed"]
                or row["refunded_minor"] != 0
                or row["check_status"] == "review"
            ):
                raise NotFoundError("Checkout unavailable")
            attempt = await uow.payments.get_latest_attempt_entity(order_id)
            if (
                not attempt
                or attempt.status != PaymentStatus.PENDING
                or attempt.provider != "yookassa"
                or not attempt.payment_url
            ):
                raise NotFoundError("Checkout unavailable")
            confirmation = YOO_KASSA_CHECKOUT.fullmatch(attempt.payment_url)
            if not confirmation or confirmation[1] != attempt.provider_payment_id:
                raise NotFoundError("Checkout unavailable")
            return attempt.payment_url

    async def execute(self, *, telegram_id: int, order_id: int, request_id: str) -> dict[str, Any]:
        queued = False
        async with self.uow_factory() as uow:
            owner = await uow.users.get_user_by_contact("telegram_id", str(telegram_id))
            rows = await uow.checks.for_owner(owner["user_id"], order_id=order_id, lock=True) if owner else []
            if not rows:
                raise NotFoundError("Order not found")
            row = rows[0]
            now = self.clock()
            if (self.enabled and row["status"] == "pending" and row["provider"] == "yookassa"
                    and not row["disputed"] and not row["refunded_minor"]):
                key = uuid5(NAMESPACE_URL, f"telegram:{telegram_id}:{request_id}")
                queued = await uow.checks.request(order_id, key, now=now)
                # Re-read after the lock. A worker or another callback may have won the race.
                row = (await uow.checks.for_owner(owner["user_id"], order_id=order_id))[0]
            result = self._view(row, now)
            if self.pilot:
                result["ticket"] = _public_ticket(await uow.audit.support(order_id))
        if queued:
            await notify_committed(self.job_queue, JobName.RECONCILE_PAYMENTS, order_id)
        return result

    async def ask(
        self, *, telegram_id: int, order_id: int,
        family_ticket_id: int | None = None, family_state: str = "opened",
    ) -> dict[str, Any]:
        if not self.pilot:
            raise NotFoundError("Pilot unavailable")
        async with self.uow_factory() as uow:
            owner = await uow.users.get_user_by_contact("telegram_id", str(telegram_id))
            order = await uow.payments.get_order(order_id, for_update=True)
            if not owner or not order or order["user_id"] != owner["user_id"]:
                raise NotFoundError("Order not found")
            ticket = await uow.audit.support(order_id)
            if family_ticket_id is not None:
                # The verified Family conversation is the sole reply channel. Mirror only its state.
                rank = {"opened": 1, "answered": 2, "closed": 3}
                previous = ticket.get("family_ticket_id", 0)
                if previous > family_ticket_id or (
                    previous == family_ticket_id and rank[ticket["status"]] >= rank[family_state]
                ):
                    return _public_ticket(ticket)
                ticket = {"status": family_state, "family_ticket_id": family_ticket_id}
            elif ticket["status"] == "none":
                ticket = {"status": "opened"}
            else:
                return _public_ticket(ticket)
            await uow.audit.append(
                event_name=AuditEventName.PILOT_SUPPORT, aggregate_type=AuditAggregateType.PAYMENT_ORDER,
                aggregate_id=order_id, payload=ticket, created_at=self.clock(),
            )
            return _public_ticket(ticket)

    async def queue(self) -> list[dict[str, Any]]:
        if not self.pilot:
            return []
        async with self.uow_factory() as uow:
            return await uow.audit.support_queue()

    async def respond(
        self, order_id: int, *, revision: int, operator: str, action: str, answer: str | None,
    ) -> dict[str, Any]:
        if not self.pilot:
            raise NotFoundError("Pilot unavailable")
        async with self.uow_factory() as uow:
            if not await uow.payments.get_order(order_id, for_update=True):
                raise NotFoundError("Order not found")
            ticket = await uow.audit.support(order_id)
            if ticket.get("family_ticket_id"):
                raise ConflictError("Reply through Family")
            if ticket["revision"] != revision:
                raise ConflictError("Refresh the support request")
            if action == "answer" and ticket["status"] in ("opened", "answered") and answer in ANSWERS:
                updated = {"status": "answered", "answer": answer, "operator": operator}
            elif action == "close" and ticket["status"] == "answered":
                updated = {"status": "closed", "answer": ticket["answer"], "operator": operator}
            else:
                raise ConflictError("An answer is required before closing a request")
            new_id = await uow.audit.append(
                event_name=AuditEventName.PILOT_SUPPORT, aggregate_type=AuditAggregateType.PAYMENT_ORDER,
                aggregate_id=order_id, payload=updated, created_at=self.clock(),
            )
            return {**_public_ticket(updated), "revision": new_id}

    async def for_support(self, order_id: int, *, telegram_id: int | None = None) -> dict[str, Any]:
        """Read the same customer status without requesting a provider check."""
        async with self.uow_factory() as uow:
            order = await uow.payments.get_order(order_id)
            if telegram_id is not None:
                owner = await uow.users.get_user_by_contact("telegram_id", str(telegram_id))
                if not owner or not order or order["user_id"] != owner["user_id"]:
                    raise NotFoundError("Order not found")
            rows = await uow.checks.for_owner(order["user_id"], order_id=order_id) if order else []
            if not rows:
                raise NotFoundError("Order not found")
            status = self._view(rows[0], self.clock())
            data = {key: status[key] for key in (
                "payment_order_id", "state", "issuance", "created_at", "amount_minor", "currency",
                "refunded_minor", "starts_at", "last_checked_at", "waiting_since",
            )}
            if telegram_id is not None:
                data["operations"] = [dict(r) for r in await uow.payments.confirmed_operations(order_id)]
            if self.pilot:
                ticket = await uow.audit.support(order_id)
                data["ticket"] = {**_public_ticket(ticket), "revision": ticket["revision"]}
                if ticket.get("family_ticket_id"):
                    data["ticket"]["family_ticket_id"] = ticket["family_ticket_id"]
            return data

    async def history(self, *, telegram_id: int, before: int | None = None) -> dict[str, Any]:
        async with self.uow_factory() as uow:
            owner = await uow.users.get_user_by_contact("telegram_id", str(telegram_id))
            rows = await uow.checks.for_owner(owner["user_id"], before=before) if owner else []
        now = self.clock()
        return {
            "orders": [self._view(row, now) for row in rows[:5]],
            "next_before": rows[4]["payment_order_id"] if len(rows) > 5 else None,
        }

    def _view(self, row: Mapping[str, Any], now: datetime) -> dict[str, Any]:
        issuance = None
        refund = int(row["refunded_minor"])
        if row["disputed"] or refund > row["amount_minor"]:
            state = "disputed"
        elif refund == row["amount_minor"]:
            state = "refunded"
        elif row["status"] == "paid":
            state = "paid"
            if row["is_paid"] is False:
                state = "disputed"
            elif row.get("plan_status") in ("scheduled", "review"):
                issuance = "plan_review" if row["plan_status"] == "review" else "scheduled"
            elif row.get("delivery") in ("paid_waiting", "refund_requested"):
                issuance = row["delivery"]
            elif row["starts_at"] and row["starts_at"] > now:
                issuance = "scheduled"
            elif row["expires_at"] and row["expires_at"] <= now:
                issuance = "ended"
            else:
                issuance = "ready" if row["ready"] else "preparing"
        elif row["status"] in {"cancelled", "expired", "failed"}:
            state = "cancelled"
        elif row["check_status"] == "review":
            state = "disputed"
        elif row["requested_by"] or row["check_status"] in {"running", "done"}:
            state = "checking"
        elif not self.enabled or not row["check_status"] or row["last_reason"] in {"temporary", "not_found"}:
            state = "unavailable"
        else:
            state = "pending"
        return {
            "payment_order_id": row["payment_order_id"], "created_at": row["created_at"],
            "tariff_name": row.get("tariff_name"), "period_days": row.get("requested_period_days"),
            "amount_minor": row["amount_minor"], "currency": row["currency"], "refunded_minor": refund,
            "state": state, "issuance": issuance, "starts_at": row["starts_at"] or row.get("switch_at"),
            "plan_revision": row.get("plan_revision") if row.get("plan_status") in ("scheduled", "review") else None,
            "plan_name": (row.get("plan_snapshot") or {}).get("new_name"),
            "plan_reuse": (row.get("proposal") or row.get("agreement") or {}).get("reuse"),
            "proposed_at": (row.get("proposal") or {}).get("end"),
            "can_confirm_plan": bool(row.get("proposal") and not row["proposal"].get("blocked")),
            "last_checked_at": row["last_checked_at"], "requested_at": row["requested_at"],
            "support_username": self.support_username,
            "waiting_since": row.get("waiting_since") if row.get("delivery") in ("paid_waiting", "issuing") else None,
            "offer_choice": bool(row.get("offered_at") and row.get("delivery") in ("paid_waiting", "issuing")),
            "wait_confirmed": row.get("choice") == "wait",
        }
