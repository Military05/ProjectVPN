"""Simulate Telegram forum traffic on a fresh PostgreSQL schema."""

import asyncio
import json
from unittest import IsolatedAsyncioTestCase

from aiogram.types import Update

from application import bind_installation
from group_replies import DraftDecision
from storage import database, row
from telegram_input import handle
from test_bot import bot_test_database, cfg, event, value


class GroupReplies(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.dsn = await self.enterAsyncContext(bot_test_database())
        self.store = await self.enterAsyncContext(database(self.dsn))
        self.db = self.store.db
        self.seq = 100
        await bind_installation(self.store, cfg, 99)
        await self.send(action="menu:chatgpt")
        await self.send(text="Привет")
        self.card = await self.scalar(
            "SELECT sent_id FROM outbox WHERE destination=-100 AND ticket=1"
        )

    async def scalar(self, sql, *args):
        return await value(self.db, sql, *args)

    async def send(self, *args, **kwargs):
        self.seq += 1
        note = await handle(self.store, cfg, event(self.seq, *args, **kwargs))
        await self.flush()
        return note

    async def flush(self):
        await self.db.execute("UPDATE outbox SET sent_id=id WHERE sent_id IS NULL")

    async def anon(self, ref, *, sender=-100, topic=20, text="Добрый день"):
        self.seq += 1
        raw = event(self.seq, 2, text, topic=topic, ref=ref).model_dump(
            exclude_none=True
        )
        raw["message"]["from_user"] = {
            "id": 1087968824,
            "is_bot": True,
            "first_name": "Group",
        }
        raw["message"]["sender_chat"] = {
            "id": sender,
            "type": "supergroup" if sender == -100 else "channel",
        }
        update = Update.model_validate(raw)
        await handle(self.store, cfg, update)
        await handle(self.store, cfg, update)
        await self.flush()
        return await self.scalar("SELECT max(preview) FROM group_drafts")

    async def replies(self):
        return await self.scalar("SELECT count(*) FROM messages WHERE from_staff")

    async def test_native_first_reply_and_parallel_conversations(self):
        self.assertIsNotNone(self.card)
        keyboard = json.loads(
            await self.scalar("SELECT keyboard FROM outbox WHERE id=%s", self.card)
        )
        self.assertEqual(keyboard[0][1], "respond:1")
        self.assertEqual(
            await self.scalar("SELECT payload FROM outbox WHERE id=%s", self.card),
            "@nick · Открыта\n\nПривет",
        )
        await self.send(7, action="support:chatgpt")
        await self.send(7, "second")
        card2 = await self.scalar(
            "SELECT sent_id FROM outbox WHERE ticket=2 AND destination=-100"
        )
        await self.send(2, "First", topic=20, ref=self.card)
        await self.send(2, "Second", topic=20, ref=card2)
        await self.send(3, "More", topic=20, ref=self.card)
        targets = await self.db.execute(
            "SELECT destination FROM outbox WHERE receipt_for IS NOT NULL ORDER BY id"
        )
        self.assertEqual(
            [x["destination"] for x in await targets.fetchall()], [1, 7, 1]
        )
        self.assertEqual(
            await self.scalar("SELECT agent FROM assignments WHERE ticket=1"), 2
        )
        self.assertEqual(await self.replies(), 3)

    async def test_internal_chat_and_channel_never_reach_client(self):
        update = event(800, 2, "internal", topic=20)
        plain = update.message.model_copy(update={"reply_to_message": None})
        await handle(self.store, cfg, update.model_copy(update={"message": plain}))
        await self.anon(self.card, sender=-101)
        await self.anon(self.card, topic=30)
        await self.send(4, "not staff", topic=20, ref=self.card)
        await self.send(2, "unknown", topic=20, ref=9999)
        self.assertEqual(await self.replies(), 0)
        self.assertEqual(await self.scalar("SELECT count(*) FROM assignments"), 0)
        self.assertEqual(await self.scalar("SELECT count(*) FROM group_drafts"), 0)

    async def test_button_opens_inside_topic_legacy_and_new(self):
        for action in ("respond:1", "write:1"):
            await self.send(2, action=action, topic=20, ref=self.card)
            prompt = await row(self.db, "SELECT * FROM outbox ORDER BY id DESC LIMIT 1")
            self.assertEqual(
                (
                    prompt["destination"],
                    prompt["topic"],
                    prompt["group_reply_to"],
                    prompt["group_prompt_for"],
                ),
                (-100, 20, self.card, 2),
            )
            await self.send(3, "not this prompt", topic=20, ref=prompt["sent_id"])
            await self.send(2, "personal reply", topic=20, ref=prompt["sent_id"])
        self.assertEqual(await self.replies(), 2)
        self.assertEqual(
            await self.scalar("SELECT count(*) FROM outbox WHERE destination IN(2,3)"),
            0,
        )

    async def test_hidden_sender_approval_is_bound_and_single_use(self):
        preview = await self.anon(self.card)
        self.assertIsNotNone(preview)
        draft = await row(
            self.db, "SELECT payload,keyboard FROM outbox WHERE id=%s", preview
        )
        self.assertEqual(draft["payload"].splitlines()[0], "Черновик · @nick")
        self.assertEqual(
            json.loads(draft["keyboard"])[0], ["Отправить @nick", "send:1"]
        )
        self.assertEqual(await self.replies(), 0)
        self.assertEqual(
            await self.scalar("SELECT count(*) FROM users WHERE id=1087968824"), 0
        )
        await self.send(4, action="send:1", topic=20, ref=preview)
        await self.send(2, action="send:1", topic=30, ref=preview)
        await self.send(2, action="send:2", topic=20, ref=preview)
        await self.send(2, action="send:1", topic=20, ref=self.card)
        self.assertEqual(await self.replies(), 0)
        async with database(self.dsn) as other:
            notes = await asyncio.gather(
                handle(
                    self.store,
                    cfg,
                    event(900, 2, action="send:1", topic=20, ref=preview),
                ),
                handle(
                    other, cfg, event(901, 3, action="send:1", topic=20, ref=preview)
                ),
            )
        self.assertEqual(
            [note for note in notes if isinstance(note, DraftDecision)],
            ["Ответ для @nick поставлен в очередь."],
        )
        self.assertEqual(await self.replies(), 1)
        self.assertEqual(
            await self.scalar(
                "SELECT count(*) FROM outbox WHERE destination=1 AND payload LIKE '%Добрый день'"
            ),
            1,
        )
        self.assertEqual(
            await self.scalar("SELECT decided_by FROM group_drafts"),
            await self.scalar("SELECT agent FROM assignments"),
        )

    async def test_hidden_prompt_only_requester_and_cancel(self):
        await self.send(2, action="respond:1", topic=20, ref=self.card)
        ref = await self.scalar("SELECT sent_id FROM outbox WHERE group_prompt_for=2")
        preview = await self.anon(ref)
        await self.send(3, action="send:1", topic=20, ref=preview)
        self.assertEqual(await self.replies(), 0)
        note = await self.send(2, action="discard:1", topic=20, ref=preview)
        self.assertIsInstance(note, DraftDecision)
        await self.send(2, action="send:1", topic=20, ref=preview)
        self.assertEqual(
            await self.scalar("SELECT decision FROM group_drafts"), "discard"
        )
        self.assertEqual(await self.replies(), 0)

    async def test_expired_transferred_or_closed_drafts_are_inert(self):
        preview = await self.anon(self.card)
        await self.db.execute(
            "UPDATE group_drafts SET created_at=now()-interval '11 minutes'"
        )
        await self.send(2, action="send:1", topic=20, ref=preview)
        await self.send(2, action="take:1", topic=20, ref=self.card)
        preview = await self.anon(self.card)
        await self.send(2, action="release:1", topic=20, ref=self.card)
        await self.send(3, action="take:1", topic=20, ref=self.card)
        await self.send(2, action="send:1", topic=20, ref=preview)
        preview = await self.anon(self.card)
        await self.send(3, action="finish:1", topic=20, ref=self.card)
        await self.send(3, action="send:1", topic=20, ref=preview)
        self.assertEqual(await self.replies(), 0)
        self.assertEqual(await self.scalar("SELECT closed_by FROM tickets"), 3)
