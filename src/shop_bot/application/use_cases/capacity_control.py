"""Sales controls, paid queues and one-shot customer notifications."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from shop_bot.application.use_cases.capacity import Capacity
from shop_bot.application.use_cases.sync_vpn_expiry import ExpiryPolicy, notify_expiry
from shop_bot.core.exceptions import ConflictError, NotFoundError
from shop_bot.domain.audit import AuditAggregateType, AuditEventName
from shop_bot.domain.repositories.interfaces import UnitOfWork

Row = Mapping[str, Any]
Sender = Callable[[int, str, int | None], Awaitable[None]]


def _pools(rows: list[Row]) -> dict[int, list[Row]]:
    grouped = defaultdict(list)
    for row in rows:
        grouped[row["pool_id"]].append(row)
    return grouped


def _age(now: datetime, since: datetime | None) -> int | None:
    return max(0, int((now - since).total_seconds())) if since else None


@dataclass(slots=True)
class CapacityControl:
    capacity: Capacity
    expiry_policy: ExpiryPolicy
    notifications: bool

    async def pilot_status(self) -> dict[str, Any]:
        async with self.capacity.uow_factory() as uow:
            return await uow.audit.pilot()

    async def pilot_action(
        self, *, action: str, revision: int, operator: str, cause: str | None, reference: str | None,
    ) -> dict[str, Any]:
        async with self.capacity.uow_factory() as uow:
            current = await uow.audit.pilot(update=True)
            if revision != current["revision"]:
                raise ConflictError("Refresh the incident before acting")
            if action == "stop" and cause:
                state = {"cause": cause, "reported_by": operator}
            elif action == "acknowledge" and current["action"] == "stop" and reference:
                state = {"cause": current["cause"], "reported_by": current["reported_by"],
                         "acknowledged_by": operator, "containment": reference}
            elif action == "resume" and current["action"] == "acknowledge" and reference:
                if self.capacity.policy.sales_paused:
                    raise ConflictError("Deployment pause is still set")
                state = {key: current[key] for key in ("cause", "reported_by", "acknowledged_by", "containment")}
                state.update(verified_by=operator, evidence=reference)
            else:
                raise ConflictError("Incident response or verification required")
            state.update(action=action, previous_revision=revision)
            new_revision = await uow.audit.append(
                event_name=AuditEventName.PILOT_SALES, aggregate_type=AuditAggregateType.PILOT,
                aggregate_id=1, created_at=self.capacity.clock(), payload=state,
            )
        return {"paused": action != "resume", "revision": new_revision, "action": action}

    async def overview(self) -> dict[str, Any]:
        now, policy = self.capacity.clock(), self.capacity.policy
        async with self.capacity.uow_factory() as uow:
            incident = await uow.audit.pilot()
            inventory = await uow.capacity.inventory(now)
            counts = {(r["pool_id"], r["server_id"]): r for r in await uow.capacity.location_counts(now)}
            waiting = await uow.capacity.deliveries()
            pools, locations = [], []
            for key, rows in _pools(inventory).items():
                row = next((r for r in rows if r["enabled"]), rows[0])
                candidate, state = policy.evaluate(row, now)
                seats = max(0, (candidate.max_clients or 0) - candidate.effective_clients)
                name = row["node_name"] or ("Прямая панель" if not key else f"Узел №{key}")
                pools.append({
                    "pool_id": key, "name": name, "state": state, "enabled": row["sales_enabled"],
                    "capacity": candidate.max_clients, "occupied": candidate.effective_clients - candidate.held_clients,
                    "free": seats if state == "open" else 0, "held": candidate.held_clients,
                    "waiting": row["waiting"], "oldest": _age(now, row["oldest"]), "reason": row["reason"],
                    "checked_at": candidate.last_checked_at, "available_since": row["available_since"],
                })
                for place in sorted({item["server_id"] for item in rows}):
                    aliases = [item for item in rows if item["server_id"] == place]
                    endpoint = next((r for r in aliases if r["enabled"]), aliases[0])
                    _, place_state = policy.evaluate(endpoint, now)
                    if place_state == "open" and await uow.capacity.earlier_waiter(
                        order_id=0, server_id=place, now=now,
                    ):
                        place_state = "queue"
                    taken = counts.get((key, place), {})
                    locations.append({
                        "server_id": place, "name": endpoint["server_name"], "pool": name, "pool_id": key,
                        "state": place_state, "free": seats if place_state == "open" else 0,
                        "held": taken.get("held", 0), "waiting": taken.get("waiting", 0),
                        "oldest": _age(now, taken.get("oldest")),
                    })
        return {
            "enabled": policy.enabled, "notifications": self.notifications, "as_of": now,
            "sales_paused": policy.sales_paused or incident["paused"], "pilot": incident,
            "pools": pools, "locations": locations, "reopen_seconds": policy.reopen_seconds,
            "orders": [{"id": r["payment_order_id"], "age": _age(now, r["waiting_since"]), "status": r["status"],
                        "choice": r["choice"], "alerted": bool(r["alerted_at"]), "offered": bool(r["offered_at"]),
                        "server_id": r["requested_server_id"]} for r in waiting],
        }

    async def set_sales(self, pool_id: int, *, enabled: bool, operator: str, reason: str) -> dict[str, Any]:
        if not self.capacity.policy.enabled:
            raise ConflictError("Capacity control is disabled")
        async with self.capacity.uow_factory() as uow:
            await uow.capacity.lock_pools((pool_id,))
            now = self.capacity.clock()
            rows = [r for r in await uow.capacity.inventory(now) if r["pool_id"] == pool_id]
            if not rows:
                raise NotFoundError("Unknown capacity pool")
            if rows[0]["sales_enabled"] != enabled:
                available = enabled and any(
                    self.capacity.policy.evaluate(row, now, paid=True)[1] == "open" for row in rows
                )
                await uow.capacity.gate(
                    pool_id, now=now, enabled=enabled, reason=reason, operator=operator,
                    blocked_at=now, available_since=now if available else None,
                )
                await uow.audit.append(
                    event_name=AuditEventName.CAPACITY_SALES, aggregate_type=AuditAggregateType.CAPACITY_POOL,
                    aggregate_id=pool_id, created_at=now,
                    payload={"operator": operator, "enabled": enabled, "reason": reason},
                )
        return {"pool_id": pool_id, "enabled": enabled}

    async def refresh_sales(self) -> int:
        policy = self.capacity.policy
        if not policy.enabled:
            return 0
        changed = 0
        async with self.capacity.uow_factory() as uow:
            now, rows = await self.capacity.stock(uow)
            for key, endpoints in _pools(rows).items():
                row = endpoints[0]
                if not row["sales_enabled"]:
                    continue
                blocked, since = row["blocked_at"], row["available_since"]
                healthy = any(policy.evaluate(r, now, paid=True)[1] == "open" for r in endpoints)
                if not healthy:
                    if blocked and not since:
                        continue
                    await uow.capacity.gate(key, now=now, blocked_at=blocked or now, available_since=None)
                elif blocked and not since:
                    await uow.capacity.gate(key, now=now, available_since=now)
                elif (blocked and since and now >= since + timedelta(seconds=policy.reopen_seconds)
                      and (key == 0 or row["last_checked_at"] >= since)):
                    await uow.capacity.gate(key, now=now, blocked_at=None, available_since=None)
                else:
                    continue
                changed += 1
        return changed

    async def delays(self) -> int:
        async with self.capacity.uow_factory() as uow:
            now = self.capacity.clock()
            work = await uow.capacity.deliveries(due=now)
            for row in work:
                oid = row["payment_order_id"]
                changes = {}
                if row["alerted_at"] is None:
                    case = await uow.finance.report(
                        key=f"delivery:{oid}", kind="delivery_delay", provider=row["provider"],
                        now=now, order_id=oid, details={"paid_at": row["paid_at"].isoformat()},
                    )
                    await uow.finance.amend(case, due_at=now)
                    changes["alerted_at"] = now
                if row["offered_at"] is None and row["waiting_since"] <= now - timedelta(minutes=30):
                    changes["offered_at"] = now
                    if self.notifications:
                        await uow.capacity.notice(
                            key=f"delay:{oid}", kind="delay", now=now, user_id=row["user_id"],
                            tariff_id=row["tariff_id"], payment_order_id=oid,
                        )
                await uow.capacity.amend(oid, now=now, **changes)
            if work:
                for alert in await uow.finance.alert(now):
                    await uow.audit.append(
                        event_name=AuditEventName.FINANCE_DUTY_ALERT, aggregate_type=AuditAggregateType.PAYMENT_CASE,
                        aggregate_id=alert["payment_case_id"], created_at=now,
                        payload={"assignee": alert["assignee"], "action": "alert"},
                    )
        return len(work)

    async def choose(self, *, telegram_id: int, order_id: int, choice: str) -> dict[str, str]:
        async with self.capacity.uow_factory() as uow:
            owner = await uow.users.get_user_by_contact("telegram_id", str(telegram_id))
            order = await uow.payments.get_order_entity(order_id, for_update=True) if owner else None
            if not owner or not order or order.user_id != owner["user_id"]:
                raise NotFoundError("Order not found")
            ref = await uow.capacity.get(order_id)
            if ref and ref["subscription_id"]:
                await uow.subscriptions.get_entity(ref["subscription_id"], for_update=True)
            row = await uow.capacity.get(order_id, lock=True)
            now = self.capacity.clock()
            if not row or order.status != "paid" or not row["offered_at"] or choice not in ("wait", "refund"):
                raise ConflictError("Delivery choice is unavailable")
            if choice == row["choice"]:
                return {"choice": choice}
            if row["status"] not in ("paid_waiting", "issuing"):
                raise ConflictError("Delivery already changed")
            if choice == "refund":
                await uow.capacity.release(order_id, now=now)
                await uow.finance.resolve(f"delivery:{order_id}", now=now, reason="refund_requested")
                case = await uow.finance.report(
                    key=f"delivery_refund:{order_id}", kind="delivery_refund", provider=order.provider,
                    now=now, order_id=order_id, details={"reason": "customer_requested"},
                )
                await uow.finance.amend(case, due_at=now)
            await uow.capacity.amend(
                order_id, now=now, choice=choice, status="refund_requested" if choice == "refund" else row["status"],
            )
            await uow.audit.append(
                event_name=AuditEventName.DELIVERY_CHOICE, aggregate_type=AuditAggregateType.PAYMENT_ORDER,
                aggregate_id=order_id, created_at=now, payload={"choice": choice},
            )
        return {"choice": choice}

    async def subscribe(self, *, telegram_id: int, tariff_id: int, server_id: int | None) -> dict[str, bool]:
        if not self.notifications or not self.capacity.policy.enabled:
            raise ConflictError("Seat notifications unavailable")
        async with self.capacity.uow_factory() as uow:
            user = await uow.users.get_user_by_contact("telegram_id", str(telegram_id))
            tariff = await uow.admin.get_tariff_entity(tariff_id)
            now = self.capacity.clock()
            if not user or not tariff or not tariff.is_enabled:
                raise NotFoundError("Customer or tariff not found")
            if server_id and not await uow.capacity.inventory(now, server_id=server_id):
                raise NotFoundError("Location not found")
            await uow.capacity.notice(
                key=f"seat:{user['user_id']}:{tariff_id}:{server_id or 0}", now=now, kind="seat",
                user_id=user["user_id"], tariff_id=tariff_id, server_id=server_id,
            )
        return {"subscribed": True}

    async def notice_ready(self, uow: UnitOfWork, row: Row, now: datetime) -> str:
        if not str(row["telegram_id"] or "").isdecimal():
            return "suppressed"
        if row["kind"] == "seat":
            if self.capacity.policy.sales_paused:
                return "waiting"
            tariff = await uow.admin.get_tariff_entity(row["tariff_id"])
            if not tariff or not tariff.is_enabled or not self.capacity.policy.enabled:
                return "suppressed"
            _, endpoint = await self.capacity.select(
                uow, server_id=row["server_id"] or 0, order_id=0, paid=False,
            )
            return "sending" if endpoint else "waiting"
        order = await uow.payments.get_order_entity(row["payment_order_id"])
        work = await uow.capacity.get(row["payment_order_id"])
        if not work or not order or order.user_id != row["user_id"] or order.status != "paid":
            return "suppressed"
        if row["kind"] == "plan":
            plan = await uow.capacity.plan_for_order(row["payment_order_id"])
            if (plan and plan["status"] == "review"
                    and row["request_key"] == f"plan:{order.id}:{plan['revision']}"):
                return "sending"
        if row["kind"] == "delay" and work["status"] in ("issuing", "paid_waiting") and not work["choice"]:
            return "sending"
        return "suppressed"

    async def send_notices(self, sender: Sender, limit: int = 50) -> dict[str, int]:
        counts = {"sent": 0, "uncertain": 0}
        if not self.notifications:
            return counts
        for _ in range(limit):
            async with self.capacity.uow_factory() as uow:
                now = self.capacity.clock()
                row = await uow.capacity.next_notice(now)
                if row is None:
                    break
                state = await self.notice_ready(uow, row, now)
                await uow.capacity.amend_notice(
                    row["notice_id"], status=state, check_after=now + timedelta(minutes=1),
                    claimed_at=now if state == "sending" else None,
                )
                if state != "sending":
                    continue
            # A timeout may happen after delivery. Never automatically repeat an ambiguous send.
            try:
                await sender(int(row["telegram_id"]), row["kind"], row["payment_order_id"])
            except Exception:
                result = "uncertain"
            else:
                result = "sent"
            async with self.capacity.uow_factory() as uow:
                await uow.capacity.amend_notice(
                    row["notice_id"], status=result, sent_at=self.capacity.clock() if result == "sent" else None,
                )
            counts[result] += 1
        return counts

    async def compensate(
        self, *, incident_id: UUID, payment_order_id: int, lost_from: datetime, lost_until: datetime,
        operator: str, reason: str,
    ) -> dict[str, Any]:
        async with self.capacity.uow_factory() as uow:
            order = await uow.payments.get_order_entity(payment_order_id, for_update=True)
            previous = await uow.capacity.incident(incident_id)
            if previous:
                if (previous["payment_order_id"], previous["lost_from"], previous["lost_until"]) != (
                    payment_order_id, lost_from, lost_until,
                ):
                    raise ConflictError("Incident already used for a different loss")
                return {"incident_id": incident_id, "extended_until": previous["extended_until"], "duplicate": True}
            if not order or order.status != "paid" or await uow.capacity.get(payment_order_id):
                raise ConflictError("Only a settled legacy order is eligible")
            if await uow.payments.sum_provider_transactions(
                payment_order_id=payment_order_id, provider=order.provider,
                transaction_type="refund_succeeded", transaction_status="succeeded",
            ):
                raise ConflictError("Review refunds before compensating a period")
            sub = await uow.subscriptions.get_active_entity_for_user(order.user_id, for_update=True)
            period = await uow.subscriptions.get_period_by_payment_order_id(payment_order_id, for_update=True)
            now = self.capacity.clock()
            if (not period or not period.id or not sub or not sub.id or period.subscription_id != sub.id
                    or not period.contains(now) or not period.starts_at <= lost_from < lost_until <= now):
                raise ConflictError("Loss must be within the original active paid period")
            evidence = await uow.capacity.loss_evidence(sub.id, period.id, lost_from, lost_until)
            profile = await uow.vpn.get_active_entity_for_subscription(sub.id)
            if (not profile or not evidence["first_activation"] or lost_until > evidence["first_activation"]
                    or evidence["first_activation"] > now or evidence["profiles"] != 1
                    or evidence["duplicate"] or evidence["other_period"]):
                raise ConflictError("Insufficient evidence or an overlapping compensation")
            end = period.expires_at + (lost_until - lost_from)
            await uow.capacity.compensate(
                incident_id=incident_id, period_id=period.id, payment_order_id=payment_order_id,
                lost_from=lost_from, lost_until=lost_until, previous_end=period.expires_at, extended_until=end,
                operator=operator, reason=reason, created_at=now,
            )
            task = await self.expiry_policy.plan_subscription(uow, sub.id, event_key=f"incident:{incident_id}", now=now)
            await uow.audit.append(
                event_name=AuditEventName.CAPACITY_COMPENSATED, aggregate_type=AuditAggregateType.PAYMENT_ORDER,
                aggregate_id=payment_order_id, created_at=now,
                payload={"incident_id": str(incident_id), "operator": operator, "extended_until": end.isoformat()},
            )
        await notify_expiry(self.capacity.job_queue, task)
        return {"incident_id": incident_id, "extended_until": end, "duplicate": False}

    async def run_due(self) -> dict[str, int]:
        return {**await self.capacity.run_due(), "gates": await self.refresh_sales(), "delayed": await self.delays()}
