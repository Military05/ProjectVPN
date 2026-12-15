"""An ephemeral Family administrator and the existing ASGI panel, loopback only."""

import asyncio
import json
import os
import secrets
import socket
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg
import uvicorn
from admin.accounts import manage
from admin.app import create_app
from admin.settings import Settings
from vpn_bridge.client import Endpoint

from . import news
from .telegram import BOT


class StandServer(uvicorn.Server):
    # The enclosing Family runner owns SIGINT/SIGTERM and awaits database shutdown.
    def capture_signals(self):
        return nullcontext()


def write_login(path, origin, user, password):
    with path.open("x") as handle:
        json.dump({"origin": origin, "username": user, "password": password}, handle)


@asynccontextmanager
async def panel(pg):
    endpoint = Endpoint.load(os.environ, admin=True)
    if endpoint is None:
        raise RuntimeError("Stand required")
    user, password = "operator", secrets.token_urlsafe(18)
    with psycopg.connect(pg.dsn("svc_migrate")) as owner:
        manage(owner, "create", user, password)
        news.prepare(owner, BOT)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        origin = f"http://127.0.0.1:{port}"
        cfg = Settings(
            pg.dsn("svc_panel"), origin, ZoneInfo("Europe/Amsterdam"), endpoint, frozenset({user})
        )
        app = create_app(cfg)
        app.state.offline_channel = True
        server = StandServer(
            uvicorn.Config(
                app,
                host="127.0.0.1",
                port=port,
                log_level="error",
                access_log=False,
                proxy_headers=False,
                ws="none",
                timeout_graceful_shutdown=5,
            )
        )
        path = Path("family-login.json")
        async with asyncio.TaskGroup() as tasks:
            task = tasks.create_task(server.serve(sockets=[sock]))
            try:
                async with asyncio.timeout(30):
                    while not server.started:
                        if task.done():
                            raise RuntimeError("Panel did not start")
                        await asyncio.sleep(0.05)
                await asyncio.to_thread(write_login, path, origin, user, password)
                yield
            finally:
                path.unlink(missing_ok=True)
                server.should_exit = True
