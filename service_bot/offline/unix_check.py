"""Critical offline check for the Family host's AF_UNIX-only network policy."""

import asyncio
import os
import secrets
import tempfile
from pathlib import Path
from unittest.mock import patch

from aiohttp import web
from vpn_bridge import client


def require(ok):
    if not ok:
        raise RuntimeError("Unexpected bridge behaviour")


async def verify(work):
    env = {
        "FAMILY_VPN_TRANSPORT": "unix",
        "FAMILY_VPN_BETA": "true",
        "CUSTOMER_MESSAGES_ENABLED": "false",
        "CAPACITY_NOTIFICATIONS_ENABLED": "false",
    }
    # The real units receive disjoint systemd credential directories.
    bot, panel = secrets.token_hex(32), secrets.token_hex(32)
    endpoints = []
    for role, value in (("internal", bot), ("admin", panel)):
        d = work / role
        d.mkdir(mode=0o700)
        key = d / ("vpn." + role)
        key.write_text(value + "\n", encoding="ascii")
        creds = dict(env, CREDENTIALS_DIRECTORY=str(d))
        endpoint = client.Endpoint.load(creds, admin=role == "admin")
        require(endpoint.unix and value not in repr(endpoint))
        endpoints.append(endpoint)
        try:
            client.Endpoint.load(creds, admin=role != "admin")
        except ValueError:
            pass
        else:
            raise RuntimeError("Shared credential")
    require(client.Endpoint.load(dict(env, FAMILY_VPN_BETA="false")) is None)
    uid = client.BUYERS[0]

    async def handle(req):
        admin = req.path == "/admin/pilot/summary"
        if admin:
            ok = (
                req.headers.get("X-Admin-Token") == panel
                and "X-Internal-Api-Key" not in req.headers
                and not req.query
            )
        else:
            ok = (
                req.headers.get("X-Internal-Api-Key") == bot
                and "X-Admin-Token" not in req.headers
                and req.query.get("telegram_id") == str(uid)
            )
        return web.json_response({"scope": "admin" if admin else "bot"}, status=200 if ok else 403)

    app = web.Application()
    app.router.add_get("/admin/pilot/summary", handle)
    app.router.add_get("/bot/dashboard", handle)
    server = web.AppRunner(app, access_log=None)
    await server.setup()
    path = work / "api.sock"
    with patch.object(client, "SOCKET", str(path)):
        try:
            await web.UnixSite(server, str(path)).start()
            async with (
                client.Client(endpoints[0], uid) as user,
                client.Client(endpoints[1]) as staff,
            ):
                require(
                    await user.get("dashboard", telegram_id=client.BUYERS[-1]) == {"scope": "bot"}
                )
                require(await staff.get("pilot/summary") == {"scope": "admin"})
        finally:
            await server.cleanup()
        async with client.Client(endpoints[0], uid) as user:
            try:
                await user.get("dashboard")
            except client.Unavailable:
                return
            raise RuntimeError("Socket failure must not fall back to TCP")


def main():
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix="family-socket-") as directory:
        asyncio.run(verify(Path(directory)))
    print("socket, role separation, disabled mode and outage verified")


if __name__ == "__main__":
    main()
