import json
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock

from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMessage, SetMessageReaction
from aiogram.types import ForceReply

from application import bind_installation
from delivery import deliver, markup, message_options
from storage import database, queue
from test_bot import bot_test_database, cfg, value


class GroupLayout(TestCase):
    def test_staff_buttons_compact_only_on_group_ticket(self):
        actions = [("Ответить", "write:1"), ("Взять", "take:1"), ("Закрыть", "close:1")]
        item = {
            "destination": cfg.group,
            "payload": "client",
            "ticket": 1,
            "keyboard": json.dumps(actions),
            "group_reply_to": None,
            "group_prompt_for": None,
        }
        _, group = message_options(item)
        self.assertEqual(group["reply_markup"], markup(actions, compact=True))
        self.assertEqual(
            [len(r) for r in group["reply_markup"].inline_keyboard], [2, 1]
        )
        for overrides in ({"ticket": None}, {"destination": 1}):
            _, other = message_options(item | overrides)
            self.assertEqual(
                [len(r) for r in other["reply_markup"].inline_keyboard], [1, 1, 1]
            )


class GroupDelivery(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        dsn = await self.enterAsyncContext(bot_test_database())
        self.store = await self.enterAsyncContext(database(dsn))
        self.db = self.store.db
        await bind_installation(self.store, cfg, 99)
        await self.db.execute(
            "INSERT INTO users (id,first_name) VALUES (1,'Client'),(2,'Agent')"
        )
        await self.db.execute("INSERT INTO tickets (client,service) VALUES (1,'vpn')")
        self.bot = SimpleNamespace(
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=7)),
            set_message_reaction=AsyncMock(),
        )

    async def test_selective_prompt_in_original_topic(self):
        await queue(
            self.db,
            cfg.group,
            "@client <b>x</b> & @another_agent",
            topic=30,
            ticket=1,
            group_prompt_for=2,
            group_reply_to=123,
        )
        await deliver(self.store, self.bot)
        sent = self.bot.send_message.await_args
        self.assertEqual(sent.args[0], cfg.group)
        self.assertIn('href="tg://user?id=2"', sent.args[1])
        self.assertIn("&lt;b&gt;x&lt;/b&gt; &amp;", sent.args[1])
        self.assertNotIn("@another_agent", sent.args[1])
        self.assertEqual(sent.kwargs["parse_mode"], "HTML")
        self.assertEqual(sent.kwargs["message_thread_id"], 30)
        self.assertEqual(sent.kwargs["reply_parameters"].message_id, 123)
        self.assertTrue(sent.kwargs["reply_parameters"].allow_sending_without_reply)
        self.assertIsInstance(sent.kwargs["reply_markup"], ForceReply)
        self.assertTrue(sent.kwargs["reply_markup"].selective)
        self.bot.set_message_reaction.assert_not_awaited()

    async def test_prompt_failure_does_not_notify_customer(self):
        await queue(
            self.db,
            cfg.group,
            "@client",
            topic=30,
            ticket=1,
            group_prompt_for=2,
            group_reply_to=123,
        )
        self.bot.send_message.side_effect = TelegramBadRequest(
            SendMessage(chat_id=cfg.group, text="@client"), "failure"
        )
        with self.assertLogs(level="ERROR"):
            await deliver(self.store, self.bot)
        self.assertFalse(await deliver(self.store, self.bot))
        self.assertEqual(
            await value(self.db, "SELECT count(*) FROM outbox WHERE destination=1"), 0
        )

    async def test_reaction_after_commit_and_no_retry_on_reaction_failure(self):
        # A checkmark/reaction acknowledges Telegram acceptance, not customer read status.
        async def rejected(**kwargs):
            self.assertFalse(self.store.lock.locked())
            self.assertEqual(await value(self.db, "SELECT sent_id FROM outbox"), 7)
            self.assertEqual(kwargs["chat_id"], cfg.group)
            self.assertEqual(kwargs["message_id"], 123)
            self.assertEqual(kwargs["reaction"][0].emoji, "👍")
            raise TelegramBadRequest(
                SetMessageReaction(chat_id=cfg.group, message_id=123),
                "reactions disabled",
            )

        self.bot.set_message_reaction.side_effect = rejected
        await queue(self.db, 1, "reply", ticket=1, receipt_for=123)
        self.assertTrue(await deliver(self.store, self.bot))
        self.assertFalse(await deliver(self.store, self.bot))
        self.bot.send_message.assert_awaited_once()
        self.bot.set_message_reaction.assert_awaited_once()

    async def test_failed_client_send_never_gets_delivery_reaction(self):
        await queue(self.db, 1, "reply", ticket=1, receipt_for=123)
        self.bot.send_message.side_effect = TelegramBadRequest(
            SendMessage(chat_id=1, text="reply"), "failure"
        )
        with self.assertLogs(level="ERROR"):
            await deliver(self.store, self.bot)
        self.bot.set_message_reaction.assert_not_awaited()
        self.assertEqual(
            await value(
                self.db,
                "SELECT payload FROM outbox WHERE destination=%s AND topic=30",
                cfg.group,
            ),
            "Client · Заявка\nСообщение клиенту не доставлено.",
        )

    async def test_no_reaction_api_on_lightweight_bot(self):
        await queue(self.db, 1, "reply", ticket=1, receipt_for=123)
        bot = SimpleNamespace(send_message=self.bot.send_message)
        self.assertTrue(await deliver(self.store, bot))
        self.assertFalse(await deliver(self.store, bot))
