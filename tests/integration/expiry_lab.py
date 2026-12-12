"""Stateful local XUI model used by the PostgreSQL delivery tests."""
from __future__ import annotations

import asyncio
import json
from functools import partial
from types import SimpleNamespace

import httpx

from shop_bot.infrastructure.persistence.sqlalchemy.uow import SqlAlchemyUnitOfWork

TELEGRAM_ID = 700000101


class PanelModel:
    """Capture expiryTime from the actual adapter, independently of PostgreSQL."""

    def __init__(self, clock, delayed: bool) -> None:
        self.clock = clock
        self.clients = {}
        self.writes = []
        self.unexpected = []
        self.updating = asyncio.Event()
        self.resume_update = asyncio.Event()
        self.resume_update.set()
        self.offline = False
        self.reads = 0
        self.pending = asyncio.Event()
        self.release = asyncio.Event()
        if not delayed:
            self.release.set()

    async def handle(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "panel.invalid"
        path = request.url.path
        if request.method == "POST" and path == "/login":
            return httpx.Response(200, json={"success": True})
        if request.method == "GET" and path == "/panel/api/inbounds/get/1":
            self.reads += 1
            if self.offline:
                raise httpx.ReadTimeout("local model offline")
            inbound = {"id": 1, "settings": {"clients": list(self.clients.values())}}
            return httpx.Response(200, json={"success": True, "obj": inbound})
        if request.method == "POST" and path == "/panel/api/inbounds/addClient":
            payload = json.loads(request.content)
            assert payload["id"] == 1
            client, = json.loads(payload["settings"])["clients"]
            assert client["id"] not in self.clients
            self.clients[client["id"]] = client
            self.writes.append({"time": self.clock(), "action": "create", **client})
            self.pending.set()
            await asyncio.wait_for(self.release.wait(), timeout=8)
            return httpx.Response(200, json={"success": True})
        if request.method == "POST" and path.startswith("/panel/api/inbounds/updateClient/"):
            payload = json.loads(request.content)
            assert payload["id"] == 1
            client, = json.loads(payload["settings"])["clients"]
            assert path.rsplit("/", 1)[-1] == client["id"]
            self.updating.set()
            await asyncio.wait_for(self.resume_update.wait(), timeout=8)
            original = self.clients[client["id"]]
            assert client == {**original, "expiryTime": client["expiryTime"]}
            assert client["expiryTime"] != original["expiryTime"]
            self.clients[client["id"]] = client
            self.writes.append({"time": self.clock(), "action": "update", **client})
            return httpx.Response(200, json={"success": True})
        if request.method == "POST" and path.startswith("/panel/api/inbounds/1/delClient/"):
            client = self.clients.pop(path.rsplit("/", 1)[-1], None)
            if client is None:
                return httpx.Response(404, json={"success": False})
            self.writes.append({"time": self.clock(), "action": "revoke", **client})
            return httpx.Response(200, json={"success": True})
        self.unexpected.append(f"{request.method} {path}")
        raise AssertionError(f"Unexpected panel operation {request.method} {path}")


def _local_http(module, transport, monkeypatch) -> None:
    # Patch just this module's transport. All requests stay in the test process.
    client = partial(httpx.AsyncClient, transport=transport, trust_env=False)
    monkeypatch.setattr(module, "httpx", SimpleNamespace(AsyncClient=client, HTTPStatusError=httpx.HTTPStatusError))


async def _seed(engine, settings, via_agent, user_id):
    async with SqlAlchemyUnitOfWork(engine) as uow:
        assert await uow.users.claim_telegram_id_contact(user_id, TELEGRAM_ID)
        tariff = await uow.admin.create_tariff("30 days", 9900, "RUB", 30, None)
        server = await uow.servers.create_server("test", "example.invalid")
        node_id = None
        if via_agent:
            node = await uow.nodes.create_node(
                node_key=settings.node_agent_node_key, display_name="Test", api_base_url="https://agent.invalid",
            )
            node_id = node["node_id"]
            await uow.nodes.create_credential(
                node_id=node_id, key_id=settings.node_agent_key_id, shared_secret=settings.node_agent_shared_secret,
            )
        await uow.servers.create_server_endpoint(
            server_id=server["server_id"], protocol="vless", port=443, node_id=node_id, local_inbound_id="1",
        )
        return tariff["tariff_id"]
