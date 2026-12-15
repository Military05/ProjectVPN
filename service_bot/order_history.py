"""Current purchases and subscriptions in the customer menu."""

import orders
import payment_promises
import payment_views
import shop_views
from storage import queue, row, screen, select

SUMMARY = """SELECT o.id,o.state,o.service,o.created_at,o.blocks_purchase,o.expires_at,
        v.title,v.description,v.duration_months,v.price_minor,v.currency
    FROM order_access o
    LEFT JOIN order_tariffs ot ON ot.order_id=o.id
    LEFT JOIN tariff_versions v ON (v.tariff_id,v.version)=(ot.tariff_id,ot.version)"""


async def show(db, cfg, e):
    current = await orders.current(db, e.uid)
    await db.execute("DELETE FROM selection WHERE user_id=%s", (e.uid,))
    await screen(db, e, *shop_views.active_orders(cfg, current))


async def receipt(db, cfg, uid, oid):
    order = await row(
        db,
        f"""SELECT detail.*,p.paid_on,p.due_on,p.promised_on,
            c.id AS bill_id,c.version AS bill_version,c.remaining_minor,c.currency AS bill_currency,r.decision
        FROM ({SUMMARY} WHERE o.client=%s AND o.id=%s AND o.blocks_purchase) detail
        LEFT JOIN order_payments p ON p.order_id=detail.id
        LEFT JOIN customer_payments(%s::bigint,NULL,%s::bigint) c ON c.order_id=detail.id
        LEFT JOIN payment_requests r ON (r.bill_id,r.revision)=(c.id,c.version)""",
        uid,
        oid,
        uid,
        oid,
    )
    if not order:
        return "Заказ не найден. Откройте «Мои заказы»."
    await select(db, uid, order["service"], "order")
    schedule = None
    buttons = []
    if order["bill_id"] is not None:
        day = payment_promises.today(cfg)
        bill = dict(
            order,
            id=order["bill_id"],
            version=order["bill_version"],
            currency=order["bill_currency"],
        )
        schedule = payment_views.summary(bill, day)
        buttons = payment_views.options(bill, day)
    await queue(
        db,
        uid,
        *shop_views.receipt(cfg, order, schedule, buttons),
        cover=order["service"],
        order=oid,
    )
