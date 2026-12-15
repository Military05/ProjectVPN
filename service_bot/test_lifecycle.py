"""Tests use fake Telegram transports and throwaway PostgreSQL schemas only."""

import asyncio
import json
import os
import signal
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import httpx
import psycopg
import pytest

import main
from admin.app import create_app
from admin.settings import Settings
from lifecycle import Runtime, sleep, tick
from storage import database
from telegram_input import poll
from test_bot import bot_test_database, cfg, event, value

pytestmark = pytest.mark.asyncio


async def test_stop_drains_one_operation_without_acknowledging_another(tmp_path):
    runtime = Runtime(tmp_path / "status.json")
    running = asyncio.Event()
    complete = []

    async def handle(store, cfg, update):
        running.set()
        await asyncio.sleep(0.03)
        complete.append(update.update_id)

    async def idle():
        while tick():
            await sleep(60)

    bot = SimpleNamespace(get_updates=AsyncMock(return_value=[event(1), event(2)]))
    with runtime.activate(signals=False), patch("telegram_input.handle", handle):
        task = asyncio.create_task(
            runtime.workers({"poll": poll(None, bot, cfg), "payments": idle()})
        )
        await asyncio.wait_for(running.wait(), 1)
        assert runtime.data["poll"] > 0 and not runtime.data["update"]
        runtime.shutdown()
        await asyncio.wait_for(task, 1)
    assert complete == [1]
    assert bot.get_updates.await_count == 1
    assert runtime.data["update"] > 0
    status = json.loads(runtime.path.read_text())
    assert status["workers"]["payments"] > 0
    assert status["state"] == "stopping"


async def test_get_updates_recovery_does_not_advance_on_timeout():
    runtime = Runtime()
    calls = []

    async def get_updates(offset, **kwargs):
        calls.append(offset)
        if len(calls) < 3:
            raise TimeoutError()
        if len(calls) == 3:
            return [SimpleNamespace(update_id=20, callback_query=None)]
        raise StopAsyncIteration()

    with (
        runtime.activate(signals=False),
        patch("telegram_input.sleep", new_callable=AsyncMock) as delay,
        patch("telegram_input.handle", new_callable=AsyncMock),
        pytest.raises(StopAsyncIteration),
    ):
        await poll(None, SimpleNamespace(get_updates=get_updates), cfg)
    assert [item.args[0] for item in delay.await_args_list] == [2, 4]
    assert calls == [None, None, None, 21]
    assert runtime.data["poll"] > 0
    assert runtime.data["update"] > 0


async def test_worker_failure_stops_peers():
    runtime = Runtime()
    blocked = asyncio.Event()
    cleanup = asyncio.Event()

    async def blocked_worker():
        try:
            blocked.set()
            await asyncio.sleep(60)
        finally:
            cleanup.set()

    async def fail():
        await blocked.wait()
        raise RuntimeError("worker stopped")

    with (
        runtime.activate(signals=False),
        pytest.raises(RuntimeError, match="worker stopped"),
    ):
        await runtime.workers({"delivery": blocked_worker(), "cards": fail()})
    assert cleanup.is_set()


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
async def test_signal_releases_blocked_long_poll(signum):
    child = """import asyncio
from types import SimpleNamespace
from lifecycle import Runtime
from telegram_input import poll

async def blocked(**kwargs):
    print('ready',flush=True)
    await asyncio.sleep(60)

async def run():
    runtime=Runtime()
    with runtime.activate():
        await runtime.workers({'poll':poll(None, SimpleNamespace(get_updates=blocked),None)})
    assert runtime.stop.is_set()

asyncio.run(run())"""
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-B",
        "-c",
        child,
        cwd=Path(__file__).parent,
        stdout=asyncio.subprocess.PIPE,
        env={"PATH": os.defpath},
    )
    try:
        assert await asyncio.wait_for(proc.stdout.readline(), 20) == b"ready\n"
        proc.send_signal(signum)
        assert await asyncio.wait_for(proc.wait(), 3) == 0
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


async def test_deadline_rolls_back_unfinished_transaction_and_releases_lock():
    async with bot_test_database() as dsn:
        runtime = Runtime()
        ready = asyncio.Event()
        async with database(dsn) as store:
            await store.lock_poller()

            async def write():
                async with store.transaction() as db:
                    await db.execute("INSERT INTO processed(id) VALUES(100)")
                    ready.set()
                    await asyncio.sleep(60)

            with (
                runtime.activate(signals=False),
                patch("lifecycle.DRAIN_SECONDS", 0.05),
            ):
                task = asyncio.create_task(runtime.workers({"delivery": write()}))
                await asyncio.wait_for(ready.wait(), 3)
                runtime.shutdown()
                await asyncio.wait_for(task, 3)
            assert await value(store.db, "SELECT count(*) FROM processed") == 0
        async with database(dsn) as second:
            await second.lock_poller()


async def test_lost_postgres_session_reacquires_lock_before_polling():
    async with bot_test_database() as dsn:
        runtime = Runtime()
        original = database
        sessions = []

        @asynccontextmanager
        async def track_session(url):
            async with original(url) as store:
                sessions.append(store)
                yield store

        class FakeBot:
            def __init__(self, *args):
                self.id = 99

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

            async def get_me(self, **kwargs):
                return SimpleNamespace(id=self.id)

            async def get_chat(self, *args, **kwargs):
                return SimpleNamespace(is_forum=True)

            async def get_updates(self, **kwargs):
                await asyncio.sleep(60)

        async def disconnect(store, bot, config):
            if len(sessions) == 1:
                await store.db.close()
                raise psycopg.OperationalError("test disconnect")
            assert sessions[0].db.closed
            async with original(dsn) as competitor:
                with pytest.raises(RuntimeError, match="другой экземпляр"):
                    await competitor.lock_poller()
            runtime.shutdown()

        fake_env = {
            "BOT_TOKEN": "dummy",
            "STAFF_IDS": "2,3",
            "STAFF_GROUP_ID": "-100",
            "CHATGPT_TOPIC": "20",
            "VPN_TOPIC": "30",
            "CLAUDE_TOPIC": "10",
            "BILLING_STAFF_IDS": "2",
            "DATABASE_URL": dsn,
        }

        async def idle(*_):
            await sleep(60)

        with (
            runtime.activate(signals=False),
            patch.object(main, "database", track_session),
            patch.object(main, "Bot", FakeBot),
            patch.object(main, "sender", disconnect),
            patch.object(main, "RETRY_SECONDS", (0.01,)),
            patch.object(main, "news_sender", idle),
            patch.object(main.payment_reminders, "worker", idle),
            patch.object(main.staff_cleanup, "worker", idle),
            patch.object(main.staff_card_edits, "worker", idle),
            patch.object(main.staff_reminders, "worker", idle),
        ):
            await asyncio.wait_for(main.supervise(fake_env, runtime), 5)
        assert len(sessions) == 2
        assert all(store.db.closed for store in sessions)


async def test_panel_health_uses_database_and_closes_pool():
    async with bot_test_database() as dsn:
        origin = "http://127.0.0.1:8765"
        app = create_app(Settings(dsn, origin, ZoneInfo("Europe/Amsterdam")))
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=origin
            ) as client,
        ):
            good = await client.get("/api/healthz")
            assert good.status_code == 200 and good.json() == {"ok": True}
            with patch.object(
                app.state.pool,
                "connection",
                side_effect=psycopg.OperationalError("private"),
            ):
                bad = await client.get("/api/healthz")
                assert bad.status_code == 503 and bad.json() == {"ok": False}
            assert (await client.get("/api/healthz")).status_code == 200
        assert app.state.pool.closed


async def test_all_bot_workers_start_and_stop_on_sigterm(tmp_path):
    """Run the real supervisor and workers against a new schema, no external I/O."""
    child = """import asyncio,os
from types import SimpleNamespace
import main

class FakeBot:
    id=99
    def __init__(self,token):
        assert token=='dummy'
    async def __aenter__(self):
        return self
    async def __aexit__(self,*args):
        print('closed',flush=True)
    async def get_me(self,**kwargs):
        return self
    async def get_chat(self,*args,**kwargs):
        return SimpleNamespace(is_forum=True)
    async def get_updates(self,**kwargs):
        if not hasattr(self,'started'):
            self.started=True
            return []
        print('ready',flush=True)
        await asyncio.sleep(60)

main.load_dotenv=lambda *args,**kwargs:None
main.Bot=FakeBot
asyncio.run(main.main())
"""
    async with bot_test_database() as dsn:
        path = tmp_path / "heartbeat.json"
        env = {
            "PATH": os.defpath,
            "BOT_TOKEN": "dummy",
            "STAFF_IDS": "2,3",
            "STAFF_GROUP_ID": "-100",
            "CHATGPT_TOPIC": "20",
            "VPN_TOPIC": "30",
            "CLAUDE_TOPIC": "10",
            "BILLING_STAFF_IDS": "2",
            "DATABASE_URL": dsn,
            "FAMILY_HEARTBEAT_PATH": str(path),
        }
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-B",
            "-c",
            child,
            cwd=Path(__file__).parent,
            stdout=asyncio.subprocess.PIPE,
            env=env,
        )
        try:
            assert await asyncio.wait_for(proc.stdout.readline(), 20) == b"ready\n"
            async with database(dsn) as check:
                with pytest.raises(RuntimeError, match="другой экземпляр"):
                    await check.lock_poller()
            proc.send_signal(signal.SIGTERM)
            assert await asyncio.wait_for(proc.wait(), 8) == 0
            assert await proc.stdout.readline() == b"closed\n"
            status = json.loads(path.read_text())
            assert status["state"] == "stopping"
            assert status["poll"] > 0
            assert set(status["workers"]) == {
                "delivery",
                "cards",
                "cleanup",
                "staff",
                "payments",
                "news",
            }
            assert min(status["workers"].values()) > 0
            async with database(dsn) as check:
                await check.lock_poller()
                assert await value(check.db, "SELECT count(*) FROM outbox") == 0
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
