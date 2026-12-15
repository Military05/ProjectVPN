"""Client promises through delivered Telegram keyboards and the same panel database."""

import os
import secrets
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from psycopg.conninfo import make_conninfo

from admin.accounts import HASHER
from admin.app import create_app
from admin.settings import Settings
from staff_cleanup import clean
from storage import row, rows
from telegram_input import handle
from test_admin import EMPTY, ORIGIN, sign_in
from test_bot import cfg, event, value
from test_private_storefront import action, choices, purchase, tap

# The shop fixture uses bot_test_database and delivers to an in-process fake Bot.
pytest_plugins = ("test_private_storefront",)
pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("full_catalog")]


@pytest_asyncio.fixture
async def panel(shop):
    schema = await value(shop.db, "SELECT current_schema()")
    assert schema.startswith("testbot_")
    dsn = make_conninfo(
        os.environ["TEST_DATABASE_URL"], options=f"-c search_path={schema}"
    )
    password = secrets.token_urlsafe(24)
    await shop.db.execute(
        "INSERT INTO admins(username,password_hash) VALUES('operator',%s)",
        (HASHER.hash(password),),
    )
    app = create_app(Settings(dsn, ORIGIN, cfg.billing_timezone))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=ORIGIN,
            headers={"Origin": ORIGIN},
        ) as client,
    ):
        await sign_in(client, password)
        yield client


def today():
    return datetime.now(cfg.billing_timezone).date()


def next_month(day):
    return (day.replace(day=28) + timedelta(days=4)).replace(day=1)


async def request_extension(shop, source, key):
    assert not choices(source, "promise")
    cards = await shop.act(
        7, ref=source.message_id, action=action(source, f"prequest:{key}")
    )
    assert sorted(m.destination for m in cards) == [cfg.group, 7]
    staff, waiting = sorted(cards, key=lambda m: m.destination)
    assert not choices(waiting, "pday") and not choices(waiting, "promise")
    assert "@nick" in staff.text
    assert action(staff, f"papprove:{key}") and action(staff, f"pdeny:{key}")
    return staff


async def approve(shop, source, key):
    staff = await request_extension(shop, source, key)
    (calendar,) = await shop.act(
        2, topic=staff.topic, ref=staff.message_id, action=f"papprove:{key}"
    )
    assert calendar.destination == 7 and choices(calendar, "pday")
    return calendar


async def preview(shop, source, key, day):
    calendar = await approve(shop, source, key)
    target = f"{key}:{day:%Y%m%d}"
    confirmation = await tap(shop, 7, calendar, "pday:" + target)
    assert f"{day:%d.%m.%Y}" in confirmation.text
    return confirmation, action(confirmation, "psave:" + target)


async def test_payment_list_and_manual_promise_are_private_and_audited(shop, panel):
    await purchase(shop, 7, "/start", "vpn")
    await purchase(shop, 8, "/start", "chatgpt")
    day = today()
    manual = await panel.post(
        "/api/bills",
        json=dict(
            EMPTY, request_id=str(uuid4()), user_id=7, service="claude", due_on=str(day)
        ),
    )
    assert manual.status_code == 201
    bill_id = manual.json()["id"]
    key = f"{bill_id}:1"
    (home,) = await shop.act(7, text="/menu")
    listing = await tap(shop, 7, home, "payments")
    assert choices(listing, "prequest") == ["prequest:" + key]
    assert "Claude" in listing.text and "VPN" not in listing.text
    second = await tap(shop, 7, listing, "payments:1")
    assert choices(second, "prequest") == ["prequest:1:1"]
    assert "VPN" in second.text and "Claude" not in second.text
    assert all("ChatGPT" not in page.text for page in (listing, second))
    assert not choices(second, "ontime")
    listing = await tap(shop, 7, second, "payments:0")
    assert choices(listing, "prequest") == ["prequest:" + key]
    assert f"{day:%d.%m.%Y}" in listing.text
    (other,) = await shop.act(8, text="/payments")
    assert choices(other, "prequest") == ["prequest:2:1"]

    assert choices(listing, "ontime") == ["ontime:" + key]
    calendar = await approve(shop, listing, key)
    first = day + timedelta(days=1)
    assert action(calendar, f"pday:{key}:{first:%Y%m%d}")
    assert all(
        button.split(":")[-1] > day.strftime("%Y%m%d")
        for button in choices(calendar, "pday")
    )
    assert not await shop.act(7, ref=calendar.message_id, action="pblank")
    selected = next_month(first)
    later = await tap(shop, 7, calendar, f"pmonth:{key}:{selected:%Y%m}")
    confirmation = await tap(shop, 7, later, f"pday:{key}:{selected:%Y%m%d}")
    assert f"{selected:%d.%m.%Y}" in confirmation.text
    assert (await panel.get(f"/api/bills/{bill_id}")).json()["promised_on"] is None
    data = action(confirmation, f"psave:{key}:{selected:%Y%m%d}")
    update = event(1000, 7, action=data, ref=confirmation.message_id)
    await handle(shop.store, cfg, update)
    await handle(shop.store, cfg, update)
    (saved,) = await shop.flush()
    assert saved.destination == 7 and f"{selected:%d.%m.%Y}" in saved.text
    # Another Telegram update with the same old button must also be harmless.
    await shop.act(7, ref=confirmation.message_id, action=data)
    assert (
        await value(shop.db, "SELECT count(*) FROM bill_versions WHERE client_promise")
        == 1
    )
    assert await row(
        shop.db,
        """SELECT version,admin_id,due_on,promised_on,paid_on
        FROM bill_versions WHERE bill_id=%s AND client_promise""",
        bill_id,
    ) == {
        "version": 2,
        "admin_id": None,
        "due_on": day,
        "promised_on": selected,
        "paid_on": None,
    }
    history = (await panel.get(f"/api/bills/{bill_id}/history")).json()["items"]
    assert [item["actor"] for item in history] == ["Клиент · Telegram", "operator"]
    assert history[0]["promised_on"] == str(selected)
    assert (
        await value(
            shop.db, "SELECT count(*) FROM outbox WHERE destination=%s", cfg.group
        )
        == 3
    )


async def test_only_staff_can_grant_calendar_and_denial_is_final(shop):
    order = await purchase(shop, 7, "/start", "vpn")
    (listing,) = await shop.act(7, text="/payments")
    staff = await request_extension(shop, listing, "1:1")
    assert staff.topic == cfg.topics["vpn"]
    click = {"topic": staff.topic, "ref": staff.message_id}
    assert not await shop.act(7, action="papprove:1:1", **click)
    assert not await shop.act(
        2, topic=staff.topic, ref=order.staff.message_id, action="papprove:1:1"
    )
    (denied,) = await shop.act(3, action="pdeny:1:1", **click)
    assert denied.destination == 7 and not choices(denied, "pday")
    assert not await shop.act(2, action="papprove:1:1", **click)
    (updated,) = await shop.act(7, text="/payments")
    assert not choices(updated, "promise")
    assert not await shop.act(7, ref=updated.message_id, action="promise:1:1")
    assert await value(shop.db, "SELECT count(*) FROM bill_versions") == 1


async def test_receipt_allows_rescheduling_only_with_fresh_version(shop):
    await purchase(shop, 7, "/start", "vpn")
    (orders,) = await shop.act(7, text="/orders")
    receipt = await tap(shop, 7, orders, "receipt:1")
    day = today()
    confirmation, save = await preview(shop, receipt, "1:1", day)
    await tap(shop, 7, confirmation, save)
    (listing,) = await shop.act(7, text="/payments")
    assert f"{day:%d.%m.%Y}" in listing.text
    calendar = await approve(shop, listing, "1:2")
    later = next_month(day)
    calendar = await tap(shop, 7, calendar, f"pmonth:1:2:{later:%Y%m}")
    confirmation = await tap(shop, 7, calendar, f"pday:1:2:{later:%Y%m%d}")
    await tap(shop, 7, confirmation, f"psave:1:2:{later:%Y%m%d}")
    assert await rows(
        shop.db, "SELECT promised_on FROM bill_versions ORDER BY version"
    ) == [{"promised_on": date} for date in (None, day, later)]
    assert await row(
        shop.db, "SELECT due_on,promised_on,paid_on FROM current_bills"
    ) == dict(EMPTY, promised_on=later)


async def test_wrong_recipient_unrelated_message_and_modified_callbacks_are_inert(shop):
    await purchase(shop, 7, "/start", "vpn")
    await purchase(shop, 8, "/start", "claude")
    (listing,) = await shop.act(7, text="/payments")
    (other,) = await shop.act(8, text="/payments")
    day = today()
    calendar = await approve(shop, listing, "1:1")
    choose = f"pday:1:1:{day:%Y%m%d}"
    confirmation = await tap(shop, 7, calendar, choose)
    save = action(confirmation, f"psave:1:1:{day:%Y%m%d}")
    month = f"pmonth:1:1:{next_month(day):%Y%m}"
    for source, data in (
        (listing, "prequest:1:1"),
        (calendar, month),
        (calendar, choose),
        (confirmation, save),
    ):
        for actor, wrong_card in ((8, source), (8, other), (7, other)):
            replies = await shop.act(actor, ref=wrong_card.message_id, action=data)
            assert all(
                m.destination == actor
                and not choices(m, "psave")
                and not choices(m, "pday")
                for m in replies
            )
    for source, data in (
        (listing, month),
        (listing, choose),
        (calendar, save),
        (calendar, "pmonth:1:1:999913"),
        (calendar, "pday:1:1:20260231"),
        (confirmation, "psave:1:1:00000000"),
        (confirmation, "psave:x:1:20270101"),
        (confirmation, f"psave:1:1:{day + timedelta(days=1):%Y%m%d}"),
        (confirmation, f"psave:1:1:{day - timedelta(days=1):%Y%m%d}"),
        (confirmation, save.replace("psave:1:", "psave:2:")),
    ):
        replies = await shop.act(7, ref=source.message_id, action=data)
        assert not any(choices(m, "pday") or choices(m, "psave") for m in replies)
    assert await value(shop.db, "SELECT count(*) FROM bill_versions") == 2


@pytest.mark.parametrize("change", ["staff", "paid", "cancelled"])
async def test_confirmation_rechecks_version_payment_and_order_state(
    shop, panel, change
):
    order = await purchase(shop, 7, "/start", "vpn")
    (listing,) = await shop.act(7, text="/payments")
    confirmation, save = await preview(shop, listing, "1:1", today())
    if change == "cancelled":
        await shop.act(7, ref=order.client.message_id, action=order.cancel)
    else:
        field = "paid_on" if change == "paid" else "due_on"
        edited = await panel.put(
            "/api/bills/1", json={**EMPTY, "version": 1, field: str(today())}
        )
        assert edited.status_code == 200
    before = (await panel.get("/api/bills/1")).json()
    await shop.act(7, ref=confirmation.message_id, action=save)
    assert (await panel.get("/api/bills/1")).json() == before
    (updated,) = await shop.act(7, text="/payments")
    assert choices(updated, "prequest") == (
        ["prequest:1:2"] if change == "staff" else []
    )
    (orders,) = await shop.act(7, text="/orders")
    assert not choices(updated, "promise")
    if change == "cancelled":
        assert (
            await value(shop.db, "SELECT state FROM orders WHERE id=1") == "cancelled"
        )
        assert not choices(orders, "receipt")
        assert not await shop.act(7, ref=orders.message_id, action="receipt:1")
        assert shop.notes[-1] == "Заказ не найден. Откройте «Мои заказы»."
    else:
        receipt = await tap(shop, 7, orders, "receipt:1")
        assert choices(receipt, "prequest") == choices(updated, "prequest")
        assert not choices(receipt, "promise")


async def test_partial_balance_refresh_paging_and_counter(shop, panel):
    await purchase(shop, 7, "/start", "vpn")
    day = today()
    due_on = day - timedelta(days=2)
    assert (
        await panel.put(
            "/api/bills/1",
            json={
                **EMPTY,
                "version": 1,
                "due_on": str(due_on),
            },
        )
    ).status_code == 200
    assert (
        await panel.post(
            "/api/finance/bills/1",
            json={
                "kind": "payment",
                "version": 2,
                "request_id": str(uuid4()),
                "day": str(day),
                "amount_minor": 1965,
                "expected_minor": 10000,
                "currency": "EUR",
                "note": "Internal staff note",
            },
        )
    ).status_code == 200
    for _ in range(5):
        assert (
            await panel.post(
                "/api/bills",
                json=dict(EMPTY, user_id=7, service="chatgpt", request_id=str(uuid4())),
            )
        ).status_code == 201
    (first,) = await shop.act(7, text="/start payments")
    assert choices(first, "prequest") == ["prequest:1:3"]
    assert "80,35 EUR" in first.text and "просрочено на 2 дня" in first.text
    assert "Internal" not in first.text
    # A dated debt comes first, then undated bills in descending ID order.
    page = first
    for index, bill_id in enumerate(range(6, 1, -1), start=1):
        page = await tap(shop, 7, page, f"payments:{index}")
        assert choices(page, "prequest") == [f"prequest:{bill_id}:1"]
        assert f"стр. {index + 1}" in page.text
        assert "Internal" not in page.text
        assert action(page, f"payments:{index - 1}")
    assert "payments:6" not in choices(page, "payments")
    for index in reversed(range(5)):
        page = await tap(shop, 7, page, f"payments:{index}")
    assert page.text == first.text
    first = page
    confirmed, save = await preview(shop, first, "1:3", day)
    await tap(shop, 7, confirmed, save)
    refreshed = await tap(shop, 7, first, "payments:0")
    assert "просрочено на 2 дня" in refreshed.text
    assert f"Обещанная дата · {day:%d.%m.%Y} (сегодня)" in refreshed.text
    current = (await panel.get("/api/bills/1")).json()
    assert (
        current["due_on"] == str(due_on)
        and current["balance"]["remaining_minor"] == 8035
    )
    assert current["paid_on"] is None
    # Re-confirming an identical date must not add another revision.
    confirmed, save = await preview(shop, refreshed, "1:4", day)
    await tap(shop, 7, confirmed, save)
    assert (
        await value(shop.db, "SELECT count(*) FROM bill_versions WHERE client_promise")
        == 1
    )
    assert (await panel.get("/api/finance/summary?currency=EUR")).json()["debt"][
        "overdue"
    ] == 8035


async def test_past_day_after_midnight_rejected_in_database(shop):
    await purchase(shop, 7, "/start", "vpn")
    day = today() - timedelta(days=1)
    # A genuinely delivered confirmation from yesterday, even if the Python
    # clock has not advanced yet, must fail the separate database time check.
    await shop.db.execute(
        """INSERT INTO outbox(destination,payload,keyboard,sent_id)
           VALUES(7,'Review',%s,99999)""",
        # Also include a pre-upgrade button for today without staff approval.
        (
            f'[["Confirm","psave:1:1:{day:%Y%m%d}"],["Today","psave:1:1:{today():%Y%m%d}"]]',
        ),
    )
    assert (
        await value(
            shop.db,
            "SELECT promise_payment(7,1,1,%s,99999,%s)",
            day,
            cfg.billing_timezone.key,
        )
        == "past"
    )
    assert (
        await value(
            shop.db,
            "SELECT promise_payment(7,1,1,%s,99999,%s)",
            today(),
            cfg.billing_timezone.key,
        )
        == "stale"
    )
    assert (
        await value(shop.db, "SELECT count(*) FROM bill_versions WHERE client_promise")
        == 0
    )


async def test_removing_a_bill_hides_order_and_releases_service(shop, panel):
    order = await purchase(shop, 7, "/start", "vpn")
    day = today()
    assert (
        await panel.put(
            "/api/bills/1", json={**EMPTY, "version": 1, "due_on": str(day)}
        )
    ).status_code == 200
    (first,) = await shop.act(7, text="/payments")
    confirmation, old_button = await preview(
        shop, first, "1:2", day + timedelta(days=1)
    )
    assert (
        await panel.post("/api/bills/1/delete", json={"version": 2})
    ).status_code == 200
    bot = SimpleNamespace(delete_message=AsyncMock())
    request_id = await value(
        shop.db,
        "SELECT sent_id FROM outbox o JOIN payment_requests p ON p.preview=o.id",
    )
    assert await clean(shop.store, bot, cfg)
    assert await clean(shop.store, bot, cfg)
    assert not await clean(shop.store, bot, cfg)
    assert {
        (call.kwargs["chat_id"], call.kwargs["message_id"])
        for call in bot.delete_message.await_args_list
    } == {(cfg.group, order.staff.message_id), (cfg.group, request_id)}
    (listing,) = await shop.act(7, text="/payments")
    assert not choices(listing, "prequest")
    (orders,) = await shop.act(7, text="/orders")
    assert not choices(orders, "receipt")
    assert not await value(shop.db, "SELECT 1 FROM order_access WHERE id=1")
    await shop.act(
        2, topic=order.staff.topic, ref=order.staff.message_id, action=order.fulfil
    )
    assert not await value(
        shop.db, "SELECT 1 FROM orders WHERE id=1 AND state='fulfilled'"
    )
    assert (
        await panel.post("/api/bills/1/restore", json={"version": 3})
    ).status_code == 200
    assert await clean(shop.store, bot, cfg)
    (restored_card,) = await shop.flush()
    assert restored_card.destination == cfg.group
    assert restored_card.message_id != order.staff.message_id
    assert action(restored_card, order.fulfil)
    assert not await clean(shop.store, bot, cfg)
    assert not await shop.act(7, ref=confirmation.message_id, action=old_button)
    (orders,) = await shop.act(7, text="/orders")
    restored = await tap(shop, 7, orders, "receipt:1")
    assert choices(restored, "cancel") == ["cancel:1"]
    assert choices(restored, "prequest") == ["prequest:1:4"]
    assert not choices(restored, "promise")
    assert f"Срок оплаты · {day:%d.%m.%Y}" in restored.text

    assert (
        await panel.post("/api/bills/1/delete", json={"version": 4})
    ).status_code == 200
    (section,) = await shop.act(7, text="/start buy_vpn")
    plan = await tap(shop, 7, section, choices(section, "plan")[0])
    cart = await tap(shop, 7, plan, choices(plan, "add")[0])
    await shop.act(7, ref=cart.message_id, action=choices(cart, "checkout")[0])
    assert (
        await panel.post("/api/bills/1/restore", json={"version": 5})
    ).status_code == 409
    assert (await panel.get("/api/bills/1")).json()["deleted"]
    assert await rows(shop.db, "SELECT id,blocks_purchase FROM order_access") == [
        {"id": 2, "blocks_purchase": True}
    ]
