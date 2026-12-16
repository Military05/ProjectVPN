"""Family owns the conversation. ProjectVPN receives only a number and a progress state."""

import re
from dataclasses import dataclass

import support
from lifecycle import sleep, tick
from storage import row, select

from . import devices, views
from .client import Client, Rejected, Unavailable, checkout_endpoint, enabled, endpoint_for

PRIVATE = re.compile(
    r"(?i)(?:[a-z][a-z0-9+.-]*://|[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}"
    r"|\b[0-9]{6,12}:[\w-]{25,}|\b[a-zA-Z0-9_-]{32,}\b|(?:token|secret|password)\s*[=:])"
)


async def contact(db, cfg, uid, code):
    """Send only an explicitly confirmed template into Family's existing support thread."""
    endpoint = endpoint_for(cfg, uid)
    if endpoint is None:
        return "Откройте /menu"
    text = devices.description(code, endpoint.mode == "private")
    if not text:
        return "Выберите тему заново."
    ticket = await support.ensure_ticket(db, uid, "vpn")
    tid = ticket["id"]
    await select(db, uid, "vpn", "support")
    # ensure_ticket holds the row lock. Reopening the same unanswered
    # template should return the conversation, without a second staff card.
    previous = await row(
        db,
        "SELECT body,from_staff FROM messages WHERE ticket=%s ORDER BY id DESC LIMIT 1",
        tid,
    )
    if not previous or previous["from_staff"] or previous["body"] != text:
        await support.record(db, ticket, uid, text)
        await support.card(db, cfg, ticket, text)
    await support.notify(
        db,
        cfg,
        ticket,
        f"Заявка №{tid}\n{text}\n\nОпишите, что произошло, в этом чате. {devices.WARNING}",
    )


@dataclass(frozen=True)
class Link:
    number: int
    state: str
    issuance: str | None

    @classmethod
    async def verify(cls, api, number, request_id):
        order = await api.post(f"orders/{number}/check", request_id=request_id)
        if order["payment_order_id"] != number:
            raise Rejected("not_found")
        return cls(number, order["state"], order["issuance"])

    async def attach(self, db, cfg, uid):
        ticket = await support.ensure_ticket(db, uid, "vpn")
        tid = ticket["id"]
        inserted = await db.execute(
            """INSERT INTO vpn_ticket_orders(ticket,payment_order_id) VALUES (%s,%s)
            ON CONFLICT DO NOTHING""",
            (tid, self.number),
        )
        await select(db, uid, "vpn", "support")
        if inserted.rowcount:
            description = f"Заявка №{tid} · Заказ VPN №{self.number} · {views.STATES[self.state]}"
            if self.issuance:
                description += " · " + views.ISSUANCE[self.issuance]
            await support.record(db, ticket, uid, description)
            await support.card(db, cfg, ticket, description)
        await support.notify(
            db,
            cfg,
            ticket,
            f"Обращение №{tid} · Заказ VPN №{self.number}\n\nНапишите вопрос или пришлите фото. "
            "Ответ появится здесь. Не присылайте QR, ключи и данные карты.",
            [views.ORDERS, ("Закрыть заявку", f"close:{tid}"), views.HOME],
        )


async def advance(db, cfg, ticket, state):
    if ticket["service"] == "vpn" and enabled(cfg, ticket["client"]):
        await db.execute(
            """UPDATE vpn_ticket_orders SET desired=%s, due=clock_timestamp(), attempts=0
               WHERE ticket=%s AND desired<>%s AND desired<>'closed'""",
            (state, ticket["id"], state),
        )


async def sync_one(store, cfg):
    endpoint = checkout_endpoint(cfg)
    if endpoint is None:
        return False
    async with store.transaction() as db:
        item = await row(
            db,
            """WITH target AS (
            SELECT v.ticket,v.payment_order_id,t.client FROM vpn_ticket_orders v
            JOIN tickets t ON t.id=v.ticket WHERE t.service='vpn' AND t.client=ANY(%s::bigint[])
            AND v.desired IS DISTINCT FROM v.synced AND v.due<=clock_timestamp()
            ORDER BY v.due FOR UPDATE OF v SKIP LOCKED LIMIT 1
        ) UPDATE vpn_ticket_orders v SET due=clock_timestamp()+interval '20 seconds',attempts=attempts+1
        FROM target t WHERE (v.ticket,v.payment_order_id)=(t.ticket,t.payment_order_id)
        RETURNING v.*,t.client""",
            list(endpoint.members),
        )
    if not item:
        return False
    number, tid, state = item["payment_order_id"], item["ticket"], item["desired"]
    try:
        async with Client(endpoint, item["client"]) as api:
            response = await api.post(
                f"orders/{number}/support",
                request_id=f"family-{tid}-{number}-{state}",
                family_ticket_id=tid,
                family_state=state,
            )
            if response["status"] not in ("opened", "answered", "closed"):
                raise Unavailable()
    except (Unavailable, Rejected, KeyError, TypeError):
        return True
    async with store.transaction() as db:
        await db.execute(
            """UPDATE vpn_ticket_orders SET synced=%s WHERE ticket=%s AND payment_order_id=%s
               AND desired=%s AND attempts=%s""",
            (state, tid, number, state, item["attempts"]),
        )
    return True


async def worker(store, cfg):
    while checkout_endpoint(cfg) is not None and tick():
        if not await sync_one(store, cfg):
            await sleep(0.8)
