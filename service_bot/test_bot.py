import asyncio
import json
import os
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from aiogram.types import Update
from psycopg import AsyncConnection, sql
from psycopg.conninfo import make_conninfo

from config import Config
from delivery import deliver
from storage import database, row
from telegram_input import handle

cfg = Config(
    -100,
    {2, 3},
    {"claude": 10, "chatgpt": 20, "vpn": 30},
    {"claude": "Claude", "chatgpt": "ChatGPT", "vpn": "VPN"},
)


def event(
    i,
    uid=1,
    text="hello",
    action=None,
    topic=None,
    ref=1,
    *,
    group=-100,
    username="nick",
    language=None,
    reply=None,
):
    user = {
        "id": uid,
        "first_name": "User",
        "username": username,
        "language_code": language,
        "is_bot": False,
    }
    bot = {"id": 99, "first_name": "Bot", "is_bot": True}
    chat = {"id": group if topic else uid, "type": "supergroup" if topic else "private"}
    base = {"date": 1700000000, "chat": chat, "message_thread_id": topic}
    original = dict(**base, message_id=reply or ref, from_user=bot, text="ticket")
    if action:
        return Update(
            update_id=i,
            callback_query={
                "id": str(i),
                "from_user": user,
                "chat_instance": "x",
                "message": original,
                "data": action,
            },
        )
    return Update(
        update_id=i,
        message=dict(
            **base,
            message_id=i,
            from_user=user,
            text=text,
            reply_to_message=original if topic or reply else None,
        ),
    )


@asynccontextmanager
async def bot_test_database():
    """Only touch a freshly allocated schema, never an existing test instance."""
    dsn = os.environ.get("TEST_DATABASE_URL")
    if not dsn:
        raise unittest.SkipTest(
            "Set TEST_DATABASE_URL to an isolated PostgreSQL test database"
        )
    if dsn == os.environ.get("DATABASE_URL"):
        raise RuntimeError("Use a separate TEST_DATABASE_URL")
    name = "testbot_" + uuid4().hex
    schema = sql.Identifier(name)
    async with await AsyncConnection.connect(dsn, autocommit=True) as db:
        await db.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        try:
            await db.execute(sql.SQL("SET search_path TO {}").format(schema))
            for script in sorted(Path(__file__).with_name("migrations").glob("*.sql")):
                await db.execute(script.read_text(encoding="utf-8"))
            yield make_conninfo(dsn, options=f"-c search_path={name}")
        finally:
            await db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema))


async def value(db, statement, *args):
    record = await row(db, statement, *args)
    return next(iter(record.values())) if record else None


async def prepare_checkout(store, service, start_id, uid=1):
    """Follow actual private buttons, reserving high message IDs for navigation."""

    async def button(prefix):
        message = await row(
            store.db,
            """UPDATE outbox SET sent_id=100000+id
               WHERE id=(SELECT max(id) FROM outbox WHERE destination=%s)
               RETURNING sent_id,keyboard""",
            uid,
        )
        data = next(
            data
            for _, data in json.loads(message["keyboard"])
            if data.startswith(prefix)
        )
        return {"action": data, "ref": message["sent_id"]}

    await handle(store, cfg, event(start_id, uid, text=f"/start buy_{service}"))
    await handle(store, cfg, event(start_id + 1, uid, **await button("plan:")))
    await handle(store, cfg, event(start_id + 2, uid, **await button("add:")))
    return await button("checkout:")


class Tests(unittest.IsolatedAsyncioTestCase):
    async def test_poller_exclusive(self):
        async with bot_test_database() as dsn:
            async with database(dsn) as first, database(dsn) as second:
                await first.lock_poller()
                with self.assertRaises(RuntimeError):
                    await second.lock_poller()
            async with database(dsn) as restarted:
                await restarted.lock_poller()

    async def test_dialogue(self):
        async with bot_test_database() as dsn:
            async with database(dsn) as s:
                await handle(s, cfg, event(1, action="support:vpn"))
                await handle(s, cfg, event(2))
                await handle(s, cfg, event(2))
            async with database(dsn) as s, database(dsn) as other:
                bot = SimpleNamespace(
                    send_message=AsyncMock(
                        side_effect=[SimpleNamespace(message_id=i) for i in range(1, 4)]
                    )
                )
                while await deliver(s, bot):
                    pass
                self.assertEqual(
                    bot.send_message.call_args_list[1].kwargs["message_thread_id"], 30
                )
                for uid, topic in [(4, 30), (2, 10)]:
                    await handle(
                        s,
                        cfg,
                        event(uid + 10, uid, action="take:1", topic=topic, ref=2),
                    )
                owner = (
                    "SELECT agent FROM assignments WHERE ticket=1 AND ended_at IS NULL"
                )
                self.assertIsNone(await value(s.db, owner))
                answers = await asyncio.gather(
                    handle(s, cfg, event(22, 2, action="take:1", topic=30, ref=2)),
                    handle(other, cfg, event(23, 3, action="take:1", topic=30, ref=2)),
                )
                self.assertEqual(answers.count("Заявка закреплена за вами"), 1)
                agent = await value(s.db, owner)
                await asyncio.gather(
                    handle(s, cfg, event(30, 2, "reply A", topic=30, ref=2)),
                    handle(other, cfg, event(31, 3, "reply B", topic=30, ref=2)),
                )
                self.assertEqual(await value(s.db, owner), agent)
                self.assertEqual(
                    await value(
                        s.db,
                        """SELECT array_agg(sender ORDER BY body)
                        FROM messages WHERE ticket=1 AND body LIKE 'reply %'""",
                    ),
                    [2, 3],
                )
                await handle(s, cfg, event(32))
                await handle(s, cfg, event(33, agent, "/close", topic=30, ref=2))
                self.assertIsNone(await value(s.db, owner))
                await handle(s, cfg, event(34))
                self.assertEqual(
                    await value(s.db, "SELECT count(*) FROM messages WHERE ticket=1"), 4
                )
                self.assertEqual(await value(s.db, "SELECT count(*) FROM tickets"), 2)
                self.assertEqual(
                    await value(s.db, "SELECT username FROM users WHERE id=1"), "nick"
                )

    @pytest.mark.usefixtures("full_catalog")
    async def test_sections(self):
        async with bot_test_database() as dsn, database(dsn) as s:
            for i, key in enumerate(cfg.names, start=1):
                checkout = await prepare_checkout(s, key, i * 10, uid=10 + i)
                for j in (3, 4):
                    await handle(s, cfg, event(i * 10 + j, 10 + i, **checkout))
                await handle(s, cfg, event(i * 10 + 5, action=f"support:{key}"))
                await handle(s, cfg, event(i * 10 + 6))
            self.assertEqual(await value(s.db, "SELECT count(*) FROM orders"), 3)
            self.assertEqual(await value(s.db, "SELECT count(*) FROM tickets"), 3)
            bot = SimpleNamespace(send_message=AsyncMock(side_effect=TimeoutError()))
            await deliver(s, bot)
            self.assertGreater(
                await value(
                    s.db,
                    "SELECT due FROM outbox WHERE sent_id IS NULL ORDER BY id LIMIT 1",
                ),
                0,
            )
