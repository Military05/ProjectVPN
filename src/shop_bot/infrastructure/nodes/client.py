from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any

import httpx
from httpx import HTTPError, HTTPStatusError

from shop_bot.core.config import Settings
from shop_bot.domain.entities.vpn_expiry import expiry_matches
from shop_bot.domain.errors import DomainValidationError
from shop_bot.domain.node_health import NodeHealthSnapshot
from shop_bot.domain.vpn.expiry import (
    ExpiryClient, ExpiryFailure, ExpiryIssue, ExpiryReading, UpdateClient,
)
from shop_bot.schemas.nodes import (
    AgentExpiryClient, AgentExpiryRequest, AgentExpiryResponse, AgentUpdateRequest,
)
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

    async def read_expiry(
        self, *, node: Mapping[str, Any], credential: Mapping[str, Any], client: ExpiryClient,
    ) -> ExpiryReading:
        return await self._expiry_request(node, credential, client, None)

    async def update_client(
        self, *, node: Mapping[str, Any], credential: Mapping[str, Any], update: UpdateClient,
    ) -> ExpiryReading:
        return await self._expiry_request(node, credential, update.client, update)

    async def _expiry_request(
        self, node: Mapping[str, Any], credential: Mapping[str, Any],
        ref: ExpiryClient, update: UpdateClient | None,
    ) -> ExpiryReading:
        try:
            capabilities = await self.get_capabilities(node=node, credential=credential)
            supports = capabilities.get("supports")
            if (
                not isinstance(supports, dict) or supports.get("read_client_expiry") is not True
                or (update and supports.get("update_client") is not True)
            ):
                raise ExpiryFailure(ExpiryIssue.UNSUPPORTED)
            if capabilities.get("node_id") != node["node_key"]:
                raise ExpiryFailure(ExpiryIssue.WRONG_ENDPOINT)
            client = AgentExpiryClient.model_validate(ref)
            request: AgentExpiryRequest
            if update is None:
                request = AgentExpiryRequest(client=client, idempotency_key=f"read:{ref.idempotency_key}")
                path = "/agent/clients/expiry"
            else:
                request = AgentUpdateRequest(
                    client=client, idempotency_key=ref.idempotency_key, expires_at=update.expires_at,
                )
                path = "/agent/clients/update"
            raw = await self._request(
                node=node, credential=credential, method="POST", path=path,
                payload=request.model_dump(mode="json"), idempotency_key=request.idempotency_key,
            )
            result = AgentExpiryResponse.model_validate(raw).to_domain()
            if result.client != ref or (update is None and result.outcome != "read"):
                raise ExpiryFailure(ExpiryIssue.WRONG_ENDPOINT)
            return result
        except HTTPStatusError as exc:
            code = exc.response.status_code
            if code in (404, 405):
                raise ExpiryFailure(ExpiryIssue.UNSUPPORTED) from exc
            try:
                issue = ExpiryIssue(exc.response.json()["detail"])
            except (TypeError, KeyError, ValueError):
                issue = ExpiryIssue.UNAVAILABLE if code >= 500 or code == 429 else ExpiryIssue.INVALID
            raise ExpiryFailure(issue) from exc
        except HTTPError as exc:
            if update is not None:
                # A timeout may occur after the agent committed. Read before any retry.
                observed = await self.read_expiry(node=node, credential=credential, client=ref)
                if expiry_matches(update.expires_at, observed.expires_at):
                    return observed
            raise ExpiryFailure(ExpiryIssue.UNAVAILABLE) from exc
        except (ValueError, TypeError, DomainValidationError) as exc:
            raise ExpiryFailure(ExpiryIssue.INVALID) from exc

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
        if getattr(self._settings, "ops_enabled", False) is True:
            from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

            TraceContextTextMapPropagator().inject(headers)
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
