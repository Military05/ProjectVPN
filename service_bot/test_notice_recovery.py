"""Detached PostgreSQL schemas and simulated Telegram transports only."""

import asyncio
import unittest
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import SendMessage

import payment_reminders as notices
from delivery import deliver
from storage import database, row, rows
from test_bot import bot_test_database, cfg

NINTH = date(2027, 1, 9)
TENTH = NINTH + timedelta(days=1)


class Calendar(unittest.TestCase):
    def test_wall_clock_across_both_dst_changes(self):
        for month, d, utc in [(3, 27, 9), (3, 28, 8), (10, 30, 8), (10, 31, 9)]:
            start = datetime(2027, month, d, utc, tzinfo=UTC)
            for delta, ok in [(-1, False), (0, True), (599, True), (600, False)]:
                instant = start + timedelta(minutes=delta)
                with patch.object(notices, "datetime") as fake:
                    fake.now.side_effect = instant.astimezone
                    self.assertEqual(
                        notices.active_day(cfg), start.date() if ok else None
                    )
        self.assertEqual(notices.statement_cycle(TENTH), NINTH)
        self.assertIsNone(notices.statement_cycle(date(2027, 1, 11)))


class Recovery(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.dsn = await self.enterAsyncContext(bot_test_database())
        self.s = await self.enterAsyncContext(database(self.dsn))
        self.db = self.s.db
        await self.db.execute("""INSERT INTO users(id,first_name,updated_at)
            VALUES(1,'test',now()-interval '1 hour');
            INSERT INTO admins(username,password_hash) VALUES ('operator','unused');
            INSERT INTO outbox(destination,payload,keyboard,cover,sent_id,window_started_at)
            VALUES (1,'menu','[]','home',1,now())""")
        self.bot = SimpleNamespace(
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=101))
        )

    async def bill(self, due, *, promised=None, monthly=False):
        b = await row(
            self.db,
            """INSERT INTO bills(manual_user,manual_service,manual_created_at,request_id)
            VALUES(1,'vpn',now(),gen_random_uuid()) RETURNING id""",
        )
        await self.db.execute(
            """INSERT INTO bill_versions(bill_id,version,admin_id,due_on,promised_on)
            VALUES (%s,1,1,%s,%s)""",
            (b["id"], due, promised),
        )
        await self.db.execute(
            """WITH op AS (
            INSERT INTO finance_operations(request_id,request_hash,admin_id,day,note)
            VALUES(gen_random_uuid(),sha256('test'),1,current_date,'fixture') RETURNING id)
            INSERT INTO bill_quotes SELECT id,%s,10001,'RUB' FROM op""",
            (b["id"],),
        )
        if monthly:
            await self.db.execute(
                """WITH series AS (
                INSERT INTO billing_series(id,customer,service,start_on,first_due,monthly_minor,admin_id)
                VALUES(gen_random_uuid(),1,'vpn',%s,%s,10001,1) RETURNING id)
                INSERT INTO series_bills SELECT id,%s,%s FROM series""",
                (due, due, due, b["id"]),
            )
            await self.db.execute("UPDATE outbox SET sent_id=2 WHERE sent_id IS NULL")
        return b["id"]

    async def send(self, day):
        with patch.object(notices, "active_day", return_value=day):
            return await deliver(self.s, self.bot, cfg)

    async def test_catchup_replaces_old_queue_and_survives_reconnect(self):
        await self.bill(NINTH, monthly=True)
        await self.bill(TENTH + timedelta(days=3))
        self.assertEqual(await notices.schedule(self.s, cfg, NINTH), 1)
        await self.db.execute(
            "UPDATE outbox SET due=1e11 WHERE reminder_on IS NOT NULL"
        )
        async with database(self.dsn) as restarted:
            self.assertEqual(await notices.schedule(restarted, cfg, TENTH), 1)
        self.assertEqual(await notices.schedule(self.s, cfg, TENTH), 0)
        a, b = await rows(
            self.db,
            "SELECT payload,failed FROM outbox WHERE reminder_on IS NOT NULL ORDER BY id",
        )
        self.assertEqual(a["failed"], "ReminderStale")
        self.assertIn("Расчёт на 09.01.2027", b["payload"])
        self.assertIn("Другие платежи", b["payload"])
        self.assertTrue(await self.send(TENTH))
        self.assertFalse(await self.send(TENTH))
        self.bot.send_message.assert_awaited_once()
        self.assertEqual(await notices.schedule(self.s, cfg, TENTH), 0)

    async def test_confirmed_or_retired_report_does_not_replay(self):
        await self.bill(NINTH, monthly=True)
        await notices.schedule(self.s, cfg, NINTH)
        await self.send(NINTH)
        await self.db.execute("""UPDATE outbox SET retired_sent_id=sent_id,sent_id=NULL
            WHERE reminder_on IS NOT NULL""")
        self.assertEqual(await notices.schedule(self.s, cfg, NINTH), 0)
        self.assertEqual(await notices.schedule(self.s, cfg, TENTH), 1)
        msg = await row(
            self.db, "SELECT payload FROM outbox WHERE reminder_on=%s", TENTH
        )
        self.assertNotIn("Расчёт на", msg["payload"])
        self.assertIn("просрочено на 1 день", msg["payload"])
        self.assertEqual(
            await notices.schedule(self.s, cfg, TENTH + timedelta(days=1)), 0
        )

    async def test_uncertain_delivery_is_held_after_timeout(self):
        await self.bill(NINTH, monthly=True)
        await notices.schedule(self.s, cfg, NINTH)
        self.bot.send_message.side_effect = TimeoutError()
        await self.send(NINTH)
        item = await row(
            self.db, "SELECT failed FROM outbox WHERE reminder_on=%s", NINTH
        )
        self.assertEqual(item["failed"], "ReminderUnconfirmed")
        self.assertFalse(await self.send(NINTH))
        self.assertEqual(await notices.schedule(self.s, cfg, NINTH), 0)
        await notices.schedule(self.s, cfg, TENTH)
        msg = await row(
            self.db, "SELECT payload FROM outbox WHERE reminder_on=%s", TENTH
        )
        self.assertNotIn("Расчёт на", msg["payload"])
        self.bot.send_message.assert_awaited_once()

    async def test_cancel_mid_send_and_restart(self):
        await self.bill(TENTH)
        await notices.schedule(self.s, cfg, TENTH)
        event = asyncio.Event()

        async def pending(*args, **kwargs):
            event.set()
            await asyncio.Event().wait()

        self.bot.send_message.side_effect = pending
        task = asyncio.create_task(self.send(TENTH))
        await asyncio.wait_for(event.wait(), 3)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        async with database(self.dsn) as restarted:
            self.assertEqual(await notices.schedule(restarted, cfg, TENTH), 0)
            self.assertFalse(await deliver(restarted, self.bot, cfg))
            state = await row(
                restarted.db, "SELECT failed FROM outbox WHERE reminder_on=%s", TENTH
            )
            self.assertEqual(state["failed"], "ReminderUnconfirmed")
        self.bot.send_message.assert_awaited_once()

    async def test_deferred_paid_and_retry_after(self):
        await self.bill(NINTH, promised=date(2027, 1, 20))
        self.assertEqual(await notices.schedule(self.s, cfg, NINTH), 0)
        day = date(2027, 1, 17)
        await notices.schedule(self.s, cfg, day)
        self.bot.send_message.side_effect = TelegramRetryAfter(
            SendMessage(chat_id=1, text="fixture"), "limit", 5
        )
        await self.send(day)
        state = await row(
            self.db, "SELECT failed,due,attempts FROM outbox WHERE reminder_on=%s", day
        )
        self.assertIsNone(state["failed"])
        self.assertGreater(state["due"], 0)
        self.assertEqual(state["attempts"], 1)
        await self.db.execute("""INSERT INTO bill_versions(bill_id,version,admin_id,due_on,promised_on,paid_on)
            VALUES (1,2,1,'2027-01-09','2027-01-20','2027-01-17');
            UPDATE outbox SET due=0 WHERE reminder_on IS NOT NULL""")
        await self.send(day)
        self.bot.send_message.assert_awaited_once()
        state = await row(
            self.db, "SELECT failed FROM outbox WHERE reminder_on=%s", day
        )
        self.assertEqual(state["failed"], "ReminderStale")
        self.assertIsNone(await notices.snapshot(self.db, cfg, 1, day))

    async def test_installment_balances_and_only_relevant_offsets(self):
        await self.bill(NINTH)
        await self.db.execute("""INSERT INTO installment_requests(bill_id,revision,preview,decision,decided_at,admin_id)
            VALUES(1,1,1,'approved',now(),1);
            INSERT INTO installment_parts VALUES(1,1,'2027-01-15',4000),(1,2,'2027-01-20',6001)""")
        self.assertIsNone(await notices.snapshot(self.db, cfg, 1, NINTH))
        for offset in (4, 3, 2, 1, 0, -1, -2):
            day = date(2027, 1, 15) - timedelta(days=offset)
            view = await notices.snapshot(self.db, cfg, 1, day)
            if offset in (3, 1, 0, -1):
                self.assertIn("часть 1", view[0])
                self.assertIn("40 RUB", view[0])
            elif offset != -2:
                self.assertIsNone(view)
        await self.db.execute("""WITH op AS (
            INSERT INTO finance_operations(request_id,request_hash,admin_id,day,note)
            VALUES(gen_random_uuid(),sha256('payment'),1,current_date,'fixture') RETURNING id)
            INSERT INTO finance_entries(operation_id,kind,amount_minor,bill_id,prior_version)
            SELECT id,'payment',4000,1,1 FROM op""")
        self.assertIsNone(await notices.snapshot(self.db, cfg, 1, date(2027, 1, 15)))
        view = await notices.snapshot(self.db, cfg, 1, date(2027, 1, 20))
        self.assertIn("часть 2", view[0])
        self.assertIn("60,01 RUB", view[0])
