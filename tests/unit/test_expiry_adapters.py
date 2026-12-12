from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from functools import partial
import json
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import ValidationError

from shop_bot.apps.node_agent import main as agent
from shop_bot.core.config import Settings
from shop_bot.domain.errors import DomainValidationError
from shop_bot.domain.vpn.expiry import (
    ExpiryClient, ExpiryFailure, ExpiryIssue, UpdateClient,
)
from shop_bot.infrastructure import xui
from shop_bot.infrastructure.nodes import client as node_module
from shop_bot.infrastructure.nodes.client import NodeApiClient
from shop_bot.infrastructure.nodes.idempotency import JournalClaimKind, NodeOperationJournal
from shop_bot.infrastructure.panel.adapter import StubPanelAdapter, XuiPanelAdapter
from shop_bot.schemas.nodes import AgentExpiryClient, AgentUpdateRequest


REF = ExpiryClient(UUID("01234567-89ab-4cde-8123-456789abcdef"), "7", 11, 77, 2, 1)
OLD = datetime(2027, 1, 31, tzinfo=UTC)
NEW = datetime(2027, 3, 2, tzinfo=UTC)
CLIENT = {
    "id": str(REF.client_uuid), "email": "test", "enable": True, "flow": "original",
    "expiryTime": 1801353600000, "totalGB": 60000, "limitIp": 3, "reset": 2,
    "subId": "local", "comment": "fixture", "up": 212, "down": 1158, "created_at": 1234,
}


class Panel:
    def __init__(self) -> None:
        self.clients = [dict(CLIENT)]
        self.inbound = 7
        self.reads = 0
        self.writes = 0
        self.behaviour = "normal"

    async def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/login":
            return httpx.Response(200, json={"success": True})
        if request.method == "GET":
            assert path == "/panel/api/inbounds/get/7"
            self.reads += 1
            inbound = {"id": self.inbound, "settings": json.dumps({"clients": self.clients})}
            return httpx.Response(200, json={"success": True, "obj": inbound})
        assert path == f"/panel/api/inbounds/updateClient/{REF.client_uuid}"
        body = json.loads(request.content)
        assert body["id"] == 7
        changed, = json.loads(body["settings"])["clients"]
        assert changed == {**self.clients[0], "expiryTime": changed["expiryTime"]}
        self.writes += 1
        await asyncio.sleep(0)
        if self.behaviour == "reject":
            return httpx.Response(200, json={"success": False})
        self.clients[0] = {**changed, "updated_at": 3421}
        if self.behaviour == "timeout":
            raise httpx.ReadTimeout("local test")
        if self.behaviour == "change":
            self.clients[0]["totalGB"] = 0
        return httpx.Response(200, json={"success": True})


def transport(module, transport, monkeypatch):
    cls = partial(httpx.AsyncClient, transport=transport, trust_env=False)
    monkeypatch.setattr(module, "httpx", SimpleNamespace(AsyncClient=cls, HTTPStatusError=httpx.HTTPStatusError))


@pytest.fixture
def panel(monkeypatch, tmp_path):
    settings = Settings(
        _env_file=None, node_agent_idempotency_db_path=str(tmp_path / "journal.db"),
        node_agent_inbound_id="7", node_agent_runtime_mode="xui", node_agent_shared_secret=uuid4().hex,
        xui_base_url="https://test.invalid", xui_username="test", xui_password=uuid4().hex,
    )
    model = Panel()
    transport(xui, httpx.MockTransport(model.handle), monkeypatch)
    return model, settings


@pytest.mark.parametrize("behaviour", ["normal", "timeout"])
async def test_real_wire_only_changes_expiry_and_serializes_duplicate_updates(panel, behaviour):
    model, settings = panel
    model.behaviour = behaviour
    gateway = XuiPanelAdapter(settings)
    assert (await gateway.read_expiry(REF)).expires_at == OLD
    desired = NEW.astimezone(timezone(timedelta(hours=3))).replace(microsecond=999999)
    update = UpdateClient(REF, desired)
    first, second = await asyncio.gather(gateway.update_client(update), XuiPanelAdapter(settings).update_client(update))
    assert first.client == second.client == REF
    assert first.expires_at == second.expires_at == NEW.replace(microsecond=999000)
    assert (first.outcome, second.outcome) == ("updated", "unchanged")
    assert model.reads == 4 and model.writes == 1
    assert model.clients == [{**CLIENT, "expiryTime": 1803945600999, "updated_at": 3421}]


@pytest.mark.parametrize("value", [None, 0, -2500, True, 1.0, "1", 10**30])
async def test_unknown_panel_time_never_grants_unlimited_access(panel, value):
    model, settings = panel
    model.clients[0]["expiryTime"] = value
    with pytest.raises(ExpiryFailure, match=ExpiryIssue.INVALID):
        await XuiPanelAdapter(settings).update_client(UpdateClient(REF, NEW))
    assert model.writes == 0


@pytest.mark.parametrize(("clients", "inbound", "issue"), [
    ([], 7, ExpiryIssue.MISSING), ([CLIENT, CLIENT], 7, ExpiryIssue.AMBIGUOUS),
    ([CLIENT], 8, ExpiryIssue.WRONG_ENDPOINT), (None, 7, ExpiryIssue.INVALID),
    ([{**CLIENT, "enable": False}], 7, ExpiryIssue.DISABLED),
])
async def test_stop_on_uncertain_identity(panel, clients, inbound, issue):
    model, settings = panel
    model.clients, model.inbound = clients, inbound
    with pytest.raises(ExpiryFailure, match=issue):
        await XuiPanelAdapter(settings).update_client(UpdateClient(REF, NEW))
    assert model.writes == 0


@pytest.mark.parametrize(("case", "issue"), [("reject", ExpiryIssue.UNVERIFIED), ("change", ExpiryIssue.CHANGED)])
async def test_unverified_or_altered_client_does_not_confirm_update(panel, case, issue):
    model, settings = panel
    model.behaviour = case
    with pytest.raises(ExpiryFailure, match=issue):
        await XuiPanelAdapter(settings).update_client(UpdateClient(REF, NEW))
    assert model.reads == 2 and model.writes == 1


async def test_stub_preserves_limits_and_stops_after_revoke():
    stub = StubPanelAdapter()
    row = dict(xui_inbound_id=7, client_uuid=str(REF.client_uuid), expires_at=OLD.isoformat(), flow="kept", up=15)
    await stub.provision(row)
    assert (await stub.update_client(UpdateClient(REF, NEW))).outcome == "updated"
    assert (await stub.update_client(UpdateClient(REF, NEW))).outcome == "unchanged"
    assert stub.clients[row["client_uuid"]]["up"] == 15
    with pytest.raises(ExpiryFailure, match=ExpiryIssue.STALE):
        await stub.update_client(UpdateClient(REF, OLD))
    await stub.revoke(row)
    with pytest.raises(ExpiryFailure, match=ExpiryIssue.MISSING):
        await stub.update_client(UpdateClient(REF, NEW))


async def test_old_agent_only_receives_capability_request(monkeypatch):
    calls = []

    async def old(self, **kw):
        calls.append(kw["path"])
        return {"supports": {"provision_client": True}}

    monkeypatch.setattr(NodeApiClient, "_request", old)
    with pytest.raises(ExpiryFailure, match=ExpiryIssue.UNSUPPORTED):
        await NodeApiClient(Settings()).update_client(node={"node_id": 1}, credential={}, update=UpdateClient(REF, NEW))
    assert calls == ["/agent/capabilities"]


async def test_agent_signed_update_and_journal_fence_after_retirement(panel, monkeypatch):
    model, settings = panel
    monkeypatch.setattr(agent, "get_settings", lambda: settings)
    for name in ("configure_logging", "setup_tracing", "setup_sentry", "instrument_fastapi"):
        monkeypatch.setattr(agent, name, lambda *args, **kwargs: None)
    app = agent.create_app()
    transport(node_module, httpx.ASGITransport(app=app), monkeypatch)
    gateway = NodeApiClient(settings)
    args = dict(
        node={"node_key": settings.node_agent_node_key, "node_id": 1, "api_base_url": "https://agent.invalid"},
        credential={"key_id": settings.node_agent_key_id, "shared_secret": settings.node_agent_shared_secret},
    )
    async with app.router.lifespan_context(app):
        assert (await gateway.read_expiry(**args, client=REF)).expires_at == OLD
        assert (await gateway.update_client(**args, update=UpdateClient(REF, NEW))).outcome == "updated"
        assert (await gateway.update_client(**args, update=UpdateClient(REF, NEW))).outcome == "read"
        assert model.writes == 1 and model.reads == 4
        with pytest.raises(ExpiryFailure, match=ExpiryIssue.STALE):
            await gateway.update_client(**args, update=UpdateClient(REF, OLD))
        assert await gateway.retire_journal_record(**args, idempotency_key=REF.idempotency_key) == {"status": "retired"}
    async with app.router.lifespan_context(app):
        with pytest.raises(ExpiryFailure, match=ExpiryIssue.STALE):
            await gateway.update_client(**args, update=UpdateClient(REF, OLD))
        second = replace(REF, expiry_revision=2)
        assert (await gateway.update_client(**args, update=UpdateClient(second, OLD))).expires_at == OLD
        with pytest.raises(ExpiryFailure, match=ExpiryIssue.STALE):
            await gateway.update_client(**args, update=UpdateClient(REF, NEW))
        assert model.writes == 2


async def test_journal_excludes_competing_revisions_and_revoke_wins(tmp_path):
    journal = NodeOperationJournal(str(tmp_path / "test.db"), lease_seconds=20)
    await journal.initialize()

    async def claim(rev, operation="update_client"):
        return await journal.claim(
            idempotency_key=f"test:{rev}", request_hash=str(rev), operation=operation,
            client_uuid=str(REF.client_uuid), inbound_id="7", vpn_generation=1, expiry_revision=rev,
        )

    owner = await claim(1)
    assert (await claim(2)).kind == JournalClaimKind.IN_PROGRESS
    assert await journal.mark_retryable(idempotency_key="test:1", owner_token=owner.owner_token, error="timeout")
    revoke = await claim(3, "revoke")
    assert await journal.complete(idempotency_key="test:3", owner_token=revoke.owner_token, response={})
    assert (await claim(2)).kind == JournalClaimKind.STALE


def test_update_contract_requires_utc_instant_and_only_expiry():
    body = dict(client=AgentExpiryClient.model_validate(REF), idempotency_key=REF.idempotency_key)
    with pytest.raises(ValidationError):
        AgentUpdateRequest(**body, expires_at=NEW, enable=True)
    with pytest.raises(ValidationError):
        AgentUpdateRequest(**body, expires_at=NEW.replace(tzinfo=None))
    for value in ("1700000000", "1700000000000", 1700000000000):
        with pytest.raises(ValidationError):
            AgentUpdateRequest(**body, expires_at=value)
    with pytest.raises(ValidationError):
        AgentExpiryClient.model_validate({**body["client"].model_dump(), "expiry_revision": 2**63})
    assert AgentUpdateRequest(**body, expires_at=NEW.isoformat()).expires_at == NEW
    with pytest.raises(DomainValidationError):
        UpdateClient(REF, NEW.replace(tzinfo=None))
    with pytest.raises(RuntimeError, match="Missing"):
        xui._expiry_milliseconds(None)


@pytest.mark.parametrize("operation", ["update_client", "revoke"])
async def test_crashed_expiry_owner_retires_only_after_newer_request_fences_it(tmp_path, operation):
    journal = NodeOperationJournal(str(tmp_path / "test.db"), lease_seconds=20)
    await journal.initialize()

    async def claim(rev, op, after):
        return await journal.claim(
            idempotency_key=f"test:{rev}", request_hash=str(rev), operation=op,
            client_uuid=str(REF.client_uuid), inbound_id="7", vpn_generation=1, expiry_revision=rev,
            now=OLD + timedelta(seconds=after),
        )

    owner = await claim(1, "update_client", 0)
    assert (await claim(2, operation, 19)).kind == JournalClaimKind.IN_PROGRESS
    assert await journal.retire("test:1") == "operation_in_progress"
    newer = await claim(2, operation, 20)
    assert newer.owner_token
    assert not await journal.complete(idempotency_key="test:1", owner_token=owner.owner_token, response={})
    assert await journal.retire("test:1") == "retired"
    assert await journal.complete(idempotency_key="test:2", owner_token=newer.owner_token, response={})
    assert (await claim(1, "update_client", 21)).kind == JournalClaimKind.STALE
