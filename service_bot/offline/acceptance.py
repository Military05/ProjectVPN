"""Fault injection for --family-check only. Use the actual API and a new consumer connection."""

import asyncio
from unittest.mock import patch

from storage import database
from vpn_bridge import checkout
from vpn_bridge.client import Client, Unavailable

from .server import main


def check():
    lost = asyncio.Event()
    post, worker = Client.post, checkout.worker

    async def lose_first_result(api, path, **body):
        result = await post(api, path, **body)
        if path == "orders" and not lost.is_set():
            # The order and its payment already exist. Only the HTTP acknowledgement is lost.
            lost.set()
            raise Unavailable()
        return result

    async def replacement(store, cfg):
        await lost.wait()
        async with database(store.db.info.dsn) as next_session:
            await worker(next_session, cfg)

    with (
        patch.object(Client, "post", lose_first_result),
        patch.object(checkout, "worker", replacement),
    ):
        main()


if __name__ == "__main__":
    check()
