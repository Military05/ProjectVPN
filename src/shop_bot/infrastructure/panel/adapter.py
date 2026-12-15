from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from shop_bot.core.config import Settings
from shop_bot.domain.vpn.expiry import ExpiryClient, ExpiryReading, UpdateClient
from shop_bot.infrastructure.expiry_stub import stub_read, stub_update
from shop_bot.infrastructure.xui import XuiClient, inbound_numeric_id


class PanelAdapter(Protocol):
    async def read_expiry(self, client: ExpiryClient) -> ExpiryReading: ...
    async def update_client(self, update: UpdateClient) -> ExpiryReading: ...
    async def provision(self, payload: dict[str, Any]) -> None: ...
    async def confirm_provision(self, payload: dict[str, Any]) -> bool: ...
    async def revoke(self, payload: dict[str, Any]) -> None: ...


@dataclass(slots=True)
class StubPanelAdapter:
    clients: dict[str, dict[str, Any]] = field(default_factory=dict)

    async def provision(self, payload: dict[str, Any]) -> None:
        self.clients.setdefault(str(payload["client_uuid"]), {
            **payload, "inbound_id": str(payload["xui_inbound_id"]),
        })

    async def confirm_provision(self, payload: dict[str, Any]) -> bool:
        row = self.clients.get(str(payload["client_uuid"]))
        if row is None:
            return False
        if not row.get("enable", True) or any(row.get(key) != payload.get(key) for key in (
            "display_name", "expires_at", "flow", "xui_inbound_id",
        )):
            raise RuntimeError("Unexpected client state")
        return True

    async def revoke(self, payload: dict[str, Any]) -> None:
        self.clients.pop(str(payload["client_uuid"]), None)

    async def read_expiry(self, client: ExpiryClient) -> ExpiryReading:
        return stub_read(self.clients, client)

    async def update_client(self, update: UpdateClient) -> ExpiryReading:
        return stub_update(self.clients, update)


@dataclass(slots=True)
class XuiPanelAdapter:
    settings: Settings

    async def read_expiry(self, client: ExpiryClient) -> ExpiryReading:
        return await XuiClient(self.settings).read_expiry(client)

    async def update_client(self, update: UpdateClient) -> ExpiryReading:
        return await XuiClient(self.settings).update_client(update)

    async def provision(self, payload: dict[str, Any]) -> None:
        client = XuiClient(self.settings)
        await client.add_client(
            inbound_id=inbound_numeric_id(payload["xui_inbound_id"]),
            client_uuid=str(payload["client_uuid"]),
            email=str(payload["display_name"]),
            flow=payload.get("flow"),
            expires_at=payload.get("expires_at"),
        )

    async def confirm_provision(self, payload: dict[str, Any]) -> bool:
        return await XuiClient(self.settings).confirm_provision(
            inbound_id=inbound_numeric_id(payload["xui_inbound_id"]), client_uuid=str(payload["client_uuid"]),
            email=str(payload["display_name"]), flow=payload.get("flow"), expires_at=payload.get("expires_at"),
        )

    async def revoke(self, payload: dict[str, Any]) -> None:
        client = XuiClient(self.settings)
        deleted = await client.delete_client(
            inbound_id=inbound_numeric_id(payload["xui_inbound_id"]),
            client_uuid=str(payload["client_uuid"]),
        )
        if not deleted:
            raise RuntimeError("XUI client deletion could not be verified")


def build_panel_adapter(settings: Settings) -> PanelAdapter:
    return XuiPanelAdapter(settings=settings) if settings.panel_mode == "xui" else StubPanelAdapter()
