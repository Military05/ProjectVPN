"""Run ProjectVPN delivery decisions against a capture-only Family transport on the Mac."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from urllib.parse import urlsplit

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from vault import require

from shop_bot.application.use_cases.notifications import Notifications, payment_notice
from shop_bot.domain.services.notifications import DeliveryResult
from shop_bot.infrastructure.persistence.sqlalchemy.uow import SqlAlchemyUnitOfWork


def now():
    return datetime.now(UTC)


class StandNotices:
    """One local sink. No Telegram token, delivery to a live provider or new Family reminder."""

    def __init__(self, lab, receiver):
        url = lab.env["DATABASE_URL"]
        require(
            lab.env["CUSTOMER_MESSAGES_ENABLED"]
            == lab.env["CAPACITY_NOTIFICATIONS_ENABLED"]
            == "false"
            and lab.env["APP_ENV"] == "staging"
            and lab.env["YOOKASSA_SHOP_ID"] == "stand"
            and lab.folder.name.startswith("projectvpn-stand-")
            and urlsplit(url).hostname == "127.0.0.1"
            and urlsplit(url).username == "pvbeta",
            "local_notice_store_required",
        )
        self.engine = create_async_engine(url, pool_size=1, max_overflow=0)
        self.receiver = receiver
        self.buyers = frozenset(lab.participants)
        self.service = Notifications(
            self.uow, now, self, SimpleNamespace(notifications=False), True, 10
        )
        self.due = []

    def uow(self):
        return SqlAlchemyUnitOfWork(self.engine, messages=True)

    async def close(self):
        await self.engine.dispose()

    async def enqueue(self, job, delivery_id):
        self.due.append(delivery_id)

    async def send(self, recipient, message):
        if recipient not in self.buyers:
            return DeliveryResult("failed", "outside_beta")
        # No fallback on a lost acknowledgement. The application marks it uncertain.
        result = await asyncio.to_thread(
            self.receiver,
            recipient,
            "notify",
            body=message.body,
            button=message.button,
            callback=message.callback,
        )
        if result.get("accepted") is not True:
            return DeliveryResult("uncertain", "no_ack")
        return DeliveryResult("sent", "accepted")

    async def collect(self):
        # The normal billing processes keep external messaging disabled. Replay only committed
        # payment effects in the disposable VPN database, through the existing unique event keys.
        async with self.uow() as uow:
            records = (
                await uow.connection.execute(
                    text("""
                SELECT t.payment_order_id, min(t.created_at) AS occurred,
                    coalesce(sum(t.amount_minor) FILTER (WHERE t.transaction_type='refund_succeeded'),0) AS refund
                FROM provider_transactions t
                WHERE (t.transaction_type='payment_paid' AND t.transaction_status='paid')
                   OR (t.transaction_type='refund_succeeded' AND t.transaction_status='succeeded')
                GROUP BY t.payment_order_id ORDER BY t.payment_order_id
            """)
                )
            ).mappings()
            for item in records:
                order = await uow.payments.get_order_entity(item["payment_order_id"])
                if order:
                    await payment_notice(
                        uow, order, item["occurred"], refund_total=int(item["refund"]) or None
                    )

    async def pump(self):
        self.due.clear()
        await self.collect()
        await self.service.dispatch(limit=30)
        return [await self.service.deliver(delivery_id, self.send) for delivery_id in self.due]
