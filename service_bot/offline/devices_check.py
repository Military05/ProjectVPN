"""Critical Family guide → support checks using temporary PostgreSQL and a fake Telegram sink."""

import asyncio
import os
import secrets
import sys
from dataclasses import replace
from unittest.mock import patch

from delivery import markup
from storage import database, row
from vpn_bridge import devices
from vpn_bridge.client import Client, Endpoint
from vpn_bridge.private import Delivery

from . import telegram
from .cluster import temporary_cluster


def check(ok):
    if not ok:
        raise RuntimeError("Device support check failed")


async def verify(pg):
    a, b, guest = 1001, 1002, 1003
    endpoint = Endpoint(
        "http://localhost", secrets.token_hex(32), unix=True, members=(a, b), mode="private"
    )
    cfg = replace(
        telegram.configuration(endpoint), agents=frozenset((a, b)), billing_staff=frozenset((a, b))
    )

    async def account(api, route, **kwargs):
        check(route == "family" and api.uid in (a, b))
        return {"active": True, "slot": endpoint.members.index(api.uid) + 1, "online": True}

    async with database(pg.dsn()) as store:
        bot = telegram.Telegram(store, cfg)
        await bot.start()

        def actions(uid):
            return {key for line in bot.windows[uid]["rows"] for _, key in line}

        async def press(uid, action):
            check(action in actions(uid))
            return await bot.input(uid, data=action)

        with patch.object(telegram, "BUYERS", (a, b, guest)), patch.object(Client, "get", account):
            for uid in (a, b, guest):
                await bot.input(uid, text="/start vpn")
            check("ui2:guide" not in actions(guest))
            check(await bot.input(guest, data="ui2:send:ios:connect"))
            await press(a, "ui2:guide")
            for platform in devices.catalog()["platforms"]:
                await press(a, "ui2:guide:" + platform)
                check(len(bot.windows[a]["text"]) <= 1024 and "ui2:key" in actions(a))
                check(("ui2:qr" in actions(a)) == (platform in ("ios", "android")))
                card = devices.page("ui2:guide:" + platform, True)
                buttons = markup(card[1], cover="vpn").inline_keyboard
                check(
                    {i.url for line in buttons for i in line if i.url} == set(devices.URLS.values())
                )
                check(
                    not {"ui2:key", "ui2:qr"}
                    & {v for _, v in devices.page("ui2:guide:" + platform, False)[1]}
                )
                await press(a, "ui2:guide")
            await press(a, "ui2:guide:ios")
            key = await press(a, "ui2:key")
            check(isinstance(key, Delivery) and key.uid == a and key.kind == "key")
            await press(a, "ui2:issue:ios")
            await press(a, "ui2:issue:ios:connect")
            check(not bot.staff and "iOS" in bot.windows[a]["text"])
            await press(a, "ui2:send:ios:connect")
            check(
                len(bot.staff) == 1 and "Устройство · iOS" in next(iter(bot.staff.values()))["text"]
            )
            check(await bot.input(a, data="ui2:send:ios:connect"))
            await bot.input(a, text="/start help_vpn")
            check(any(key.startswith("resume:") for key in actions(a)))
            await press(a, "ui2:issue")
            await press(a, "ui2:issue:ios")
            await press(a, "ui2:issue:ios:connect")
            await press(a, "ui2:send:ios:connect")
            check(len(bot.staff) == 1)
            await press(b, "support:vpn")
            check("ui2:topic:payment" not in actions(b))
            await press(b, "ui2:topic:traffic")
            check(len(bot.staff) == 1)
            await press(b, "ui2:send:traffic")
            check(len(bot.staff) == 2)
            result = await row(
                store.db,
                """SELECT
                (SELECT count(*) FROM tickets WHERE service='vpn' AND closed_at IS NULL) AS tickets,
                (SELECT count(*) FROM messages) AS messages,
                (SELECT count(*) FROM orders) AS orders""",
            )
            check(result == {"tickets": 2, "messages": 2, "orders": 0})


if __name__ == "__main__":
    os.umask(0o077)
    with temporary_cluster(sys.argv[1]) as cluster:
        asyncio.run(verify(cluster))
    print("Five device guides, owner isolation, confirmed support and retry verified offline")
