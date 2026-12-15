"""Exercise the Telegram storefront through delivered messages in a fresh schema."""

import pytest

from storage import row, rows
from telegram_input import handle
from test_bot import cfg, event, value
from test_private_storefront import action, choices, tap

pytest_plugins = ("test_private_storefront",)
pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("full_catalog")]


async def tariff(db, service, months=1):
    return await row(
        db,
        "SELECT * FROM current_tariffs WHERE service=%s AND duration_months=%s",
        service,
        months,
    )


async def revise(db, plan, *, price, active=True, title="Базовый"):
    await db.execute(
        """INSERT INTO admins(username,password_hash) VALUES ('editor','unused')
        ON CONFLICT (username) DO NOTHING"""
    )
    await db.execute(
        """INSERT INTO tariff_versions(tariff_id,version,title,description,duration_months,
            price_minor,currency,active,admin_id)
        SELECT id,version+1,%s,description,duration_months,%s,currency,%s,
            (SELECT id FROM admins WHERE username='editor')
        FROM current_tariffs WHERE id=%s""",
        (title, price, active, plan["id"]),
    )


async def cart_rows(db):
    return await rows(
        db,
        """SELECT c.id,c.client,c.tariff_id,c.version,t.service
        FROM cart_items c JOIN tariffs t ON t.id=c.tariff_id ORDER BY c.id""",
    )


async def add(shop, uid, service, months=1):
    (section,) = await shop.act(uid, text=f"/start buy_{service}")
    plan = await tariff(shop.db, service, months)
    key = f"{plan['id']}:{plan['version']}"
    card = await tap(shop, uid, section, f"plan:{key}")
    return await tap(shop, uid, card, f"add:{key}")


def checkout(card):
    (data,) = choices(card, "checkout")
    assert data.removeprefix("checkout:") and len(data.encode()) <= 64
    return data


async def active_orders(shop, uid):
    (home,) = await shop.act(uid, text="/menu")
    return await tap(shop, uid, home, "orders")


async def test_catalogue_and_deep_links_show_only_the_selected_service(shop):
    entries = await rows(shop.db, "SELECT * FROM current_tariffs")
    assert sorted((t["service"], t["duration_months"]) for t in entries) == [
        ("chatgpt", 1),
        ("claude", 1),
        ("vpn", 1),
        ("vpn", 3),
        ("vpn", 12),
    ]
    assert all(t["active"] and t["price_minor"] is None for t in entries)
    (home,) = await shop.act(7, text="/start")
    for service in cfg.names:
        section = await tap(shop, 7, home, f"menu:{service}")
        (linked,) = await shop.act(7, text=f"/start buy_{service}")
        expected = {
            f"plan:{t['id']}:{t['version']}" for t in entries if t["service"] == service
        }
        for card in (section, linked):
            assert set(choices(card, "plan")) == expected
            assert action(card, f"support:{service}")
            assert action(card, "cart")
            assert action(card, "home")
        home = await tap(shop, 7, section, "home")
    empty = await tap(shop, 7, home, "cart")
    assert not choices(empty, "checkout")
    (orders,) = await shop.act(7, text="/orders")
    assert not choices(orders, "receipt")
    for table in ("cart_items", "orders", "bills"):
        assert await value(shop.db, f"SELECT count(*) FROM {table}") == 0


def assert_no_order_number(card):
    assert "№" not in card.text
    assert all("№" not in button.text for button in card.buttons)


async def test_one_cart_item_per_service_and_repeated_clicks(shop):
    first = await add(shop, 7, "vpn", 1)
    await add(shop, 7, "claude")
    annual = await add(shop, 7, "vpn", 12)
    cart = await add(shop, 7, "chatgpt")
    items = await cart_rows(shop.db)
    assert sorted(i["service"] for i in items) == sorted(cfg.names)
    plan = await tariff(shop.db, "vpn", 12)
    assert [i["tariff_id"] for i in items if i["service"] == "vpn"] == [plan["id"]]
    assert set(choices(cart, "remove")) == {f"remove:{i['id']}" for i in items}
    for previous in (first, annual):
        await shop.act(7, ref=previous.message_id, action=checkout(previous))
        assert await cart_rows(shop.db) == items
        assert not await value(shop.db, "SELECT count(*) FROM orders")

    home = await tap(shop, 7, cart, "home")
    cart = await tap(shop, 7, home, "cart")
    data = checkout(cart)
    update = event(1000, 7, action=data, ref=cart.message_id)
    await handle(shop.store, cfg, update)
    await handle(shop.store, cfg, update)
    delivered = await shop.flush()
    assert len(delivered) == 4
    (client,) = [m for m in delivered if m.destination == 7]
    assert_no_order_number(client)
    assert not await cart_rows(shop.db)
    for item in items:
        service = item["service"]
        order = await row(
            shop.db,
            """SELECT o.id,t.tariff_id,t.version FROM orders o
            JOIN order_tariffs t ON t.order_id=o.id
            WHERE o.client=7 AND o.service=%s AND o.state='requested'""",
            service,
        )
        assert (order["tariff_id"], order["version"]) == (
            item["tariff_id"],
            item["version"],
        )
        oid = order["id"]
        (staff,) = [m for m in delivered if m.topic == cfg.topics[service]]
        assert staff.destination == cfg.group
        assert action(staff, f"contact:{oid}") and action(staff, f"fulfil:{oid}")
        assert action(client, f"receipt:{oid}")
        assert cfg.names[service] in client.text
    retry = await shop.act(7, ref=cart.message_id, action=data)
    assert all(m.destination == 7 and not choices(m, "checkout") for m in retry)
    for table in ("orders", "order_tariffs", "bills"):
        assert await value(shop.db, f"SELECT count(*) FROM {table}") == 3


async def test_add_requires_a_delivered_plan_and_cannot_duplicate_a_line(shop):
    (section,) = await shop.act(7, text="/start buy_vpn")
    plan = await tap(shop, 7, section, choices(section, "plan")[0])
    (data,) = choices(plan, "add")
    (other,) = await shop.act(8, text="/start")
    for uid, card in ((8, plan), (8, other), (7, section)):
        await shop.act(uid, ref=card.message_id, action=data)
        assert not await cart_rows(shop.db)
    await tap(shop, 7, plan, data)
    await shop.act(7, ref=plan.message_id, action=data)
    (line,) = await cart_rows(shop.db)
    assert line["client"] == 7 and line["service"] == "vpn"
    assert not await value(shop.db, "SELECT count(*) FROM orders")


async def test_actions_require_the_delivered_card_and_the_same_customer(shop):
    first = await add(shop, 7, "vpn")
    second = await add(shop, 8, "chatgpt")
    before = await cart_rows(shop.db)
    (remove,) = choices(first, "remove")
    for data in (remove, checkout(first)):
        for uid, card in ((8, first), (8, second), (7, second)):
            replies = await shop.act(uid, ref=card.message_id, action=data)
            assert all(m.destination == uid for m in replies)
            assert await cart_rows(shop.db) == before
            assert not await value(shop.db, "SELECT count(*) FROM orders")

    empty = await tap(shop, 7, first, remove)
    assert not choices(empty, "checkout")
    assert [item["client"] for item in await cart_rows(shop.db)] == [8]
    renewed = await add(shop, 7, "vpn")
    assert checkout(renewed) != checkout(first)
    revised = await cart_rows(shop.db)
    for data in (checkout(first), remove):
        await shop.act(7, ref=first.message_id, action=data)
        assert await cart_rows(shop.db) == revised
        assert not await value(shop.db, "SELECT count(*) FROM orders")
    await shop.act(7, ref=renewed.message_id, action=checkout(renewed))
    assert [item["client"] for item in await cart_rows(shop.db)] == [8]
    assert await value(shop.db, "SELECT client FROM orders") == 7


async def test_one_order_per_service_until_expiry_and_stale_buttons(shop):
    (section,) = await shop.act(7, text="/start buy_chatgpt")
    stale = await tap(shop, 7, section, choices(section, "plan")[0])
    cart = await tap(shop, 7, stale, choices(stale, "add")[0])
    staff, client = await shop.act(7, ref=cart.message_id, action=checkout(cart))
    oid = await value(shop.db, "SELECT id FROM orders WHERE client=7")

    async def blocked():
        (card,) = await shop.act(7, text="/start buy_chatgpt")
        assert_no_order_number(card)
        assert action(card, f"receipt:{oid}")
        assert action(card, "support:chatgpt")
        for key in ("plan", "add", "checkout"):
            assert not choices(card, key)
        before = await cart_rows(shop.db)
        await shop.act(7, ref=stale.message_id, action=choices(stale, "add")[0])
        await shop.act(7, ref=cart.message_id, action=checkout(cart))
        assert await cart_rows(shop.db) == before
        assert (
            await value(shop.db, "SELECT count(*) FROM orders WHERE service='chatgpt'")
            == 1
        )

    # A long wait before fulfilment must not consume any subscription time.
    await shop.db.execute(
        "UPDATE orders SET created_at=now()-interval '6 months' WHERE id=%s", (oid,)
    )
    await blocked()
    await add(shop, 7, "claude")
    issued, _ = await shop.act(
        2,
        topic=staff.topic,
        ref=staff.message_id,
        action=action(staff, f"fulfil:{oid}"),
    )
    assert_no_order_number(issued)
    await shop.act(7, ref=client.message_id, action=action(client, f"cancel:{oid}"))
    assert await value(shop.db, "SELECT state FROM orders") == "fulfilled"
    await blocked()
    await add(shop, 7, "vpn", 3)
    (other,) = await shop.act(7, text="/cart")
    assert len(choices(other, "remove")) == 2
    await shop.act(7, ref=other.message_id, action=checkout(other))
    assert await rows(shop.db, "SELECT service,state FROM orders ORDER BY service") == [
        {"service": "chatgpt", "state": "fulfilled"},
        {"service": "claude", "state": "requested"},
        {"service": "vpn", "state": "requested"},
    ]
    (home,) = await shop.act(7, text="/menu")
    assert action(home, "cart")
    assert all(name in home.text for name in cfg.names.values())
    await blocked()
    (vpn,) = await shop.act(7, text="/start buy_vpn")
    assert not choices(vpn, "plan")
    await shop.db.execute(
        "UPDATE orders SET resolved_at=now()-interval '2 months' WHERE id=%s", (oid,)
    )
    next_cart = await add(shop, 7, "chatgpt")
    await shop.act(7, ref=next_cart.message_id, action=checkout(next_cart))
    assert (
        await value(shop.db, "SELECT count(*) FROM orders WHERE service='chatgpt'") == 2
    )
    assert (
        await value(shop.db, "SELECT count(*) FROM orders WHERE state='requested'") == 3
    )


@pytest.mark.parametrize("reason", ["price", "hidden"])
async def test_changed_tariff_blocks_checkout_and_preserves_cart(shop, reason):
    plan = await tariff(shop.db, "vpn", 3)
    await revise(shop.db, plan, price=37500)
    await add(shop, 7, "claude")
    cart = await add(shop, 7, "vpn", 3)
    assert "375 RUB" in cart.text and "Цена по запросу" in cart.text
    before = await cart_rows(shop.db)
    assert len(before) == 2
    await revise(
        shop.db,
        plan,
        price=94700 if reason == "price" else 37500,
        active=reason != "hidden",
    )
    replies = await shop.act(7, ref=cart.message_id, action=checkout(cart))
    assert shop.notes[-1] or any(m.text for m in replies)
    assert all(m.destination == 7 for m in replies)
    assert await cart_rows(shop.db) == before
    for table in ("orders", "order_tariffs", "bills"):
        assert not await value(shop.db, f"SELECT count(*) FROM {table}")
    (outdated,) = await shop.act(7, text="/cart")
    assert not choices(outdated, "checkout")
    assert action(outdated, "menu:vpn")
    (catalogue,) = await shop.act(7, text="/start buy_vpn")
    current = [
        data
        for data in choices(catalogue, "plan")
        if data.startswith(f"plan:{plan['id']}:")
    ]
    assert current == ([] if reason == "hidden" else [f"plan:{plan['id']}:3"])


async def test_receipt_uses_purchased_revision_and_is_private(shop):
    plan = await tariff(shop.db, "vpn")
    for uid, price, title in ((7, 37500, "Архивный"), (8, 94700, "Новый")):
        await revise(shop.db, plan, price=price, title=title)
        cart = await add(shop, uid, "vpn")
        staff, client = await shop.act(uid, ref=cart.message_id, action=checkout(cart))
        assert (staff.destination, client.destination) == (cfg.group, uid)

    first, second = await rows(
        shop.db,
        """SELECT o.id,v.price_minor FROM orders o JOIN order_tariffs t ON t.order_id=o.id
        JOIN tariff_versions v USING (tariff_id,version) ORDER BY o.client""",
    )
    assert [first["price_minor"], second["price_minor"]] == [37500, 94700]
    await shop.db.execute(
        """INSERT INTO bill_versions(bill_id,version,admin_id,due_on,promised_on)
        SELECT b.id,2,a.id,'2027-03-15','2027-03-20' FROM bills b CROSS JOIN admins a
        WHERE a.username='editor' AND b.order_id=%s""",
        (first["id"],),
    )
    key = f"receipt:{first['id']}"
    mine, theirs = await active_orders(shop, 7), await active_orders(shop, 8)
    assert_no_order_number(mine)
    assert choices(mine, "receipt") == [key]
    assert choices(theirs, "receipt") == [f"receipt:{second['id']}"]
    for card in (mine, theirs):
        assert not await shop.act(8, ref=card.message_id, action=key)
    receipt = await tap(shop, 7, mine, key)
    assert_no_order_number(receipt)
    assert "Архивный" in receipt.text and "375" in receipt.text
    assert "Новый" not in receipt.text and "947" not in receipt.text
    assert "15.03.2027" in receipt.text and "20.03.2027" in receipt.text
    other = await tap(shop, 8, theirs, f"receipt:{second['id']}")
    assert "15.03.2027" not in other.text and "20.03.2027" not in other.text
    assert action(receipt, "support:vpn")
    cancel = action(receipt, f"cancel:{first['id']}")
    updates = await shop.act(7, ref=receipt.message_id, action=cancel)
    assert [m.destination for m in updates] == [7, cfg.group]
    assert await rows(shop.db, "SELECT client,state FROM orders ORDER BY client") == [
        {"client": 7, "state": "cancelled"},
        {"client": 8, "state": "requested"},
    ]
    listing = await active_orders(shop, 7)
    assert not choices(listing, "receipt")
    assert not await shop.act(7, ref=receipt.message_id, action=key)
    assert_no_order_number(updates[0])
    new_cart = await add(shop, 7, "vpn")
    await shop.act(7, ref=new_cart.message_id, action=checkout(new_cart))
    assert (
        await value(
            shop.db, "SELECT service FROM orders WHERE client=7 AND state='requested'"
        )
        == "vpn"
    )


async def test_two_parallel_checkouts_create_one_order_and_one_bill(shop):
    import asyncio

    from psycopg.conninfo import make_conninfo

    from storage import database

    cart = await add(shop, 7, "vpn")
    # Open a second connection scoped to this temporary schema.
    import os

    schema = await value(shop.db, "SELECT current_schema()")
    assert schema.startswith("testbot_")
    dsn = make_conninfo(
        os.environ["TEST_DATABASE_URL"], options=f"-c search_path={schema}"
    )
    async with database(dsn) as other:
        await asyncio.gather(
            *(
                handle(
                    store, cfg, event(i, 7, action=checkout(cart), ref=cart.message_id)
                )
                for i, store in ((1000, shop.store), (1001, other))
            )
        )
    for table in ("orders", "bills", "order_tariffs"):
        assert await value(shop.db, f"SELECT count(*) FROM {table}") == 1
    assert not await cart_rows(shop.db)
    assert sum(m.destination == cfg.group for m in await shop.flush()) == 1


async def test_order_and_cart_rollback_together(shop, monkeypatch):
    import orders

    await add(shop, 7, "claude")
    cart = await add(shop, 7, "vpn")
    before = await cart_rows(shop.db)
    original = orders.card

    async def fail_after_card(db, config, order, plan):
        await original(db, config, order, plan)
        if order["service"] == "vpn":
            raise RuntimeError("failed after card")

    monkeypatch.setattr(orders, "card", fail_after_card)
    update = event(2000, 7, action=checkout(cart), ref=cart.message_id)
    with pytest.raises(RuntimeError, match="failed after card"):
        await handle(shop.store, cfg, update)
    assert await cart_rows(shop.db) == before
    assert not await shop.flush()
    for table in ("orders", "bills", "order_tariffs"):
        assert not await value(shop.db, f"SELECT count(*) FROM {table}")
    monkeypatch.setattr(orders, "card", original)
    await handle(shop.store, cfg, update)
    assert not await cart_rows(shop.db)
    assert len(await shop.flush()) == 3


async def test_finished_orders_stay_in_storage_only(shop):
    await shop.act(7, text="/start")
    await shop.db.execute("""INSERT INTO orders(client,service,state)
             SELECT 7,'vpn','fulfilled' FROM generate_series(1,7)""")
    (page,) = await shop.act(7, text="/orders")
    assert not choices(page, "receipt") and not choices(page, "history")
    assert not await shop.act(7, ref=page.message_id, action="receipt:1")
    assert await value(shop.db, "SELECT count(*) FROM orders") == 7


async def test_totals_separate_currencies_and_preserve_cents(shop):
    await shop.db.execute(
        "INSERT INTO admins(username,password_hash) VALUES ('editor','unused')"
    )
    await shop.db.execute("""INSERT INTO tariff_versions(tariff_id,version,title,duration_months,price_minor,currency,admin_id)
         SELECT id,version+1,title,duration_months,CASE WHEN service='vpn' THEN 5 ELSE 10025 END,
         CASE WHEN service='vpn' THEN 'EUR' ELSE 'RUB' END,
         (SELECT id FROM admins WHERE username='editor') FROM current_tariffs""")
    cart = await add(shop, 7, "vpn")
    assert "0,05 EUR" in cart.text
    await add(shop, 7, "chatgpt")
    cart = await add(shop, 7, "claude")
    assert "200,50 RUB" in cart.text and "0,05 EUR" in cart.text
