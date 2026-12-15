"""Family Telegram transport. The TLS session ends at Telegram, never on the relay."""
import asyncio
from ssl import CERT_REQUIRED
from aiogram import Bot as TelegramBot
from aiogram.client.session.aiohttp import AiohttpSession
from aiohttp import BaseConnector, ClientConnectorError

API = "api.telegram.org"
SOCKET = "/opt/family/telegram-api/telegram.sock"

class FamilyTLS(BaseConnector):
    def __init__(self, *, ssl, limit, **kw):
        if ssl.verify_mode != CERT_REQUIRED or not ssl.check_hostname:
            raise ValueError("TLS verification required")
        super().__init__(limit=limit,keepalive_timeout=40)
        self.context = ssl

    async def _create_connection(self,req,traces,timeout):
        if req.url.scheme!="https" or req.host!=API or req.port!=443 or req.proxy:
            raise ValueError("Family only supports the official Telegram API")
        try:
            async with asyncio.timeout(15):
                _,protocol = await self._loop.create_unix_connection(
                    self._factory,SOCKET,ssl=self.context,
                    server_hostname=API,ssl_handshake_timeout=12,ssl_shutdown_timeout=0.75)
                return protocol
        except OSError as exc:
            raise ClientConnectorError(req.connection_key,exc) from exc

def session():
    s=AiohttpSession(limit=10)
    s._connector_type=FamilyTLS
    return s

def Bot(token):
    return TelegramBot(token,session=session())

async def probe():
    s=session()
    try:
        http=await s.create_session()
        for _ in range(2):
            async with http.get("https://api.telegram.org/",allow_redirects=False,timeout=10) as r:
                if r.status not in (200,301,302): raise RuntimeError("Telegram unavailable")
                print("HTTPS Telegram",r.status,"verified",flush=True)
                await r.read()
    finally:
        await asyncio.wait_for(s.close(),5)

if __name__=="__main__":
    asyncio.run(probe())
