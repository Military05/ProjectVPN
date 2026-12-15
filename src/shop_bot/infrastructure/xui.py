from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from weakref import WeakValueDictionary
from typing import Any
from uuid import uuid4

import httpx
from httpx import HTTPError, HTTPStatusError

from shop_bot.core.config import Settings
from shop_bot.domain.vpn.expiry import (
    ExpiryClient, ExpiryFailure, ExpiryIssue, ExpiryReading, UpdateClient,
)


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_LOCKS: WeakValueDictionary[tuple[str, int], asyncio.Lock] = WeakValueDictionary()


class XuiClient:
    def __init__(self, settings: Settings) -> None:
        if not settings.xui_base_url or not settings.xui_username or not settings.xui_password:
            raise RuntimeError("XUI credentials are not configured")
        self.base_url = settings.xui_base_url.rstrip("/")
        self.username = settings.xui_username
        self.password = settings.xui_password
        self.timeout = settings.request_timeout_seconds
        self.staging_placeholder = (
            settings.xui_staging_disabled_placeholder and settings.app_env == "staging" and settings.closed_beta_enabled
        )

    async def _login(self, client: httpx.AsyncClient) -> None:
        response = await client.post(
            f"{self.base_url}/login",
            data={"username": self.username, "password": self.password},
        )
        response.raise_for_status()
        self._validated_body(response)

    @staticmethod
    def _validated_body(response: httpx.Response) -> dict[str, Any]:
        try:
            body = response.json()
        except ValueError as exc:
            raise RuntimeError("XUI returned a non-JSON application response") from exc
        if not isinstance(body, dict):
            raise RuntimeError("XUI returned a non-object application response")
        if body.get("success") is not True:
            message = str(body.get("msg") or body.get("message") or "XUI logical request failed")
            raise RuntimeError(f"XUI logical request failed: {message}")
        return body

    async def add_client(
        self,
        *,
        inbound_id: int,
        client_uuid: str,
        email: str,
        flow: str | None,
        expires_at: datetime | str | None,
    ) -> None:
        expiry_ms = _expiry_milliseconds(expires_at)
        client_payload: dict[str, Any] = {
            "id": client_uuid,
            "email": email,
            "flow": flow or "",
            "enable": True,
            "expiryTime": expiry_ms,
        }
        # addClient also rewrites the inbound. Serialize it with expiry changes
        # and removals, including operations from other adapters in this process.
        lock = _LOCKS.setdefault((self.base_url, inbound_id), asyncio.Lock())
        async with lock, httpx.AsyncClient(timeout=self.timeout) as client:
            await self._login(client)

            async def already_applied() -> bool:
                inbound = await self._get_inbound_with_client(client, inbound_id)
                return _provision_matches(inbound, inbound_id, client_uuid, email, flow, expiry_ms)

            if await already_applied():
                return
            try:
                response = await client.post(
                    f"{self.base_url}/panel/api/inbounds/addClient",
                    json=_client_payload(inbound_id, client_payload),
                )
                response.raise_for_status()
                self._validated_body(response)
            except (HTTPError, RuntimeError):
                if not await already_applied():
                    raise
                return
            if not await already_applied():
                raise RuntimeError("XUI client creation could not be verified")

    async def confirm_provision(
        self, *, inbound_id: int, client_uuid: str, email: str, flow: str | None, expires_at: datetime | str | None,
    ) -> bool:
        lock = _LOCKS.setdefault((self.base_url, inbound_id), asyncio.Lock())
        async with lock:
            inbound = await self.get_inbound(inbound_id=inbound_id)
            return _provision_matches(inbound, inbound_id, client_uuid, email, flow, _expiry_milliseconds(expires_at))

    async def read_expiry(self, client: ExpiryClient) -> ExpiryReading:
        return await self._sync_expiry(client, None)

    async def update_client(self, update: UpdateClient) -> ExpiryReading:
        return await self._sync_expiry(update.client, _expiry_milliseconds(update.expires_at))

    async def _sync_expiry(self, ref: ExpiryClient, target: int | None) -> ExpiryReading:
        try:
            inbound_id = inbound_numeric_id(ref.inbound_id)
        except RuntimeError as exc:
            raise ExpiryFailure(ExpiryIssue.WRONG_ENDPOINT) from exc
        # Older panels replace a whole client object. Serialize the read/modify/read
        # sequence, including callers using different adapter instances.
        lock = _LOCKS.setdefault((self.base_url, inbound_id), asyncio.Lock())
        try:
            async with lock, httpx.AsyncClient(timeout=self.timeout) as session:
                await self._login(session)
                inbound = await self._get_inbound_with_client(session, inbound_id)
                current = _expiry_client(inbound, ref, inbound_id)
                previous = _expiry_time(current)
                if target is None:
                    return ExpiryReading(ref, previous)
                if current["expiryTime"] == target:
                    return ExpiryReading(ref, previous, "unchanged")
                changed = {**current, "expiryTime": target}
                failure = ExpiryIssue.UNVERIFIED
                try:
                    response = await session.post(
                        f"{self.base_url}/panel/api/inbounds/updateClient/{ref.client_uuid}",
                        json=_client_payload(inbound_id, changed),
                    )
                    response.raise_for_status()
                    self._validated_body(response)
                except HTTPStatusError as exc:
                    if exc.response.status_code in (404, 405):
                        failure = ExpiryIssue.UNSUPPORTED
                except (HTTPError, RuntimeError):
                    # An interrupted response may follow a committed write.
                    pass
                inbound = await self._get_inbound_with_client(session, inbound_id)
                after = _expiry_client(inbound, ref, inbound_id)
                observed = _expiry_time(after)
                if any(after.get(k) != v for k, v in current.items()
                       if k not in ("expiryTime", "updated_at")):
                    raise ExpiryFailure(ExpiryIssue.CHANGED)
                if after["expiryTime"] != target:
                    raise ExpiryFailure(failure)
                return ExpiryReading(ref, observed, "updated")
        except ExpiryFailure:
            raise
        except (HTTPError, RuntimeError) as exc:
            raise ExpiryFailure(ExpiryIssue.UNAVAILABLE) from exc

    async def delete_client(self, *, inbound_id: int, client_uuid: str) -> bool:
        lock = _LOCKS.setdefault((self.base_url, inbound_id), asyncio.Lock())
        async with lock, httpx.AsyncClient(timeout=self.timeout) as client:
            await self._login(client)
            response = await client.post(
                f"{self.base_url}/panel/api/inbounds/{inbound_id}/delClient/{client_uuid}"
            )
            if response.status_code != 404:
                response.raise_for_status()
                try:
                    self._validated_body(response)
                except RuntimeError as exc:
                    text = str(exc).lower()
                    if "no client remained in inbound" in text:
                        return await self._disable_last_client(client, inbound_id, client_uuid)
                    if not any(token in text for token in ("not found", "not exist", "does not exist")):
                        raise
            # A successful command or a 404 alone cannot establish absence.
            inbound = await self._get_inbound_with_client(client, inbound_id)
            clients = _verified_clients(inbound, inbound_id)
            return all(item["id"].lower() != client_uuid.lower() for item in clients)

    async def _disable_last_client(
        self, session: httpx.AsyncClient, inbound_id: int, client_uuid: str,
    ) -> bool:
        # 3x-ui v2 refuses to delete the last client. Stop access immediately,
        # but leave physical deletion pending until absence can be verified.
        inbound = await self._get_inbound_with_client(session, inbound_id)
        clients = _verified_clients(inbound, inbound_id)
        if not clients:
            return True
        if len(clients) != 1 or clients[0].get("id") != client_uuid:
            return False
        if clients[0].get("enable") is not False:
            response = await session.post(
                f"{self.base_url}/panel/api/inbounds/updateClient/{client_uuid}",
                json=_client_payload(inbound_id, {**clients[0], "enable": False}),
            )
            response.raise_for_status()
            self._validated_body(response)
            inbound = await self._get_inbound_with_client(session, inbound_id)
            clients = _verified_clients(inbound, inbound_id)
            matched = [item for item in clients if item["id"].lower() == client_uuid.lower()]
            if any(item.get("enable") is not False for item in matched):
                raise RuntimeError("XUI client remained enabled after revocation")
            if not matched:
                return True
        if not self.staging_placeholder or inbound.get("protocol") != "vless":
            return False
        # A dedicated staging inbound may keep one expired, disabled record with no customer identity.
        # The customer must already be disabled. Never count that alone as a completed deletion.
        if len(clients) != 1 or clients[0]["id"] != client_uuid or clients[0].get("enable") is not False:
            return False
        placeholder = {"id": str(uuid4()), "email": f"projectvpn-inactive-{inbound_id}",
                       "enable": False, "expiryTime": 1000, "flow": ""}
        response = await session.post(
            f"{self.base_url}/panel/api/inbounds/addClient", json=_client_payload(inbound_id, placeholder),
        )
        response.raise_for_status()
        self._validated_body(response)
        clients = _verified_clients(await self._get_inbound_with_client(session, inbound_id), inbound_id)
        inactive = [row for row in clients if row["id"] == placeholder["id"] and row.get("enable") is False
                    and row.get("expiryTime") == placeholder["expiryTime"] and row.get("email") == placeholder["email"]]
        targets = [row for row in clients if row["id"] == client_uuid and row.get("enable") is False]
        if len(inactive) != 1 or len(targets) != 1 or len(clients) != 2:
            return False
        response = await session.post(f"{self.base_url}/panel/api/inbounds/{inbound_id}/delClient/{client_uuid}")
        response.raise_for_status()
        self._validated_body(response)
        remaining = _verified_clients(await self._get_inbound_with_client(session, inbound_id), inbound_id)
        return (all(item["id"].lower() != client_uuid.lower() for item in remaining)
                and any(item["id"] == placeholder["id"] and item.get("enable") is False
                        and item.get("expiryTime") == 1000 for item in remaining))

    async def get_inbound(self, *, inbound_id: int) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            await self._login(client)
            return await self._get_inbound_with_client(client, inbound_id)

    async def _get_inbound_with_client(
        self, client: httpx.AsyncClient, inbound_id: int
    ) -> dict[str, Any]:
        response = await client.get(f"{self.base_url}/panel/api/inbounds/get/{inbound_id}")
        response.raise_for_status()
        body = self._validated_body(response)
        obj = body.get("obj")
        if not isinstance(obj, dict):
            raise RuntimeError("XUI inbound response is missing object payload")
        return obj


def _client_payload(inbound_id: int, client: dict[str, Any]) -> dict[str, Any]:
    # The v2 panel decodes settings as a JSON string inside the request object.
    return {"id": inbound_id, "settings": json.dumps({"clients": [client]})}


def _provision_matches(
    inbound: dict[str, Any], inbound_id: int, client_uuid: str, email: str, flow: str | None, expiry_ms: int,
) -> bool:
    clients = _verified_clients(inbound, inbound_id)
    if inbound.get("enable", True) is not True:
        raise RuntimeError("XUI inbound disabled")
    matches = [row for row in clients if row["id"].lower() == client_uuid.lower()
               or row.get("email") == email]
    if not matches:
        return False
    if len(matches) != 1:
        raise RuntimeError("XUI client is ambiguous")
    row = matches[0]
    if (row["id"] != client_uuid or row.get("enable") is not True or row.get("email") != email
            or (row.get("flow") or "") != (flow or "") or row.get("expiryTime") != expiry_ms):
        raise RuntimeError("XUI client does not match the outstanding operation")
    return True


def _verified_clients(inbound: dict[str, Any], inbound_id: int) -> list[dict[str, Any]]:
    if type(inbound.get("id")) is not int or inbound["id"] != inbound_id:
        raise ExpiryFailure(ExpiryIssue.WRONG_ENDPOINT)
    settings = inbound.get("settings")
    if isinstance(settings, str):
        try:
            settings = json.loads(settings)
        except ValueError as exc:
            raise ExpiryFailure(ExpiryIssue.INVALID) from exc
    if not isinstance(settings, dict) or not isinstance(settings.get("clients"), list):
        raise ExpiryFailure(ExpiryIssue.INVALID)
    clients = settings["clients"]
    if any(
        not isinstance(item, dict) or not isinstance(item.get("id"), str)
        or not item["id"].strip() for item in clients
    ):
        raise ExpiryFailure(ExpiryIssue.INVALID)
    return clients


def _expiry_client(
    inbound: dict[str, Any], ref: ExpiryClient, inbound_id: int,
) -> dict[str, Any]:
    clients = _verified_clients(inbound, inbound_id)
    if inbound.get("enable", True) is not True:
        raise ExpiryFailure(ExpiryIssue.DISABLED)
    matches = [item for item in clients if str(item["id"]).lower() == str(ref.client_uuid)]
    if not matches:
        raise ExpiryFailure(ExpiryIssue.MISSING)
    if len(matches) != 1:
        raise ExpiryFailure(ExpiryIssue.AMBIGUOUS)
    client = matches[0]
    if client.get("enable") is not True:
        raise ExpiryFailure(ExpiryIssue.DISABLED)
    if not client.get("email") or client["id"] != str(ref.client_uuid):
        raise ExpiryFailure(ExpiryIssue.INVALID)
    return client


def _expiry_time(client: dict[str, Any]) -> datetime:
    value = client.get("expiryTime")
    if type(value) is not int or value <= 0:
        raise ExpiryFailure(ExpiryIssue.INVALID)
    try:
        return _EPOCH + timedelta(milliseconds=value)
    except OverflowError as exc:
        raise ExpiryFailure(ExpiryIssue.INVALID) from exc


def inbound_metrics(inbound: dict[str, Any]) -> tuple[int, int, int]:
    clients = _configured_clients(inbound)
    active_clients = sum(1 for client in clients if client.get("enable", True) is not False)
    stats = inbound.get("clientStats") or []
    if not isinstance(stats, list):
        raise RuntimeError("XUI inbound clientStats is invalid")
    rx_bytes = 0
    tx_bytes = 0
    for stat in stats:
        if not isinstance(stat, dict):
            raise RuntimeError("XUI inbound clientStats entry is invalid")
        rx_bytes += _nonnegative_int(stat.get("up", 0))
        tx_bytes += _nonnegative_int(stat.get("down", 0))
    return active_clients, rx_bytes, tx_bytes


def _configured_clients(inbound: dict[str, Any]) -> list[dict[str, Any]]:
    settings = inbound.get("settings")
    if isinstance(settings, str):
        try:
            settings = json.loads(settings)
        except json.JSONDecodeError as exc:
            raise RuntimeError("XUI inbound settings is invalid JSON") from exc
    if settings is None:
        settings = {}
    if not isinstance(settings, dict):
        raise RuntimeError("XUI inbound settings is invalid")
    clients = settings.get("clients") or []
    if not isinstance(clients, list) or any(not isinstance(item, dict) for item in clients):
        raise RuntimeError("XUI inbound clients is invalid")
    return clients


def _nonnegative_int(value: Any) -> int:
    try:
        result = int(value or 0)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("XUI traffic metric is invalid") from exc
    if result < 0:
        raise RuntimeError("XUI traffic metric cannot be negative")
    return result


def _expiry_milliseconds(value: datetime | str | None) -> int:
    if value is None:
        raise RuntimeError("Missing XUI client expiry")
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise RuntimeError("Invalid XUI client expiry timestamp") from exc
    if value.tzinfo is None or value.utcoffset() is None:
        raise RuntimeError("XUI client expiry must be timezone-aware")
    millis = (value.astimezone(UTC) - _EPOCH) // timedelta(milliseconds=1)
    if millis <= 0:
        raise RuntimeError("XUI client expiry must be positive")
    return millis


def inbound_numeric_id(raw: Any) -> int:
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"Inbound id must be numeric for XUI runtime: {raw!r}") from exc
    if value <= 0:
        raise RuntimeError("XUI inbound id must be positive")
    return value
