"""Business events append delivery intents. Dispatch always re-reads current customer state."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from shop_bot.application.delivery import recover_batch
from shop_bot.application.job_names import JobName
from shop_bot.application.ports import JobQueue, UnitOfWorkFactory
from shop_bot.application.use_cases.capacity_control import CapacityControl
from shop_bot.core.exceptions import ConflictError, NotFoundError, ValidationError
from shop_bot.domain.entities.payment import PaymentOrder
from shop_bot.domain.entities.vpn_expiry import ExpiryStatus
from shop_bot.domain.repositories.interfaces import UnitOfWork
from shop_bot.domain.services.notifications import DeliveryResult, Message, Preferences, reminder_kind, render

Row = Mapping[str, Any]
Send = Callable[[int, Message], Awaitable[DeliveryResult]]
Decision = Message | datetime | None


async def payment_notice(
    uow: UnitOfWork, order: PaymentOrder, now: datetime, *, refund_total: int | None = None,
) -> None:
    store = getattr(uow, "notifications", None)
    if getattr(store, "enabled", False) is not True or not order.id:
        return
    if refund_total is not None:
        await store.plan(order.user_id, "refund", "order", order.id, str(refund_total), now)
        return
    # Ready wins over a near-simultaneous receipt. No provider work occurs in this transaction.
    await store.plan(order.user_id, "ready", "order", order.id, "1", now, due=now + timedelta(seconds=3))
    await store.plan(order.user_id, "paid", "order", order.id, "1", now, due=now + timedelta(seconds=10))


def _settings(row: Row | None) -> Preferences:
    if not row:
        return Preferences()
    return Preferences(**{f.name: row[f.name] for f in fields(Preferences)})


@dataclass(slots=True)
class Notifications:
    uow_factory: UnitOfWorkFactory
    clock: Callable[[], datetime]
    job_queue: JobQueue
    capacity: CapacityControl
    enabled: bool
    per_second: int

    async def settings(self, telegram_id: int, changes: Row | None = None) -> dict[str, Any]:
        if not self.enabled:
            raise ConflictError("Customer notifications disabled")
        async with self.uow_factory() as uow:
            owner = await uow.users.get_user_by_contact("telegram_id", str(telegram_id))
            if not owner:
                raise NotFoundError("Customer not found")
            user_id = owner["user_id"]
            if changes:
                if "timezone" in changes:
                    try:
                        ZoneInfo(changes["timezone"])
                    except (ValueError, KeyError, TypeError) as exc:
                        raise ValidationError("Unknown time zone") from exc
                row = await uow.notifications.configure(user_id, changes, self.clock())
            else:
                row = await uow.notifications.preferences(user_id)
            return asdict(_settings(row))

    async def _schedule(self, uow: UnitOfWork, row: Row, now: datetime) -> None:
        user_id, store = row["user_id"], uow.notifications
        access = await uow.subscriptions.get_current_access_for_user(
            user_id, now, include_scheduled=True,
        ) if row["reminders"] else None
        target = access["access_until"] if access else None
        sid = access["subscription_id"] if access else None
        refresh = access["next_starts_at"] if access else None
        await store.rescheduled(user_id, sid, target, now=now, refresh_at=refresh)
        if not target or not sid:
            return
        version = target.isoformat()
        for days in (7, 3, 1, 0):
            when = target - timedelta(days=days)
            if days == 1 and now < target <= now + timedelta(days=1):
                # A short purchase has only one meaningful warning, never three catch-up messages.
                when = target - min(timedelta(hours=1), (target - now) / 2)
            if when <= now:
                continue
            kind = f"days{days}" if days else "expired"
            await store.plan(user_id, kind, "subscription", sid, version, now, due=when, target=target)

    async def dispatch(self, limit: int = 100) -> dict[str, int]:
        if not self.enabled:
            return {"queued": 0}
        now = self.clock()
        async with self.uow_factory() as uow:
            recovered = await uow.notifications.recover(now, limit)
            if self.capacity.notifications:
                await uow.notifications.bridge(now, limit)
        async with self.uow_factory() as uow:
            settings = await uow.notifications.reminders_due(now, min(limit, 25))
            for row in settings:
                await self._schedule(uow, row, now)
        async with self.uow_factory() as uow:
            ids = await uow.notifications.dispatch_due(now, min(limit, self.per_second * 5))
        hint = await recover_batch(self.job_queue, JobName.DELIVER_NOTIFICATION, ids)
        return {**hint, "uncertain": recovered, "refreshed": len(settings)}

    async def maintenance(
        self, uow: UnitOfWork, node_id: int, start: datetime, end: datetime, *, after: int = 0,
    ) -> int | None:
        """For the node maintenance command. The caller commits each page with its own progress."""
        now = self.clock()
        if not self.enabled or not now < start < end:
            return None
        users = await uow.notifications.on_node(node_id, now, after=after, limit=100)
        for user in users:
            version = start.isoformat() + "/" + end.isoformat()
            await uow.notifications.plan(user, "maintenance", "node", node_id, version, now, target=start)
        return users[-1] if len(users) == 100 else None

    async def _order(self, uow: UnitOfWork, row: Row, prefs: Preferences, now: datetime) -> Decision:
        oid, user_id, kind = row["object_id"], row["user_id"], row["kind"]
        orders = await uow.checks.for_owner(user_id, order_id=oid)
        if not orders:
            return None
        current = orders[0]
        refund = int(current["refunded_minor"])
        if kind == "refund":
            if str(refund) != row["event_version"] or refund > current["amount_minor"] or current["disputed"]:
                return None
            access = await uow.subscriptions.get_current_access_for_user(user_id, now)
            return render("refund", prefs, order_id=oid, amount_minor=refund, currency=current["currency"],
                          until=access["access_until"] if access else None)
        if (refund >= current["amount_minor"] or current["status"] != "paid" or current["disputed"]
                or current["is_paid"] is False or current["delivery"] in {"cancelled", "refund_requested"}):
            return None
        if current["plan_status"] in {"review", "scheduled"}:
            switch = current["switch_at"]
            if kind == "paid":
                if current["plan_status"] == "scheduled" and switch and switch > now:
                    return render("scheduled", prefs, order_id=oid, until=switch)
                return None
            return max(now + timedelta(minutes=5), switch) if switch else now + timedelta(minutes=5)

        period = await uow.subscriptions.get_period_by_payment_order_id(oid)
        if period and (not period.is_paid or period.expires_at <= now):
            return None
        if period and period.subscription_id:
            sid = period.subscription_id
            subscription = await uow.subscriptions.get_entity(sid)
            if not subscription or subscription.user_id != user_id or subscription.status != "active":
                return None
            until = await uow.subscriptions.access_until(sid, now)
            if period.starts_at > now and (not until or period.starts_at > until):
                return period.starts_at if kind == "ready" else None
            if until and until >= period.expires_at and current["ready"]:
                profile = await uow.vpn.get_active_entity_for_subscription(sid)
                state = await uow.expiry.get_state(profile.id) if profile and profile.id else None
                if state and state.status == ExpiryStatus.CONFIRMED and state.desired_expires_at == until:
                    # An even later extension superseded the old reminder before dispatch.
                    if kind == "paid" or until != period.expires_at:
                        return None
                    work = await uow.capacity.get(oid)
                    renewal = work["purchase_kind"] == "renewal" if work else period.starts_at > row["created_at"]
                    return render("renewed" if renewal else "ready", prefs, until=until)

        if kind == "paid":
            if refund or current["offered_at"] or now - row["created_at"] > timedelta(days=1):
                return None
            return render("paid", prefs, order_id=oid)
        if now - row["created_at"] > timedelta(days=2) and current["delivery"] not in {"paid_waiting", "issuing"}:
            return None
        return now + timedelta(seconds=30 if now - row["created_at"] < timedelta(minutes=5) else 300)

    async def _decide(self, uow: UnitOfWork, row: Row, prefs: Preferences, now: datetime, telegram: int) -> Decision:
        subject, ident, user = row["object_type"], row["object_id"], row["user_id"]
        if row["template"] != f"{row['kind']}.v1":
            return None
        if subject == "order":
            return await self._order(uow, row, prefs, now)
        if subject == "capacity":
            if not self.capacity.notifications:
                return now + timedelta(minutes=5)
            notice = await uow.notifications.capacity_notice(ident)
            if (not notice or notice["status"] != "waiting" or notice["user_id"] != user
                    or notice["kind"] != row["kind"]):
                return None
            decision = await self.capacity.notice_ready(uow, dict(notice, telegram_id=telegram), now)
            if decision == "waiting":
                return now + timedelta(minutes=1)
            if decision != "sending":
                return None
            return render(row["kind"], prefs, order_id=notice["payment_order_id"])
        if subject == "node":
            starts = row["target_at"]
            if starts <= now or not await uow.notifications.on_node(ident, now, user_id=user):
                return None
            node = await uow.nodes.get_node(ident)
            if node:
                return render("maintenance", prefs, location=node["display_name"], until=starts,
                              end=datetime.fromisoformat(row["event_version"].partition("/")[2]))
            return None
        target = row["target_at"]
        if not prefs.reminders or not target or reminder_kind(target, now) != row["kind"]:
            return None
        current = await uow.subscriptions.get_current_access_for_user(user, now)
        if row["kind"] == "expired":
            if current or now - target >= timedelta(days=1):
                return None
            sub = await uow.subscriptions.get_entity(ident)
            if not sub or sub.user_id != user or sub.status not in {"active", "ended"}:
                return None
            last = await uow.subscriptions.get_current_period_entity(ident, target - timedelta(microseconds=1))
            if not last or last.expires_at != target:
                return None
        elif not current or current["subscription_id"] != ident or current["access_until"] != target:
            return None
        return prefs.quiet_until(now) or render(row["kind"], prefs, until=target)

    async def deliver(self, delivery_id: int, send: Send) -> str:
        if not self.enabled:
            return "disabled"
        async with self.uow_factory() as uow:
            store = uow.notifications
            row = await store.lock(delivery_id)
            now = self.clock()
            if not row or row["status"] != "pending" or row["next_attempt_at"] > now:
                return "skipped"
            contact = await store.contact(row["user_id"])
            raw = str(contact["contact_value"]) if contact else ""
            if (not contact or contact["user_contact_id"] != row["contact_id"] or not raw.isascii()
                    or not raw.isdecimal() or len(raw) > 19 or not 0 < int(raw) < 2**63):
                await store.suppress(row, now, "recipient_changed")
                return "suppressed"
            recipient = int(raw)
            prefs = _settings(await store.preferences(row["user_id"]))
            try:
                decision = await self._decide(uow, row, prefs, now, recipient)
            except (ValueError, ZoneInfoNotFoundError, OverflowError):
                await store.suppress(row, now, "invalid_template")
                return "suppressed"
            if decision is None:
                await store.suppress(row, now, "superseded")
                return "suppressed"
            if isinstance(decision, datetime):
                await store.postpone(delivery_id, decision)
                return "waiting"
            token = await store.begin(row, self.clock(), prefs.language, self.per_second)
            if not token:
                return "throttled"
        # No open transaction during Telegram I/O. A cancellation leaves a fenced, ambiguous attempt.
        try:
            async with asyncio.timeout(15):
                result = await send(recipient, decision)
        except Exception:
            result = DeliveryResult("uncertain", "no_ack")
        now = self.clock()
        retry = None
        if result.outcome == "temporary" and row["attempts"] < 4:
            retry = now + timedelta(seconds=max(5 * 2 ** row["attempts"], result.retry_seconds))
        async with self.uow_factory() as uow:
            return await uow.notifications.finish(delivery_id, token, now, result.outcome, result.reason, retry)
