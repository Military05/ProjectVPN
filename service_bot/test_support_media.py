"""Telegram photo routing on a disposable schema, with local outbox receipts."""

import json
from itertools import count
from unittest import IsolatedAsyncioTestCase

from aiogram.types import Update

from application import bind_installation
from storage import database, row, rows
from telegram_input import handle
from test_bot import bot_test_database, cfg, event, value


class SupportMedia(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        dsn = await self.enterAsyncContext(bot_test_database())
        self.store = await self.enterAsyncContext(database(dsn))
        self.db = self.store.db
        self.seq = count(100)
        await bind_installation(self.store, cfg, 99)
        await self.send(7, text="/start help_chatgpt")
        await self.send(7, photo="customer_image", caption="Ошибка на экране")
        self.card = await row(
            self.db,
            """SELECT ticket,topic,sent_id,payload FROM outbox
            WHERE destination=%s AND photo_id='customer_image'""",
            cfg.group,
        )
        assert self.card and self.card["topic"] == cfg.topics["chatgpt"]
        assert "Ошибка на экране" in self.card["payload"]

    async def send(self, uid, *, photo=None, caption=None, anonymous=False, **fields):
        update = event(next(self.seq), uid, **fields)
        if photo:
            data = update.model_dump(exclude_none=True)
            msg = data["message"]
            msg.pop("text", None)
            msg["caption"] = caption
            msg["photo"] = [
                {
                    "file_id": fid,
                    "file_unique_id": "unique_" + fid,
                    "width": n,
                    "height": n,
                }
                for fid, n in (("thumbnail", 80), (photo, 800))
            ]
            if anonymous:
                msg["from_user"] = {
                    "id": 1087968824,
                    "is_bot": True,
                    "first_name": "Group",
                }
                msg["sender_chat"] = {"id": cfg.group, "type": "supergroup"}
            update = Update.model_validate(data)
        await handle(self.store, cfg, update)
        await self.db.execute(
            """UPDATE outbox SET sent_id=id WHERE sent_id IS NULL
            AND retired_sent_id IS NULL AND failed IS NULL"""
        )

    async def latest(self, uid=7):
        return await row(
            self.db,
            """SELECT sent_id,payload,keyboard,photo_id FROM outbox
            WHERE destination=%s ORDER BY id DESC LIMIT 1""",
            uid,
        )

    async def test_current_photo_is_visible_without_customer_history(self):
        await self.send(
            2,
            topic=20,
            ref=self.card["sent_id"],
            photo="staff_image",
            caption="Вот пример",
        )
        reply = await self.latest()
        assert reply["photo_id"] == "staff_image" and "Вот пример" in reply["payload"]
        assert not any(
            action.startswith(("dialog", "archive"))
            for _, action in json.loads(reply["keyboard"])
        )
        for old_action in (
            "dialogs",
            "dialog:chatgpt",
            "dialog:chatgpt:1:0",
            "archive:dialogs:1:0",
        ):
            await self.send(7, ref=reply["sent_id"], action=old_action)
            assert await self.latest() == reply
        await self.send(8, text="/start help_chatgpt")
        await self.send(8, action="replypart:2:0", ref=reply["sent_id"])
        assert not await value(
            self.db, "SELECT 1 FROM outbox WHERE destination=8 AND photo_id IS NOT NULL"
        )

    async def test_anonymous_photo_needs_one_authenticated_approval(self):
        await self.send(
            2, topic=20, ref=self.card["sent_id"], photo="draft_image", anonymous=True
        )
        preview = await self.latest(cfg.group)
        assert preview["photo_id"] == "draft_image"
        confirm = {"topic": 20, "ref": preview["sent_id"], "action": "send:1"}
        await self.send(8, **confirm)
        assert not await value(self.db, "SELECT 1 FROM messages WHERE from_staff")
        await self.send(2, **confirm)
        await self.send(3, **confirm)
        assert await rows(
            self.db, "SELECT sender,photo_id FROM messages WHERE from_staff"
        ) == [{"sender": 2, "photo_id": "draft_image"}]
        assert await rows(
            self.db,
            "SELECT destination FROM outbox WHERE destination>0 AND photo_id='draft_image'",
        ) == [{"destination": 7}]

    async def test_unrelated_photos_never_enter_support_history(self):
        ref = self.card["sent_id"]
        await self.send(2, topic=30, ref=ref, photo="wrong_topic")
        await self.send(8, topic=20, ref=ref, photo="stranger")
        await self.send(2, topic=20, group=-101, ref=ref, photo="wrong_group")
        await self.send(2, topic=20, ref=9999, photo="wrong_message")
        assert await rows(self.db, "SELECT photo_id FROM messages") == [
            {"photo_id": "customer_image"}
        ]
        assert not await value(
            self.db,
            """SELECT 1 FROM outbox WHERE photo_id IS NOT NULL
            AND photo_id<>'customer_image'""",
        )

    async def test_close_only_retires_group_cards_after_summary_and_keeps_history(self):
        ref = self.card["sent_id"]
        await self.send(2, topic=20, ref=ref, photo="staff_image", caption="Ответ")
        await self.send(2, topic=20, ref=ref, action="finish:1")
        summary = await self.latest(cfg.group)
        assert ["История", "thread:1"] in json.loads(summary["keyboard"])
        assert await value(self.db, "SELECT 1 FROM staff_cleanup WHERE entry=%s", ref)
        assert not await value(
            self.db,
            "SELECT 1 FROM staff_cleanup c JOIN outbox o ON c.entry=o.id WHERE o.destination>0 OR o.ticket_summary",
        )
        await self.send(2, topic=20, ref=summary["sent_id"], action="thread:1")
        latest = await self.latest(cfg.group)
        assert latest["photo_id"] == "staff_image" and "Ответ" in latest["payload"]
        earlier = next(
            b for _, b in json.loads(latest["keyboard"]) if b.endswith(":1:0")
        )
        await self.send(3, topic=20, ref=latest["sent_id"], action=earlier)
        assert await self.latest(cfg.group) == latest
        await self.send(2, topic=20, ref=latest["sent_id"], action=earlier)
        first = await self.latest(cfg.group)
        assert first["photo_id"] == "customer_image"
        await self.send(2, topic=20, ref=first["sent_id"], action="thread:1:hide")
        assert await value(
            self.db, "SELECT 1 FROM staff_cleanup WHERE entry=%s", first["sent_id"]
        )
        assert (
            await value(
                self.db, "SELECT count(*) FROM messages WHERE photo_id IS NOT NULL"
            )
            == 2
        )
