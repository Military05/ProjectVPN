"""Family side of the Mac simulator. Private Unix socket, four fixed synthetic identities."""

import asyncio
import json
import os
import re
import secrets
import signal
from pathlib import Path

from application import Event
from storage import database, row
from vpn_bridge import cases, checkout, routes
from vpn_bridge.client import BUYERS, Endpoint

from . import news
from .cluster import temporary_cluster
from .panel import panel
from .telegram import BOT, GROUP, STAFF, TOPICS, Telegram, configuration


class Family:
    def __init__(self, bot):
        self.bot = bot
        self.inbox = {}
        self.lock = asyncio.Lock()

    async def unanswered(self, uid):
        async with self.bot.store.transaction() as db:
            return await row(
                db,
                """SELECT t.id, a.sent_id, m.id AS revision
                FROM tickets t
                JOIN LATERAL (SELECT id,from_staff FROM messages
                    WHERE ticket=t.id ORDER BY id DESC LIMIT 1) m ON NOT m.from_staff
                JOIN LATERAL (SELECT sent_id FROM outbox WHERE ticket=t.id
                    AND destination=%s AND topic=%s AND sent_id IS NOT NULL
                    ORDER BY id DESC LIMIT 1) a ON TRUE
                WHERE t.client=%s AND t.service='vpn' AND t.closed_at IS NULL""",
                GROUP,
                TOPICS["vpn"],
                uid,
            )

    async def perform(self, data):
        op, uid = data["op"], data["uid"]
        if type(uid) is not int or uid not in BUYERS:
            raise ValueError("Invalid user")
        note = None
        if op == "notify":
            body, button, callback = data["body"], data["button"], data["callback"]
            if (
                not re.fullmatch(r"ui2:(?:v|t|check:[1-9][0-9]{0,18})", callback)
                or len(body) > 512
                or len(button) > 60
                or cases.PRIVATE.search(body + " " + button)
            ):
                raise ValueError("Invalid notice")
            self.bot.sent += 1
            self.bot.cfg.vpn.notices[uid] = (self.bot.sent, callback)
            self.inbox[uid] = {"id": secrets.token_hex(12), "body": body, "button": button}
            return {"accepted": True}
        if op == "inbox":
            return {"notice": self.inbox.get(uid)}
        if op == "notice":
            if uid not in self.inbox or self.inbox[uid]["id"] != data["value"]:
                raise ValueError("Stale notification")
            reference, action = self.bot.cfg.vpn.notices[uid]
            note = await self.bot.input(uid, data=action, reference=reference)
            if not note:
                self.inbox.pop(uid)
                self.bot.cfg.vpn.notices.pop(uid, None)
        elif op == "start":
            await self.bot.input(uid, text="/start")
        elif op == "callback":
            if data["value"] == news.BUTTON:
                return await news.latest(self.bot.store)
            if data["value"] == "stand:menu":
                await self.bot.input(uid, text="/menu")
            else:
                note = await self.bot.input(uid, data=data["value"])
        elif op == "message":
            value = data["value"]
            if not isinstance(value, str) or len(value) > 400:
                raise ValueError("Invalid message")
            note = await self.bot.input(uid, text=value, photo=data.get("photo") is True)
        elif op == "reply":
            pending = await self.unanswered(uid)
            if not pending or pending["revision"] != data.get("revision"):
                raise ValueError("Stale staff card")
            note = await self.bot.input(
                STAFF,
                reference=pending["sent_id"],
                topic=TOPICS["vpn"],
                text=f"Обращение №{pending['id']} получено. Можете проверить заказ в разделе VPN.",
            )
        elif op == "order":
            number = data["value"]
            if type(number) is not int or not 0 < number < 2**63:
                raise ValueError("Invalid order")
            # A simulator refresh is a read of this actor's order. It cannot confirm another purchase.
            self.bot.counter += 1
            event = Event(self.bot.counter, uid, "Участник", uid, True)
            await routes.resolve(
                self.bot.store, self.bot.cfg, routes.Request(event, f"ui2:check:{number}")
            )
            await self.bot.flush()
        elif op == "counts":
            async with self.bot.store.transaction() as db:
                return await row(
                    db,
                    """SELECT (SELECT count(*) FROM orders) AS orders,
                    (SELECT count(*) FROM vpn_intents WHERE state='linked') AS linked,
                    (SELECT count(*) FROM vpn_intents WHERE state='queued') AS pending""",
                )
        elif op != "read":
            raise ValueError("Unknown request")
        case = await self.unanswered(uid)
        return {
            **self.bot.windows[uid],
            "note": note,
            "case": {"id": case["id"], "revision": case["revision"]} if case else None,
        }

    async def accept(self, reader, writer):
        try:
            async with asyncio.timeout(12):
                data = json.loads(await reader.readline())
                async with self.lock:
                    result = await self.perform(data)
        except Exception as exc:  # noqa: BLE001 - reply with a fixed, sanitized failure at the socket boundary
            # Do not log request content or credentials.
            result = {"error": type(exc).__name__}
        try:
            writer.write(json.dumps(result, ensure_ascii=False).encode() + b"\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()


async def run(pg, endpoint):
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    cfg = configuration(endpoint)
    async with panel(pg), database(pg.dsn()) as store:
        bot = Telegram(store, cfg)
        await bot.start()
        bridge = Family(bot)
        async with asyncio.TaskGroup() as tasks:
            queue = tasks.create_task(checkout.worker(store, cfg))
            links = tasks.create_task(cases.worker(store, cfg))
            channel = tasks.create_task(news.consume(store, BOT))
            async with await asyncio.start_unix_server(bridge.accept, "family.sock", limit=8192):
                await stop.wait()
                queue.cancel()
                links.cancel()
                channel.cancel()


def main():
    os.umask(0o077)
    work = Path.cwd()
    if (
        not work.name.startswith("projectvpn-stand-")
        or work.parent != Path("/tmp").resolve()
        or work.stat().st_uid != os.getuid()
        or work.stat().st_mode & 0o077
        or (work / "family.sock").exists()
        or (work / ".env").exists()
    ):
        raise RuntimeError("Run via the isolated Family launcher")
    endpoint = Endpoint.load(os.environ)
    if endpoint is None:
        raise RuntimeError("The Family stand requires explicit opt-in")
    with temporary_cluster(os.environ["FAMILY_PG_BIN"]) as pg:
        asyncio.run(run(pg, endpoint))


if __name__ == "__main__":
    main()
