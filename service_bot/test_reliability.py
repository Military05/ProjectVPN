import asyncio
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import SendMessage

from application import bind_installation
from delivery import deliver
from storage import database, queue, row
from telegram_input import handle, poll
from test_bot import bot_test_database, cfg, event, prepare_checkout, value


class Scenarios(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        dsn = await self.enterAsyncContext(bot_test_database())
        self.dsn = dsn
        self.store = await self.enterAsyncContext(database(dsn))
        self.db = self.store.db
        self.seq = 0
        self.sent = 0
        await bind_installation(self.store, cfg, 99)

    async def send(self, *args, **kwargs):
        self.sent += 1
        return SimpleNamespace(message_id=self.sent)

    async def flush(self):
        bot = SimpleNamespace(send_message=self.send)
        while await deliver(self.store, bot):
            pass

    async def update(self, *args, reply=None, **kwargs):
        self.seq += 1
        update = event(self.seq, *args, reply=reply, **kwargs)
        return await handle(self.store, cfg, update)

    async def value(self, sql, *params):
        return await value(self.db, sql, *params)

    async def create(self):
        await self.update(action="support:vpn")
        await self.update(text="first")
        await self.flush()

    async def test_take_alert_and_confirmed_delivery_without_thread(self):
        await self.create()
        denied = event(10, 4, action="take:1", topic=30, ref=2)
        accepted = event(11, 2, action="take:1", topic=30, ref=2)
        cb = accepted.callback_query
        msg = cb.message.model_copy(update={"message_thread_id": None})
        accepted = accepted.model_copy(
            update={"callback_query": cb.model_copy(update={"message": msg})}
        )
        bot = SimpleNamespace(
            get_updates=AsyncMock(
                side_effect=[[denied, accepted], StopAsyncIteration()]
            ),
            answer_callback_query=AsyncMock(),
        )
        with self.assertRaises(StopAsyncIteration):
            await poll(self.store, bot, cfg)
        first, second = bot.answer_callback_query.call_args_list
        self.assertTrue(first.kwargs["show_alert"])
        self.assertIn("рабочий аккаунт", first.kwargs["text"])
        self.assertTrue(second.kwargs["show_alert"])
        self.assertIn("Ответить", second.kwargs["text"])
        self.assertEqual(await self.value("SELECT agent FROM assignments"), 2)

    async def test_reply_switches_and_closed_reference_never_falls_back(self):
        await self.create()
        await self.update(2, action="take:1", topic=30, ref=2)
        await self.update(2, "answer", topic=30, ref=2)
        await self.flush()
        ref = self.sent
        await self.update(action="support:claude")
        await self.update(text="second")
        await self.update(text="reply", reply=ref)
        self.assertEqual(
            await self.value("SELECT ticket FROM messages WHERE body='reply'"), 1
        )
        await self.update(action="close:1", ref=ref)
        await self.update(text="new")
        await self.update(text="lost", reply=ref)
        await self.update(text="unknown", reply=999)
        self.assertIn("закрыта", await self.update(action="resume:1", ref=ref))
        self.assertEqual(await self.value("SELECT count(*) FROM messages"), 5)
        self.assertEqual(
            await self.value(
                "SELECT service FROM tickets JOIN messages ON tickets.id=messages.ticket WHERE closed_at IS NULL AND body='new' AND tickets.id<>1"
            ),
            "vpn",
        )

    async def test_poll_menu_and_commit_before_offset(self):
        class EndOfStream(Exception):
            pass

        async def receive(offset, **kwargs):
            if offset is None:
                return [event(1, text="/start"), event(2, action="menu:vpn")]
            self.assertEqual(offset, 3)
            self.assertEqual(await self.value("SELECT count(*) FROM processed"), 2)
            raise EndOfStream

        bot = SimpleNamespace(
            get_updates=receive,
            answer_callback_query=AsyncMock(),
            send_message=AsyncMock(side_effect=self.send),
        )
        with self.assertRaises(EndOfStream):
            await poll(self.store, bot, cfg)
        bot.answer_callback_query.assert_awaited_once()
        await deliver(self.store, bot)
        await deliver(self.store, bot)
        buttons = [
            [
                button.callback_data
                for line in call.kwargs["reply_markup"].inline_keyboard
                for button in line
            ]
            for call in bot.send_message.call_args_list
        ]
        self.assertEqual(
            buttons,
            [
                [
                    "menu:chatgpt",
                    "menu:claude",
                    "menu:vpn",
                    "cart",
                    "orders",
                    "payments",
                ],
                ["noop:vpn", "noop:vpn", "cart", "home"],
            ],
        )

    async def test_prompt_reply(self):
        await self.update(action="support:chatgpt")
        await self.flush()
        await self.update(action="support:vpn")
        await self.update(text="first", reply=1)
        self.assertEqual(await self.value("SELECT service FROM tickets"), "chatgpt")

    async def test_shared_replies_keep_assignment_and_permissions(self):
        await self.create()
        await self.update(3, "/close", topic=30, ref=2)
        await self.update(2, action="take:1", topic=30, ref=2)
        await self.update(4, "outsider", topic=30, ref=2)
        await self.update(3, "wrong topic", topic=10, ref=2)
        await self.update(3, "wrong group", topic=30, ref=2, group=-200)
        await self.update(3, "/close", topic=30, ref=2)
        await self.update(3, "/release", topic=30, ref=2)
        await self.update(3, action="release:1", topic=30, ref=2)
        self.assertEqual(await self.value("SELECT count(*) FROM messages"), 1)
        self.assertEqual(
            await self.value("SELECT agent FROM assignments WHERE ended_at IS NULL"), 2
        )
        self.assertIsNone(await self.value("SELECT closed_at FROM tickets"))

        await self.update(3, "colleague reply", topic=30, ref=2)
        await self.update(2, "owner reply", topic=30, ref=2)
        for reply in ("colleague reply", "owner reply"):
            self.assertEqual(
                await self.value(
                    """SELECT array_agg(destination) FROM outbox
                    WHERE ticket=1 AND destination>0 AND strpos(payload, %s)>0""",
                    reply,
                ),
                [1],
            )
        self.assertEqual(
            await self.value("SELECT agent FROM assignments WHERE ended_at IS NULL"), 2
        )
        await self.update(2, "/close", topic=30, ref=2)
        await self.update(3, "after close", topic=30, ref=2)
        self.assertEqual(await self.value("SELECT count(*) FROM messages"), 3)
        self.assertEqual(await self.value("SELECT closed_by FROM tickets"), 2)

    async def test_handoff_and_revocation(self):
        await self.create()
        await self.update(2, action="take:1", topic=30, ref=2)
        await self.update(3, action="release:1", topic=30, ref=2)
        self.assertEqual(
            await self.value("SELECT agent FROM assignments WHERE ended_at IS NULL"), 2
        )
        await self.update(2, action="release:1", topic=30, ref=2)
        await self.update(3, action="take:1", topic=30, ref=2)
        await self.update(2, "previous owner", topic=30, ref=2)
        await self.update(3, "current owner", topic=30, ref=2)
        self.assertEqual(
            await self.value("SELECT array_agg(sender ORDER BY id) FROM messages"),
            [1, 2, 3],
        )
        await bind_installation(self.store, replace(cfg, agents={2}), 99)
        self.assertIsNone(
            await self.value("SELECT agent FROM assignments WHERE ended_at IS NULL")
        )
        self.assertEqual(
            await self.value(
                "SELECT count(*) FROM assignments WHERE ended_at IS NOT NULL"
            ),
            2,
        )

    async def test_isolation(self):
        await self.create()
        await self.update(7, action="support:vpn")
        await self.update(7, "second client")
        await self.flush()
        await self.update(7, action="close:1", ref=3)
        await self.update(2, action="take:2", topic=30, ref=2)
        other = event(100, 2, action="take:1", topic=30, ref=2, group=-200)
        await handle(self.store, cfg, other)
        self.assertEqual(
            await self.value(
                "SELECT count(*) FROM tickets WHERE closed_at IS NULL AND NOT EXISTS (SELECT 1 FROM assignments WHERE ticket=tickets.id AND ended_at IS NULL)"
            ),
            2,
        )
        await self.update(2, action="take:1", topic=30, ref=2)
        await self.update(2, "private response", topic=30, ref=2)
        self.assertEqual(
            await self.value(
                "SELECT destination FROM outbox WHERE payload LIKE '%private response%'"
            ),
            1,
        )

    async def test_order_race(self):
        await self.update(**await prepare_checkout(self.store, "chatgpt", 200))
        await self.flush()
        card = await self.value(
            "SELECT payload FROM outbox WHERE destination=-100 AND order_id=1"
        )
        self.assertEqual(card.splitlines()[0], "@nick · Заказ · ChatGPT")
        await self.update(action="fulfil:1", ref=2)
        await self.update(2, action="fulfil:1", topic=30, ref=1)
        self.assertEqual(await self.value("SELECT state FROM orders"), "requested")
        async with database(self.dsn) as other:
            answers = await asyncio.gather(
                self.update(action="cancel:1", ref=2),
                handle(other, cfg, event(100, 2, action="fulfil:1", topic=20, ref=1)),
            )
        self.assertEqual(answers.count("Статус заказа обновлён"), 1)
        self.assertIn(
            tuple(
                (await row(self.db, "SELECT state,resolved_by FROM orders")).values()
            ),
            [("cancelled", 1), ("fulfilled", 2)],
        )
        if await self.value("SELECT state FROM orders") == "cancelled":
            await self.update(**await prepare_checkout(self.store, "chatgpt", 300))
            self.assertEqual(await self.value("SELECT count(*) FROM orders"), 2)
        else:
            await self.update(text="/start buy_chatgpt")
            self.assertIn(
                "Подписка активна",
                await self.value("SELECT payload FROM outbox ORDER BY id DESC LIMIT 1"),
            )
            self.assertEqual(await self.value("SELECT count(*) FROM orders"), 1)
            await self.update(**await prepare_checkout(self.store, "claude", 300))
            self.assertEqual(await self.value("SELECT count(*) FROM orders"), 2)

    async def test_atomic_rollback_and_replay(self):
        await self.update(action="support:claude")
        item = event(123, text="one")
        with (
            patch("support.queue", side_effect=RuntimeError),
            self.assertRaises(RuntimeError),
        ):
            await handle(self.store, cfg, item)
        for table in ("tickets", "messages"):
            self.assertEqual(await self.value(f"SELECT count(*) FROM {table}"), 0)
        await asyncio.gather(*(handle(self.store, cfg, item) for _ in range(10)))
        self.assertEqual(await self.value("SELECT count(*) FROM messages"), 1)

    async def test_telegram_text_and_large_id(self):
        uid = 2**50 + 89
        await self.update(uid, action="support:claude")
        await self.update(uid, text="Привет\x00👋", username=None)
        card = await self.value("SELECT payload FROM outbox WHERE destination=-100")
        self.assertEqual(card.splitlines()[0], "User · Открыта")
        await self.update(uid, text="Ещё вопрос")
        self.assertEqual(
            await self.value("SELECT count(*) FROM users WHERE id=%s", uid), 1
        )
        self.assertEqual(
            await self.value("SELECT body FROM messages ORDER BY id LIMIT 1"),
            "Привет\ufffd👋",
        )
        self.assertEqual(await self.value("SELECT count(*) FROM messages"), 2)

    async def test_identity_refresh(self):
        await self.update(text="/start")
        change = event(2, text="/menu", username=None, language="ru")
        await handle(self.store, cfg, change)
        self.assertEqual(
            tuple(
                (
                    await row(self.db, "SELECT username,language_code FROM users")
                ).values()
            ),
            (None, "ru"),
        )

    async def test_binding(self):
        for config, bot in (
            (cfg, 100),
            (replace(cfg, group=-1), 99),
            (replace(cfg, topics={"claude": 20, "chatgpt": 10, "vpn": 30}), 99),
        ):
            with self.assertRaises(RuntimeError):
                await bind_installation(self.store, config, bot)
        with self.assertRaises(ValueError):
            replace(cfg, topics=dict(cfg.topics, vpn=10))

    async def test_rate_limit_and_fifo_per_topic(self):
        for topic in (10, 10, 20):
            await queue(self.db, cfg.group, "test", topic=topic)
        error = TelegramRetryAfter(SendMessage(chat_id=-100, text="test"), "limit", 10)
        bot = SimpleNamespace(send_message=AsyncMock(side_effect=error))
        await deliver(self.store, bot)
        await self.flush()
        self.assertEqual(await self.value("SELECT id FROM outbox WHERE sent_id=1"), 3)
        await self.db.execute("UPDATE outbox SET due=0")
        await asyncio.gather(
            *(
                deliver(self.store, SimpleNamespace(send_message=self.send))
                for _ in range(5)
            )
        )
        self.assertEqual(self.sent, 3)
        self.assertEqual(await self.value("SELECT id FROM outbox WHERE sent_id=2"), 1)

    async def test_failed_alert_does_not_loop(self):
        await self.create()
        await self.update(text="again")
        error = TelegramForbiddenError(
            SendMessage(chat_id=-100, text="test"), "blocked"
        )
        bot = SimpleNamespace(send_message=AsyncMock(side_effect=error))
        with self.assertLogs(level="ERROR"):
            for _ in range(4):
                self.assertTrue(await deliver(self.store, bot))
            self.assertFalse(await deliver(self.store, bot))
        self.assertEqual(
            await self.value("SELECT count(*) FROM outbox WHERE failed IS NOT NULL"), 4
        )
