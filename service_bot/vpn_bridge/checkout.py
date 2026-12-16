"""Offer snapshot and durable order creation. Network I/O is outside all Family transactions."""

import base64
import hashlib
import json
import re
import secrets
from dataclasses import dataclass
from uuid import UUID

from lifecycle import sleep, tick
from storage import row

from . import interface, views
from .client import Client, Rejected, Unavailable, checkout_endpoint

TARIFFS = ("Выбрать тариф", "ui2:t")
FAILURES = {
    "offer_changed": "Условия изменились. Проверьте новое предложение и подтвердите заново.",
    "sales_paused": "Новые подключения приостановлены.",
    "capacity_unavailable": "Пока нет свободного места. Попробуйте позже.",
    "conflict": "Нужно сверить заказ. Не оплачивайте его повторно.",
    "not_found": "Этот тариф или сервер больше недоступен.",
}
INTENT = re.compile(r"ui2:(ok|recover):([A-Za-z0-9_-]{10})")


@dataclass(frozen=True)
class Quote:
    plan: dict
    place: dict
    transition: dict | None = None

    async def save(self, db, uid, *, training=True):
        plan, place = self.plan, self.place
        fields = [
            uid,
            plan["tariff_id"],
            place["server_id"],
            plan["tariff_name"].strip(),
            plan["price_minor"],
            plan["currency"].strip().upper(),
            plan["period_days"],
        ]
        # Contract of shop_bot.domain.services.offer, intentionally no cross-environment imports.
        data = json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode()
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()[:12]).decode("ascii")
        token = secrets.token_urlsafe(8)[:10]
        key = f"tg-ui2:{uid}:{plan['tariff_id']}:{token}"
        keys = (token, uid, plan["tariff_id"], place["server_id"], digest, key)
        if self.transition is not None:
            if training:
                raise Unavailable()
            # The paid pilot adds this column explicitly. Keep the 030 schema usable.
            available = await row(
                db,
                """SELECT attname FROM pg_attribute
                   WHERE attrelid='vpn_intents'::regclass AND attname='transition_id' AND NOT attisdropped
                     AND has_column_privilege(current_user, attrelid, attnum, 'INSERT')""",
            )
            if not available:
                return "Смена тарифа пока недоступна.", [views.CABINET, views.HELP, views.HOME]
            screen = interface.transition_quote(self.transition, token)
            await db.execute(
                """INSERT INTO vpn_intents(
                       intent_id,client,tariff_id,server_id,confirmed_offer,idempotency_key,transition_id
                   ) VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                (*keys, UUID(self.transition["transition_id"])),
            )
            return screen
        await db.execute(
            """INSERT INTO vpn_intents(intent_id,client,tariff_id,server_id,confirmed_offer,idempotency_key)
               VALUES (%s,%s,%s,%s,%s,%s)""",
            keys,
        )
        return interface.quote(plan, place, uid, token, training=training)


def rejection(code):
    return FAILURES.get(code, "Запись недоступна."), [TARIFFS, views.ORDERS, views.HELP, views.HOME]


async def offer(api, tariff=None, server=None):
    plans = [p for p in await api.get("tariffs") if p["is_enabled"]]
    if not tariff:
        if not plans:
            return rejection("sales_paused")
        return interface.tariffs(plans)
    plan = next((p for p in plans if p["tariff_id"] == tariff), None)
    if not plan:
        return rejection("offer_changed")
    options = await api.get(f"offers/{tariff}", **({"server_id": server} if server else {}))
    choices = [
        p
        for p in options["locations"]
        if (not p["transition"] or (api.endpoint.mode == "pilot" and server is None))
        and (server is None or p["server_id"] == server)
    ]
    if not choices:
        if options["paused"]:
            return rejection("sales_paused")
        if options["locations"] and not server:
            return "Для смены тарифа обратитесь в поддержку.", [
                views.HELP,
                views.CABINET,
                views.HOME,
            ]
        return rejection("capacity_unavailable")
    if len(choices) > 1 or choices[0]["transition"]:
        actions = []
        for place in choices:
            action = "quote" if place["transition"] else "loc"
            label = ("Переход · " if place["transition"] else "") + views.title(place["name"])
            actions.append((label, f"ui2:{action}:{tariff}:{place['server_id']}"))
        return "Выберите локацию", [*actions, TARIFFS, views.HOME]
    return Quote(plan, choices[0])


async def require_checkout(api):
    capability = await api.get("family/checkout")
    if capability.get("enabled") is not True:
        raise Unavailable()


async def transition_offer(api, tariff, server):
    if api.endpoint.mode != "pilot":
        return rejection("not_found")
    await require_checkout(api)
    offer = await api.post("transitions", tariff_id=tariff, server_id=server)
    if (
        offer.get("status") != "quoted"
        or offer.get("order_id") is not None
        or offer.get("tariff_id") != tariff
        or offer.get("server_id") != server
    ):
        raise Unavailable()
    offer = {**offer, "transition_id": str(UUID(offer["transition_id"]))}
    plan = {
        "tariff_id": tariff,
        "tariff_name": offer["new_name"],
        "price_minor": offer["amount_minor"],
        "currency": offer["currency"],
        "period_days": offer["days"],
    }
    return Quote(plan, {"server_id": server}, offer)


async def plan_choice(api, order, revision, choice):
    if api.endpoint.mode != "pilot" or choice not in ("ask", "agree", "refund"):
        return rejection("not_found")
    actions = [("Посмотреть заказ", f"ui2:check:{order}"), TARIFFS, views.HOME]
    if choice == "ask":
        return (
            f"Остановить переход по заказу №{order} и передать заявку на возврат? Текущий тариф сохранится.",
            [("Подтвердить заявку", f"ui2:pc:{order}:{revision}:refund"), *actions],
        )
    await require_checkout(api)
    result = await api.post(f"orders/{order}/transition", revision=revision, action=choice)
    message = {
        "scheduled": "Новая дата перехода подтверждена.",
        "refund_requested": "Переход остановлен. Сотрудник получил заявку на возврат.",
        "applied": "Переход начался. Проверьте доступ в заказе.",
        "retry": "Условия подтверждены. Ожидаем готовности сервера.",
    }.get(result["status"], "Условия изменились. Проверьте актуальную версию заказа.")
    return message, actions


async def confirm(db, uid, token):
    # The per-client users row has already been locked by save_profile.
    intent = await row(
        db, "SELECT state FROM vpn_intents WHERE client=%s AND intent_id=%s", uid, token
    )
    if not intent:
        return False
    if intent["state"] == "offered":
        other = await row(db, "SELECT 1 FROM vpn_intents WHERE client=%s AND state='queued'", uid)
        if other:
            return False
        await db.execute(
            """UPDATE vpn_intents SET state='queued',confirmed_at=clock_timestamp()
               WHERE client=%s AND intent_id=%s AND state='offered'""",
            (uid, token),
        )
    return True


async def claim(store, members, uid=None, token=None):
    async with store.transaction() as db:
        return await row(
            db,
            """WITH candidate AS (
                SELECT intent_id FROM vpn_intents WHERE state='queued' AND due<=clock_timestamp()
                    AND client=ANY(%s::bigint[]) AND (%s::text IS NULL OR intent_id=%s)
                ORDER BY due FOR UPDATE SKIP LOCKED LIMIT 1
            ) UPDATE vpn_intents i SET attempts=attempts+1,due=clock_timestamp()+interval '20 seconds'
            FROM candidate c WHERE i.intent_id=c.intent_id RETURNING i.*""",
            list(members) if uid is None else [uid],
            token,
            token,
        )


async def submit(api, job):
    transition = job.get("transition_id")
    if transition is not None and api.endpoint.mode != "pilot":
        raise Rejected("not_found")
    if not api.endpoint.training:
        await require_checkout(api)
    # A previous POST may have succeeded. Find it before checking any newer prices.
    if job["attempts"] > 1:
        previous = await api.post(
            "orders/lookup", intent_id=job["intent_id"], tariff_id=job["tariff_id"]
        )
        if previous["payment_order_id"] is not None:
            return previous["payment_order_id"]
    result = await api.post(
        "orders",
        tariff_id=job["tariff_id"],
        server_id=job["server_id"],
        confirmed_offer=job["confirmed_offer"],
        idempotency_key=job["idempotency_key"],
        name_or_nick=api.endpoint.label(job["client"]),
        **({"transition_id": str(transition)} if transition is not None else {}),
    )
    return result["payment_order_id"]


async def process(store, cfg, uid=None, token=None):
    endpoint = checkout_endpoint(cfg)
    if endpoint is None or (uid is not None and not endpoint.allows(uid)):
        return False
    job = await claim(store, endpoint.members, uid, token)
    if job is None:
        return False
    number = failure = None
    status = "queued"
    try:
        async with Client(endpoint, job["client"]) as api:
            value = await submit(api, job)
            if type(value) is not int or not 0 < value < 2**63:
                raise Unavailable()
            number, status = value, "linked"
    except Rejected as exc:
        if exc.code in FAILURES:
            status, failure = "rejected", exc.code
    except (Unavailable, KeyError, TypeError):
        pass
    # The attempts check fences out a late response from an expired claim.
    async with store.transaction() as db:
        await db.execute(
            """UPDATE vpn_intents SET state=%s, payment_order_id=%s, failure=%s,
                 due=clock_timestamp() + %s * interval '1 second'
               WHERE intent_id=%s AND attempts=%s AND state='queued'""",
            (
                status,
                number,
                failure,
                min(60, 2 ** min(job["attempts"], 6)),
                job["intent_id"],
                job["attempts"],
            ),
        )
    return True


async def worker(store, cfg):
    while checkout_endpoint(cfg) is not None and tick():
        if not await process(store, cfg):
            await sleep(1)


async def outcome(store, cfg, uid, token):
    endpoint = checkout_endpoint(cfg)
    if endpoint is None or not endpoint.allows(uid):
        return rejection("not_found")
    await process(store, cfg, uid, token)
    async with store.transaction() as db:
        job = await row(
            db, "SELECT * FROM vpn_intents WHERE client=%s AND intent_id=%s", uid, token
        )
    if not job or job["state"] == "offered":
        return rejection("not_found")
    if job["state"] == "rejected":
        if job["failure"] == "offer_changed":
            async with Client(endpoint, uid) as api:
                refresh = transition_offer if job.get("transition_id") else offer
                fresh = await refresh(api, job["tariff_id"], job["server_id"])
            if isinstance(fresh, Quote):
                return QuoteChanged(fresh.plan, fresh.place, fresh.transition)
        return rejection(job["failure"])
    if job["state"] == "linked":
        number = job["payment_order_id"]
        async with Client(endpoint, uid) as api:
            item = await api.post(f"orders/{number}/check", request_id=f"family-created-{number}")
            return interface.order(item, training=endpoint.training)
    return (
        "Проверяем, принят ли заказ.\n\nНе создавайте новый заказ, мы повторим запрос автоматически.",
        [("Проверить ещё раз", f"ui2:recover:{token}"), views.ORDERS, views.HELP, views.HOME],
    )


class QuoteChanged(Quote):
    async def save(self, db, uid, *, training=True):
        text, actions = await super().save(db, uid, training=training)
        return FAILURES["offer_changed"] + "\n\n" + text, actions
