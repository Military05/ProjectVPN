"""One employee decision per bill revision, recorded together with delivery."""

import payment_views
import people
from storage import queue, row

STALE = "Запрос уже рассмотрен или данные платежа изменились."


class PaymentDecision(str):
    """The staff card can be updated after the transaction commits."""


async def current(db, uid, bill_id, version):
    # Same lock as panel edits, finance operations and order cancellations.
    await db.execute(
        """SELECT pg_advisory_xact_lock(coalesce(order_id,-id))
           FROM customer_payments(%s::bigint,%s::bigint) WHERE version=%s""",
        (uid, bill_id, version),
    )
    return await row(
        db,
        """SELECT b.*,r.decision,s.decision AS installment,s.parts FROM customer_payments(%s::bigint,%s::bigint) b
        LEFT JOIN installment_status s ON s.bill_id=b.id
        LEFT JOIN payment_requests r ON (r.bill_id,r.revision)=(b.id,b.version)
        WHERE b.version=%s""",
        uid,
        bill_id,
        version,
    )


async def request(db, cfg, bill, day):
    service = bill["service"]
    client = await people.label(db, bill["user_id"])
    key = f"{bill['id']}:{bill['version']}"
    preview = await queue(
        db,
        cfg.group,
        f"Отсрочка · {client} · {cfg.names[service]}\n"
        f"{payment_views.summary(bill, day)}\n\nРазрешить клиенту выбрать дату оплаты?",
        [("Разрешить отсрочку", f"papprove:{key}"), ("Отказать", f"pdeny:{key}")],
        topic=cfg.topics[service],
        order=bill["order_id"],
        return_id=True,
    )
    await db.execute(
        "INSERT INTO payment_requests(bill_id,revision,preview) VALUES(%s,%s,%s)",
        (bill["id"], bill["version"], preview),
    )
    return payment_views.schedule(
        cfg.names, [dict(bill, decision="pending")], day, 0, False
    )


async def send_calendar(db, cfg, bill, day):
    view = payment_views.calendar_view(
        cfg.names[bill["service"]],
        dict(bill, decision="approved"),
        day,
        payment_views.first_day(bill, day),
    )
    return await queue(
        db, bill["user_id"], *view, cover="home", notify_client=True, return_id=True
    )


async def decide(db, cfg, event, source, day):
    # dispatch authenticates the staff member and anchors the actual delivered
    # message in this forum topic. Use the anchor, never a caller-supplied user.
    if event.uid not in cfg.agents or event.chat != cfg.group or event.private:
        return "Нет доступа"
    target = await row(
        db, "SELECT * FROM payment_request_targets WHERE preview=%s", source["id"]
    )
    if not target or cfg.topics[target["service"]] != event.topic:
        return STALE
    key = f"{target['id']}:{target['version']}"
    if event.action not in (f"papprove:{key}", f"pdeny:{key}"):
        return STALE
    uid = target["user_id"]
    bill = await current(db, uid, target["id"], target["version"])
    if not bill or bill["decision"] != "pending":
        return STALE
    approved = event.action.startswith("papprove:")
    if approved and payment_views.first_day(bill, day) is None:
        return STALE
    decision = "approved" if approved else "denied"
    updated = await db.execute(
        """UPDATE payment_requests SET decision=%s,decided_by=%s,decided_at=clock_timestamp()
           WHERE preview=%s AND decision='pending'""",
        (decision, event.uid, source["id"]),
    )
    if not updated.rowcount:
        return STALE
    if approved:
        await send_calendar(db, cfg, bill, day)
    else:
        view = payment_views.schedule(
            cfg.names, [dict(bill, decision=decision)], day, 0, False
        )
        await queue(db, uid, *view, cover="home", notify_client=True)
    return PaymentDecision("Отсрочка одобрена." if approved else "В отсрочке отказано.")


async def split(db, cfg, bill, day):
    service = bill["service"]
    client = await people.label(db, bill["user_id"])
    preview = await queue(
        db,
        cfg.group,
        f"Рассрочка · {client} · {cfg.names[service]}\n{payment_views.summary(bill, day)}\n\n"
        "Утвердите части в личном чате бота через /admin или в панели «Оплата 9-го».",
        topic=cfg.topics[service],
        order=bill["order_id"],
        return_id=True,
    )
    await db.execute(
        "INSERT INTO installment_requests(bill_id,revision,preview) VALUES(%s,%s,%s)",
        (bill["id"], bill["version"], preview),
    )
