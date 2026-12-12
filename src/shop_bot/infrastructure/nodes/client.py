from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any

import httpx

from shop_bot.core.config import Settings
from shop_bot.domain.node_health import NodeHealthSnapshot
from shop_bot.infrastructure.nodes.auth import build_signed_headers, json_bytes


class NodeApiClient:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    async def get_health(self, *, node: Mapping[str, Any], credential: Mapping[str, Any]) -> dict[str, Any]:
        return await self._request(
            node=node,
            credential=credential,
            method="GET",
            path="/agent/health",
            payload=None,
            idempotency_key=f"health:{node['node_id']}",
        )

    async def get_capabilities(self, *, node: Mapping[str, Any], credential: Mapping[str, Any]) -> dict[str, Any]:
        return await self._request(
            node=node,
            credential=credential,
            method="GET",
            path="/agent/capabilities",
            payload=None,
            idempotency_key=f"capabilities:{node['node_id']}",
        )

    async def get_status(self, *, node: Mapping[str, Any], credential: Mapping[str, Any]) -> dict[str, Any]:
        return await self._request(
            node=node,
            credential=credential,
            method="GET",
            path="/agent/status",
            payload=None,
            idempotency_key=f"status:{node['node_id']}",
        )

    async def get_snapshot(
        self,
        *,
        node: Mapping[str, Any],
        credential: Mapping[str, Any],
    ) -> NodeHealthSnapshot:
        try:
            payload = await self._request(
                node=node, credential=credential, method="GET", path="/agent/snapshot", payload=None,
                idempotency_key=f"snapshot:{node['node_id']}",
            )
            return NodeHealthSnapshot.from_payload(payload)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code not in {404, 405}:
                raise
        # Wait for the whole legacy probe even if one call fails. Otherwise
        # detached requests could accumulate outside the bounded worker pool.
        async with asyncio.TaskGroup() as group:
            health_task = group.create_task(self.get_health(node=node, credential=credential))
            capabilities_task = group.create_task(self.get_capabilities(node=node, credential=credential))
            status_task = group.create_task(self.get_status(node=node, credential=credential))
        health = health_task.result()
        capabilities = capabilities_task.result()
        status_payload = status_task.result()
        return NodeHealthSnapshot.from_payload(
            {
                "health": health,
                "capabilities": capabilities,
                "status": status_payload,
                "agent_version": health.get("agent_version"),
                "metrics": {
                    "active_clients": status_payload.get("active_clients"),
                    "max_clients": status_payload.get("max_clients"),
                    "load": status_payload.get("load", {}),
                    "traffic": status_payload.get("traffic", {}),
                },
                "inbounds": status_payload.get("inbounds", []),
            }
        )

    async def provision_client(
        self,
        *,
        node: Mapping[str, Any],
        credential: Mapping[str, Any],
        payload: Mapping[str, Any],
        idempotency_key: str,
    ) -> dict[str, Any]:
        return await self._request(
            node=node,
            credential=credential,
            method="POST",
            path="/agent/clients/provision",
            payload=payload,
            idempotency_key=idempotency_key,
        )

    async def revoke_client(
        self,
        *,
        node: Mapping[str, Any],
        credential: Mapping[str, Any],
        payload: Mapping[str, Any],
        idempotency_key: str,
    ) -> dict[str, Any]:
        return await self._request(
            node=node,
            credential=credential,
            method="POST",
            path="/agent/clients/revoke",
            payload=payload,
            idempotency_key=idempotency_key,
        )

    async def retire_journal_record(
        self,
        *,
        node: Mapping[str, Any],
        credential: Mapping[str, Any],
        idempotency_key: str,
    ) -> dict[str, Any]:
        try:
            return await self._request(
                node=node,
                credential=credential,
                method="POST",
                path="/agent/idempotency/retire",
                payload={"idempotency_key": idempotency_key},
                idempotency_key=idempotency_key,
            )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 409:
                raise
            try:
                detail = exc.response.json().get("detail")
            except (AttributeError, ValueError):
                raise exc
            if detail != "operation_in_progress":
                raise
            return {"status": "operation_in_progress"}

    async def _request(
        self,
        *,
        node: Mapping[str, Any],
        credential: Mapping[str, Any],
        method: str,
        path: str,
        payload: Mapping[str, Any] | None,
        idempotency_key: str,
    ) -> dict[str, Any]:
        body = json_bytes(payload)
        headers = build_signed_headers(
            node_id=str(node["node_key"]),
            key_id=str(credential["key_id"]),
            secret=str(credential["shared_secret"]),
            method=method,
            path=path,
            body=body,
            idempotency_key=idempotency_key,
        )
        if body:
            headers["Content-Type"] = "application/json"
        verify = self._settings.node_http_verify_tls
        async with httpx.AsyncClient(
            base_url=str(node["api_base_url"]).rstrip("/"),
            timeout=self._settings.node_request_timeout_seconds,
            verify=verify,
        ) as client:
            response = await client.request(method=method, url=path, content=body or None, headers=headers)
            response.raise_for_status()
            if not response.content:
                return {}
            return dict(response.json())
