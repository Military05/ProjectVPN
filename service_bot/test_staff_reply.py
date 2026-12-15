from dataclasses import replace
from unittest import IsolatedAsyncioTestCase

from application import Event, dispatch
from storage import database, row
from test_bot import bot_test_database, cfg, value


class PrivateStaffReplies(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        dsn = await self.enterAsyncContext(bot_test_database())
        self.store = await self.enterAsyncContext(database(dsn))
        self.db = self.store.db
        self.seq = 0
        await self.send(1, action="support:vpn")
        await self.send(1, text="request")
        await self.send(2, group=True, action="take:1")

    async def send(
        self, uid, *, text=None, group=False, ref=None, action=None, config=cfg
    ):
        self.seq += 1
        e = Event(
            self.seq,
            uid,
            "User",
            cfg.group if group else uid,
            not group,
            topic=30 if group else None,
            reference=2 if group else ref,
            action=action,
            text=text,
        )
        note = await dispatch(self.store, config, e)
        await self.db.execute("UPDATE outbox SET sent_id=id WHERE sent_id IS NULL")
        return note

    async def count_replies(self):
        return await value(self.db, "SELECT count(*) FROM messages WHERE from_staff")

    async def test_reply_by_both_staff_and_thread_link(self):
        await self.send(3, action="support:claude")
        await self.send(2, text="/reply 1 first")
        await self.send(3, text="/reply 1")
        link = await value(
            self.db,
            "SELECT max(sent_id) FROM outbox WHERE destination=3 AND reply_assignment IS NOT NULL",
        )
        self.assertIsNotNone(link)
        prompt = await value(
            self.db, "SELECT payload FROM outbox WHERE sent_id=%s", link
        )
        self.assertEqual(prompt.splitlines()[0], "Ответ для User · VPN")
        await self.send(3, text="second", ref=link)
        self.assertEqual(await self.count_replies(), 2)
        self.assertEqual(
            await value(self.db, "SELECT service FROM selection WHERE user_id=3"),
            "claude",
        )
        self.assertEqual(
            await value(
                self.db,
                "SELECT count(*) FROM outbox WHERE destination=1 AND ticket=1 AND payload LIKE '%second'",
            ),
            1,
        )
        self.assertEqual(
            await value(
                self.db,
                "SELECT count(*) FROM outbox WHERE destination=-100 AND topic=30 AND ticket=1 AND payload LIKE '%second'",
            ),
            1,
        )
        self.assertEqual(
            await value(
                self.db, "SELECT agent FROM assignments WHERE ended_at IS NULL"
            ),
            2,
        )

    async def test_no_access_or_stale_link(self):
        await self.send(3, text="/reply 1")
        link = await value(
            self.db,
            "SELECT max(sent_id) FROM outbox WHERE destination=3 AND reply_assignment IS NOT NULL",
        )
        self.assertIsNotNone(link)
        await self.send(4, text="/reply 1 outsider")
        await self.send(2, text="different staff", ref=link)
        await self.send(3, text="removed", ref=link, config=replace(cfg, agents={2}))
        await self.send(2, group=True, text="/release")
        await self.send(2, text="/reply 1 free")
        await self.send(3, group=True, action="take:1")
        await self.send(3, text="previous assignment", ref=link)
        await self.send(3, group=True, text="/close")
        await self.send(2, text="/reply 1 closed")
        self.assertEqual(await self.count_replies(), 0)

    async def test_staff_member_is_also_customer(self):
        await self.send(3, action="support:chatgpt")
        await self.send(3, text="as customer")
        await self.db.execute("INSERT INTO assignments(ticket,agent) VALUES(2,2)")
        await self.send(3, text="/reply 2 as staff")
        self.assertEqual(await self.count_replies(), 1)
        self.assertTrue(
            (
                await row(
                    self.db, "SELECT from_staff FROM messages WHERE body='as staff'"
                )
            )["from_staff"]
        )
