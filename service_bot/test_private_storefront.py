"""Private storefront and inert public chats. No Telegram connections."""

from dataclasses import replace
from itertools import count
from time import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import pytest_asyncio
from aiogram import Bot
from aiogram.types import ForceReply, InlineKeyboardMarkup, Update

from application import bind_installation
from channel_access import Channel
from delivery import deliver
from setup_bot import EXPECTED
from setup_channel import bind_channel
from storage import database, rows
from telegram_input import handle, poll
from test_bot import bot_test_database, cfg, event, value

pytestmark = pytest.mark.asyncio
CHANNEL = Channel(99, EXPECTED, -300, "Новости", "family_news", -200, "Обсуждения")


@pytest_asyncio.fixture
async def shop():
    async with bot_test_database() as dsn, database(dsn) as store:
        await bind_installation(store, cfg, CHANNEL.bot_id)
        await bind_channel(store.db, CHANNEL, cfg.group)
        sent = []

        async def send(
            chat_id, text, *, reply_markup=None, message_thread_id=None, **extra
        ):
            message = SimpleNamespace(
                message_id=100 + len(sent),
                destination=chat_id,
                text=text,
                topic=message_thread_id,
                buttons=[b for line in reply_markup.inline_keyboard for b in line]
                if isinstance(reply_markup, InlineKeyboardMarkup)
                else [],
                force_reply=isinstance(reply_markup, ForceReply),
            )
            sent.append(message)
            return message

        bot = SimpleNamespace(send_message=send)

        async def flush():
            previous = len(sent)
            while await deliver(store, bot):
                pass
            return sent[previous:]

        ids = count(1)
        notes = []

        async def act(uid, **fields):
            notes.append(await handle(store, cfg, event(next(ids), uid, **fields)))
            return await flush()

        yield SimpleNamespace(
            store=store, db=store.db, flush=flush, act=act, notes=notes
        )


def action(card, data):
    (button,) = [b for b in card.buttons if b.callback_data == data]
    return button.callback_data


def choices(card, prefix):
    return [
        button.callback_data
        for button in card.buttons
        if (button.callback_data or "").startswith(prefix + ":")
    ]


async def tap(shop, uid, card, data):
    assert card.destination == uid
    (result,) = await shop.act(uid, ref=card.message_id, action=action(card, data))
    assert result.destination == uid
    return result


async def purchase(shop, uid, command, service):
    (home,) = await shop.act(uid, text=command)
    assert home.destination == uid
    (section,) = await shop.act(
        uid, ref=home.message_id, action=action(home, f"menu:{service}")
    )
    assert section.destination == uid
    assert action(section, f"support:{service}")
    plan = await tap(shop, uid, section, choices(section, "plan")[0])
    (add,) = choices(plan, "add")
    cart = await tap(shop, uid, plan, add)
    (checkout,) = choices(cart, "checkout")
    assert not await value(shop.db, "SELECT count(*) FROM orders WHERE client=%s", uid)
    staff, client = await shop.act(uid, ref=cart.message_id, action=checkout)
    assert (staff.destination, staff.topic) == (cfg.group, cfg.topics[service])
    assert (client.destination, client.topic) == (uid, None)
    oid = await value(shop.db, "SELECT id FROM orders WHERE client=%s", uid)
    return SimpleNamespace(
        staff=staff,
        client=client,
        cancel=action(client, f"cancel:{oid}"),
        fulfil=action(staff, f"fulfil:{oid}"),
    )


async def test_two_private_orders_are_visible_only_to_owner_and_staff(
    shop, full_catalog
):
    one = await purchase(shop, 7, "/start", "chatgpt")
    two = await purchase(shop, 8, "/menu", "vpn")
    assert (
        await value(shop.db, "SELECT count(*) FROM current_bills WHERE paid_on IS NULL")
        == 2
    )
    # A different customer cannot cancel the order using either receipt.
    for ref in (one.client.message_id, two.client.message_id):
        assert not await shop.act(8, action=one.cancel, ref=ref)
    assert not await shop.act(7, action=one.fulfil, ref=one.client.message_id)
    staff_click = {"action": two.fulfil, "ref": two.staff.message_id}
    assert not await shop.act(7, topic=two.staff.topic, **staff_click)
    assert not await shop.act(2, topic=one.staff.topic, **staff_click)
    assert (
        await value(shop.db, "SELECT count(*) FROM orders WHERE state='requested'") == 2
    )

    cancelled = await shop.act(7, action=one.cancel, ref=one.client.message_id)
    fulfilled = await shop.act(2, topic=two.staff.topic, **staff_click)
    assert [m.destination for m in cancelled] == [7, cfg.group]
    assert [m.destination for m in fulfilled] == [8, cfg.group]
    assert await rows(
        shop.db, "SELECT client,service,state,resolved_by FROM orders ORDER BY client"
    ) == [
        {"client": 7, "service": "chatgpt", "state": "cancelled", "resolved_by": 7},
        {"client": 8, "service": "vpn", "state": "fulfilled", "resolved_by": 2},
    ]


@pytest.mark.parametrize("username", [CHANNEL.channel_username, "renamed_news", None])
async def test_private_news_link_uses_current_username_at_delivery(shop, username):
    await handle(shop.store, cfg, event(1, 7, text="/start"))
    await bind_channel(shop.db, replace(CHANNEL, channel_username=username), cfg.group)
    (home,) = await shop.flush()
    links = [(b.text, b.url) for b in home.buttons if b.url]
    assert links == (
        [("Новости Family", f"https://t.me/{username}")] if username else []
    )
    assert {b.callback_data for b in home.buttons if not b.url} == {
        "cart",
        "orders",
        "payments",
        *(f"menu:{service}" for service in cfg.names),
    }


def public_updates():
    channel = {"id": CHANNEL.channel_id, "type": "channel"}
    group = {"id": CHANNEL.discussion_id, "type": "supergroup"}
    reader = {"id": 7, "is_bot": False, "first_name": "Другой профиль"}
    newcomer = dict(reader, id=9)
    date = int(time()) - 2
    post = {
        "message_id": 50,
        "date": date,
        "chat": channel,
        "sender_chat": channel,
        "text": "Пост",
    }
    repost = dict(post, chat=group, message_id=51, is_automatic_forward=True)
    comment = {
        "message_id": 52,
        "date": date,
        "chat": group,
        "from_user": reader,
        "text": "Хочу VPN",
        "reply_to_message": repost,
        "message_thread_id": 51,
    }
    yield Update(update_id=100, channel_post=post)
    yield Update(update_id=101, message=repost)
    yield Update(update_id=102, message=comment)
    for i, text in enumerate(
        ("@reader привет", "/start", "/buy", "/start buy_claude"), 103
    ):
        entity = {
            "type": "mention" if text.startswith("@") else "bot_command",
            "offset": 0,
            "length": len(text.split()[0]),
        }
        yield Update(
            update_id=i,
            message=dict(comment, message_id=i, text=text, entities=[entity]),
        )
    yield Update(
        update_id=107, message=dict(comment, message_id=107, reply_to_message=comment)
    )
    yield Update(
        update_id=108, edited_message=dict(comment, edit_date=date + 1, text="@reader")
    )
    yield Update(
        update_id=109,
        message={
            "message_id": 109,
            "date": date,
            "chat": group,
            "from_user": reader,
            "text": "Обычный чат",
        },
    )
    yield Update(
        update_id=110,
        message={
            "message_id": 110,
            "date": date,
            "chat": group,
            "from_user": reader,
            "new_chat_members": [newcomer],
        },
    )
    yield Update(
        update_id=111,
        chat_member={
            "chat": group,
            "from": reader,
            "date": date,
            "old_chat_member": {"status": "left", "user": newcomer},
            "new_chat_member": {"status": "member", "user": newcomer},
        },
    )
    yield Update(
        update_id=112,
        message=dict(
            comment,
            chat={"id": -401, "type": "group"},
            message_id=112,
            text="/start",
            reply_to_message=None,
            message_thread_id=None,
        ),
    )
    old_menu = dict(
        repost,
        message_id=0,
        ephemeral_message_id=82,
        receiver_user=reader,
        is_automatic_forward=None,
    )
    for i, source, data in (
        (113, post, "family:menu:vpn"),
        (114, old_menu, "family:order:" + "1" * 32),
    ):
        yield Update(
            update_id=i,
            callback_query={
                "id": str(i),
                "from": reader,
                "chat_instance": "public",
                "message": source,
                "data": data,
            },
        )


async def snapshot(db):
    tables = (
        "users",
        "selection",
        "orders",
        "cart_items",
        "order_tariffs",
        "bills",
        "tickets",
        "messages",
        "outbox",
        "news_settings",
        "news_posts",
        "processed",
    )
    return {
        table: await rows(db, f"SELECT * FROM {table} ORDER BY 1") for table in tables
    }


async def test_public_updates_do_not_change_storefront_or_touch_telegram_chats(
    shop, full_catalog
):
    # A returning customer has a private chat, a selection and a pending order.
    await purchase(shop, 7, "/start", "claude")
    baseline = await snapshot(shop.db)
    bot = Mock(spec=Bot)
    bot.id = CHANNEL.bot_id
    updates = list(public_updates())
    bot.get_updates.side_effect = [updates, StopAsyncIteration()]
    with pytest.raises(StopAsyncIteration):
        await poll(shop.store, bot, cfg)
    assert bot.get_updates.await_args.kwargs["offset"] == updates[-1].update_id + 1
    assert set(bot.get_updates.await_args.kwargs["allowed_updates"]) == {
        "message",
        "callback_query",
    }
    assert {name for name, _, _ in bot.mock_calls} <= {
        "get_updates",
        "answer_callback_query",
    }
    for call in bot.answer_callback_query.await_args_list:
        query_id = call.args[0] if call.args else call.kwargs["callback_query_id"]
        assert query_id in {"113", "114"}
        assert EXPECTED in call.kwargs["text"]
    assert await snapshot(shop.db) == baseline
    assert await shop.flush() == []


async def test_staff_can_contact_buyer_in_order_topic_without_public_messages(
    shop, full_catalog
):
    order = await purchase(shop, 7, "/start", "vpn")
    other = await purchase(shop, 8, "/start", "vpn")
    card = order.staff
    contact = action(card, "contact:1")
    click = {"topic": card.topic, "ref": card.message_id, "action": contact}
    for invalid in (
        dict(click, ref=other.staff.message_id),
        dict(click, topic=cfg.topics["chatgpt"]),
    ):
        assert not await shop.act(2, **invalid)
    assert not await shop.act(8, **click)
    assert not await value(shop.db, "SELECT count(*) FROM tickets")
    (prompt,) = await shop.act(2, **click)
    assert prompt.force_reply
    assert (prompt.destination, prompt.topic) == (cfg.group, card.topic)
    await shop.act(
        3, text="Не тому сотруднику", topic=card.topic, ref=prompt.message_id
    )
    assert not await value(shop.db, "SELECT count(*) FROM messages")
    replies = await shop.act(
        2, text="Уточните срок", topic=card.topic, ref=prompt.message_id
    )
    assert [m.destination for m in replies] == [cfg.group, 7]
    staff, client = await shop.act(7, text="На месяц", reply=replies[-1].message_id)
    assert (staff.destination, staff.topic, client.destination) == (
        cfg.group,
        card.topic,
        7,
    )
    assert await value(shop.db, "SELECT count(*) FROM tickets") == 1
    assert await value(shop.db, "SELECT count(*) FROM messages") == 2
    await shop.act(7, action=order.cancel, ref=order.client.message_id)
    assert not await shop.act(2, **click)


async def test_private_card_navigation_and_support():
    """Commands, dialogue and long replies leave a single usable private card."""
    async with bot_test_database() as dsn, database(dsn) as store:
        await bind_installation(store, cfg, CHANNEL.bot_id)
        await bind_channel(store.db, CHANNEL, cfg.group)
        ids = count(70)
        cards, group, incoming = {}, {}, set()

        async def photo(
            chat_id,
            reply_markup,
            *,
            media=None,
            photo=None,
            message_id=None,
            caption=None,
            **kw,
        ):
            assert chat_id == 7
            if message_id is None:
                message_id = next(ids)
            else:
                assert message_id in cards
            source = media.media if media else photo
            if source is None:
                key = cards[message_id].key
            else:
                key = source if isinstance(source, str) else source.path.stem
            body = media.caption if media else caption
            assert len(body.encode("utf-16-le")) <= 2 * 1024
            grid = reply_markup.inline_keyboard
            cards[message_id] = SimpleNamespace(
                key=key,
                text=body,
                widths=[len(line) for line in grid],
                actions=[
                    b.callback_data for line in grid for b in line if b.callback_data
                ],
            )
            return SimpleNamespace(
                message_id=message_id, photo=[SimpleNamespace(file_id=key)]
            )

        async def send(chat_id, text, **kw):
            assert chat_id == cfg.group
            assert kw["message_thread_id"] == cfg.topics["claude"]
            mid = next(ids)
            group[mid] = text
            return SimpleNamespace(message_id=mid)

        async def delete(chat_id, message_id, **kw):
            assert chat_id == 7 and cards
            if message_id in incoming:
                incoming.remove(message_id)
            else:
                del cards[message_id]
            return True

        async def delete_many(chat_id, message_ids, **kw):
            for mid in message_ids:
                await delete(chat_id, mid)
            return True

        bot = SimpleNamespace(
            send_photo=photo,
            edit_message_media=photo,
            edit_message_caption=photo,
            send_message=send,
            delete_message=delete,
            delete_messages=delete_many,
        )

        retained = set()

        async def push(uid=7, **fields):
            mid = next(ids)
            if uid == 7:
                if "action" in fields:
                    (ref,) = cards
                    assert fields["action"] in cards[ref].actions
                    fields["ref"] = ref
                else:
                    incoming.add(mid)
                    if not fields["text"].startswith("/"):
                        retained.clear()
                        retained.add(mid)
            await handle(store, cfg, event(mid, uid, **fields))
            while await deliver(store, bot):
                pass
            assert incoming == retained
            (active,) = cards
            assert await rows(
                store.db,
                "SELECT sent_id FROM outbox WHERE destination=7 AND sent_id IS NOT NULL",
            ) == [{"sent_id": active}]
            return cards[active]

        assert (await push(text="/start")).widths == [2, 1, 2, 2]
        (initial,) = cards
        assert (await push(action="menu:chatgpt")).key == "chatgpt-welcome"
        assert (await push(text="/menu")).key == "home"
        assert (await push(action="menu:claude")).key == "claude-preview"
        assert (await push(action="noop:claude")).key == "claude-preview"
        assert (await push(action="home")).key == "home"
        assert (await push(action="menu:vpn")).key == "vpn-preview"
        assert (await push(action="noop:vpn")).key == "vpn-preview"
        assert (await push(text="/start help_claude")).key == "claude"
        assert list(cards) == [initial]

        question = "Можно задать вопрос?"
        accepted = await push(text=question, reply=initial)
        (staff_card,) = group
        assert question in group[staff_card]
        assert "Сообщение принято" in accepted.text
        assert question not in accepted.text
        assert (
            await value(store.db, "SELECT body FROM messages WHERE NOT from_staff")
            == question
        )
        assert not any(
            key.startswith(("dialog", "archive")) for key in accepted.actions
        )

        answer = "Начало ответа " + "подробности " * 120 + "конец ответа"
        response = await push(
            2, text=answer, topic=cfg.topics["claude"], ref=staff_card
        )
        preview = next(a for a in response.actions if a.startswith("replypart:"))
        opened = await push(action=preview)
        assert "Начало ответа" in opened.text
        next_part = next(
            a for a in opened.actions if a.startswith("replypart:") and a.endswith(":1")
        )
        assert "конец ответа" in (await push(action=next_part)).text
        assert (
            await value(store.db, "SELECT body FROM messages WHERE from_staff")
            == answer
        )


async def test_live_catalog_order_and_payment_after_preview(shop):
    """Use the shipped menu and a fake Telegram client, with no catalog override."""
    (home,) = await shop.act(7, text="/start")
    for service in ("claude", "vpn"):
        preview = await tap(shop, 7, home, f"menu:{service}")
        assert not choices(preview, "plan")
        assert not choices(preview, "support")
        cart = await tap(shop, 7, preview, "cart")
        assert not choices(cart, "checkout")
        home = await tap(shop, 7, cart, "home")
    assert not await value(shop.db, "SELECT count(*) FROM orders")
    assert not await value(shop.db, "SELECT count(*) FROM bills")
    order = await purchase(shop, 7, "/menu", "chatgpt")
    assert order.staff.topic == cfg.topics["chatgpt"]
    (payments,) = await shop.act(7, text="/payments")
    assert "ChatGPT" in payments.text
    assert choices(payments, "prequest") == ["prequest:1:1"]
    assert await value(shop.db, "SELECT count(*) FROM bills") == 1
    await shop.act(7, ref=order.client.message_id, action=order.cancel)
    assert await value(shop.db, "SELECT state FROM orders") == "cancelled"
    (updated,) = await shop.act(7, text="/payments")
    assert not choices(updated, "prequest")
    assert not await value(shop.db, "SELECT count(*) FROM customer_payments(7)")
