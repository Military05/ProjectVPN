"""Private catalog and cart. Called inside dispatch's per-customer transaction."""

import hashlib
import re

import order_history
import orders
import shop_views
from storage import delivered_button, row, rows, screen, select
from vpn_bridge import routes as vpn

ACTIONS = {
    "catalog",
    "plan",
    "add",
    "remove",
    "cart",
    "checkout",
    "orders",
    "history",
    "receipt",
}
PAGE_SIZE = 6
PLAN = """SELECT id,service,version,title,description,duration_months,price_minor,currency
          FROM current_tariffs WHERE active"""
BAD_BUTTON = "Кнопка устарела. Откройте /menu."


async def show_existing(db, cfg, e, service):
    order = (await orders.current(db, e.uid)).get(service)
    if not order:
        return False
    await select(db, e.uid, service, "menu")
    await screen(db, e, *shop_views.blocked(cfg, order), service=service)
    return True


async def catalog(db, cfg, e, service, page=0, notice=None):
    uid = e.uid
    if service == "vpn" and vpn.enabled(cfg, uid):
        return vpn.Request(e)
    if service in shop_views.PREVIEWS:
        # A preview must not direct messages to a support thread.
        await db.execute("DELETE FROM selection WHERE user_id=%s", (uid,))
        return await screen(db, e, *shop_views.preview(service), cover=service)
    if await show_existing(db, cfg, e, service):
        return
    plans = await rows(
        db,
        PLAN + " AND service=%s ORDER BY duration_months,id LIMIT %s OFFSET %s",
        service,
        PAGE_SIZE + 1,
        page * PAGE_SIZE,
    )
    if page and not plans:
        return await catalog(db, cfg, e, service)
    await select(db, uid, service, "menu")
    text, buttons = shop_views.catalog(
        cfg.names[service], service, plans[:PAGE_SIZE], page, len(plans) > PAGE_SIZE
    )
    if notice:
        text = notice + "\n\n" + text
    await screen(db, e, text, buttons, service=service)


async def choose(db, cfg, e, tid, version, *, add):
    uid = e.uid
    plan = await row(db, PLAN + " AND id=%s AND version=%s", tid, version)
    if not plan:
        current = await row(db, "SELECT service FROM current_tariffs WHERE id=%s", tid)
        if current:
            return await catalog(
                db,
                cfg,
                e,
                current["service"],
                notice="Тариф изменился или больше недоступен. Проверьте условия.",
            )
        return BAD_BUTTON
    service = plan["service"]
    if service in shop_views.PREVIEWS or (service == "vpn" and vpn.enabled(cfg, uid)):
        return await catalog(db, cfg, e, service)
    if await show_existing(db, cfg, e, service):
        return
    existing = await row(
        db,
        """SELECT c.id,c.tariff_id,c.version FROM cart_items c
           JOIN current_tariffs t ON t.id=c.tariff_id WHERE c.client=%s AND t.service=%s""",
        uid,
        service,
    )
    same = existing and (existing["tariff_id"], existing["version"]) == (tid, version)
    if not add:
        await select(db, uid, service, "menu")
        return await screen(
            db,
            e,
            *shop_views.detail(
                cfg.names[service],
                plan,
                bool(existing and not same),
            ),
            service=service,
        )
    if not same:
        if existing:
            await db.execute(
                "DELETE FROM cart_items WHERE client=%s AND id=%s",
                (uid, existing["id"]),
            )
        await db.execute(
            "INSERT INTO cart_items(client,tariff_id,version) VALUES(%s,%s,%s)",
            (uid, tid, version),
        )
    return await show_cart(db, cfg, e)


async def contents(db, uid):
    return await rows(
        db,
        """SELECT c.id AS line_id,c.tariff_id,c.version,t.service,
            v.title,v.duration_months,v.price_minor,v.currency,
            t.active AND t.version=c.version AS available,
            (SELECT a.id FROM order_access a WHERE a.client=c.client
             AND a.service=t.service AND a.blocks_purchase ORDER BY a.id DESC LIMIT 1) AS blocked_id
        FROM cart_items c
        JOIN tariff_versions v ON (v.tariff_id,v.version)=(c.tariff_id,c.version)
        JOIN current_tariffs t ON t.id=c.tariff_id
        WHERE c.client=%s ORDER BY c.tariff_id""",
        uid,
    )


def confirmation(uid, items, *, integrated=False):
    """A changed line invalidates the whole review, including old keyboards."""
    if not items or any(
        item["service"] in shop_views.PREVIEWS
        or (integrated and item["service"] == "vpn")
        or not item["available"]
        or item["blocked_id"]
        for item in items
    ):
        return None
    ids = ",".join(str(item["line_id"]) for item in items)
    token = hashlib.blake2s(f"{uid}:{ids}".encode(), digest_size=16).hexdigest()
    return f"checkout:{token}"


async def show_cart(db, cfg, e, note=None):
    await db.execute("DELETE FROM selection WHERE user_id=%s", (e.uid,))
    items = await contents(db, e.uid)
    confirm = confirmation(e.uid, items, integrated=vpn.enabled(cfg, e.uid))
    await screen(db, e, *shop_views.cart(cfg.names, items, confirm, note))


async def checkout(db, cfg, e, action):
    uid = e.uid
    # save_profile holds the customer's row. Lock tariffs in stable order
    # before checking that every service in the reviewed cart is still available.
    plans = await rows(
        db, "SELECT tariff_id FROM cart_items WHERE client=%s ORDER BY tariff_id", uid
    )
    for plan in plans:
        await db.execute(
            "SELECT pg_advisory_xact_lock_shared(7419,%s::integer)",
            (plan["tariff_id"],),
        )
    items = await contents(db, uid)
    if confirmation(uid, items, integrated=vpn.enabled(cfg, uid)) != action:
        return await show_cart(db, cfg, e, "Корзина изменилась. Проверьте свой выбор.")
    try:
        async with db.transaction():
            purchases = []
            for item in items:
                oid = await orders.request(db, cfg, uid, item, grouped=len(items) > 1)
                purchases.append((item, oid))
            if len(items) > 1:
                await orders.grouped_receipt(db, cfg, uid, purchases)
            await db.execute("DELETE FROM cart_items WHERE client=%s", (uid,))
    except orders.AlreadyRequested:
        return await show_cart(db, cfg, e, "Статус заказа изменился. Проверьте выбор.")
    if len(items) == 1:
        await select(db, uid, items[0]["service"], "order")
    else:
        # A plain reply cannot unambiguously identify one of several services.
        await db.execute("DELETE FROM selection WHERE user_id=%s", (uid,))


async def handle(db, cfg, e):
    action, uid = e.action, e.uid
    command = action.partition(":")[0]
    if command in {"add", "remove", "checkout"} and not await delivered_button(db, e):
        return BAD_BUTTON
    if action == "cart":
        return await show_cart(db, cfg, e)
    if action in ("orders", "history"):  # old menu buttons also open active orders only
        return await order_history.show(db, cfg, e)
    if match := re.fullmatch(r"catalog:(claude|chatgpt|vpn):([0-9]{1,7})", action):
        return await catalog(db, cfg, e, match[1], int(match[2]))
    if match := re.fullmatch(r"(plan|add):([1-9][0-9]{0,9}):([1-9][0-9]{0,9})", action):
        tid, version = int(match[2]), int(match[3])
        if max(tid, version) < 2**31:
            return await choose(db, cfg, e, tid, version, add=command == "add")
    if match := re.fullmatch(r"(receipt|remove):([1-9][0-9]{0,18})", action):
        item = int(match[2])
        if item >= 2**63:
            return BAD_BUTTON
        if command == "receipt":
            return await order_history.receipt(db, cfg, uid, item)
        await db.execute(
            "DELETE FROM cart_items WHERE client=%s AND id=%s", (uid, item)
        )
        return await show_cart(db, cfg, e)
    if re.fullmatch(r"checkout:[a-f0-9]{32}", action):
        return await checkout(db, cfg, e, action)
    return BAD_BUTTON
