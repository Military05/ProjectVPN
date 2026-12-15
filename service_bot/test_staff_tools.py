"""Staff-initiated payment calendars through the actual delivered buttons."""

from datetime import date

import pytest

from storage import row
from test_bot import cfg, value
from test_private_storefront import choices, purchase, tap

pytest_plugins = ("test_private_storefront",)
pytestmark = pytest.mark.asyncio


def defer(card):
    (data,) = [
        b.callback_data
        for b in card.buttons
        if (b.callback_data or "").partition(":")[0] == "defer"
    ]
    return {"ref": card.message_id, "topic": card.topic, "action": data}


async def test_staff_can_open_calendar_once_without_a_customer_request(shop):
    order = await purchase(shop, 7, "/start", "chatgpt")
    click = defer(order.staff)
    assert not await shop.act(8, **click)
    assert not await shop.act(2, **{**click, "topic": cfg.topics["vpn"]})
    assert not await value(shop.db, "SELECT 1 FROM payment_requests")

    sent = await shop.act(2, **click)
    (calendar,) = [m for m in sent if m.destination == 7 and choices(m, "pday")]
    assert not [m for m in sent if m.destination not in (7, cfg.group)]
    assert not await shop.act(3, **click)
    pick = choices(calendar, "pday")[-1]
    assert not await shop.act(8, ref=calendar.message_id, action=pick)
    review = await tap(shop, 7, calendar, pick)
    (save,) = choices(review, "psave")
    await tap(shop, 7, review, save)
    assert await row(
        shop.db, "SELECT user_id,due_on,promised_on,paid_on FROM current_bills"
    ) == {
        "user_id": 7,
        "due_on": None,
        "promised_on": date.fromisoformat(pick.rsplit(":", 1)[1]),
        "paid_on": None,
    }


async def test_closed_support_ticket_cannot_authorize_calendar(shop):
    await purchase(shop, 7, "/start", "chatgpt")
    await shop.act(7, text="/start help_chatgpt")
    staff, client = await shop.act(7, text="Можно оплатить позже?")
    (close,) = choices(client, "close")
    await shop.act(7, ref=client.message_id, action=close)
    assert await value(shop.db, "SELECT closed_at FROM tickets")
    assert not await shop.act(2, **defer(staff))
    assert not await value(shop.db, "SELECT 1 FROM payment_requests")


async def test_support_card_can_approve_pending_request_without_another_group_post(
    shop,
):
    await purchase(shop, 7, "/start", "chatgpt")
    (schedule,) = await shop.act(7, text="/payments")
    (ask,) = choices(schedule, "prequest")
    preview, _ = await shop.act(7, action=ask, ref=schedule.message_id)
    await shop.act(7, text="/start help_chatgpt")
    card, _ = await shop.act(7, text="Можно позже?")
    (calendar,) = await shop.act(2, **defer(card))
    assert calendar.destination == 7 and choices(calendar, "pday")
    assert await value(shop.db, "SELECT waiting FROM support_status")
    assert await value(
        shop.db,
        "SELECT 1 FROM staff_cleanup c JOIN outbox b ON b.id=c.entry WHERE b.sent_id=%s",
        preview.message_id,
    )
    assert not await shop.act(
        3,
        ref=preview.message_id,
        topic=preview.topic,
        action=choices(preview, "papprove")[0],
    )
    (menu,) = await shop.act(7, text="/menu")
    assert choices(menu, "promise")
