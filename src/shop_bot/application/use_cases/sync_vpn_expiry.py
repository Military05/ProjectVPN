"""Synchronize one already issued client. External I/O never holds business locks."""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from shop_bot.application.delivery import notify_committed, recover_batch
from shop_bot.application.job_names import JobName
from shop_bot.application.ports import JobQueue, NodeGateway, PanelGateway, UnitOfWorkFactory
from shop_bot.domain.entities.node import NodeTaskOperation
from shop_bot.domain.entities.vpn_expiry import (
    ExpiryStatus, ExpiryTaskStatus, VpnExpiryState, VpnExpiryTask,
)
from shop_bot.domain.repositories.interfaces import UnitOfWork
from shop_bot.domain.vpn.expiry import (
    ExpiryClient, ExpiryFailure, ExpiryIssue, ExpiryReading, UpdateClient,
)


@dataclass(frozen=True, slots=True)
class ExpiryPolicy:
    mode: Literal["off", "report", "repair"] = "off"
    direct: bool = False
    node_ids: frozenset[int] = frozenset()

    def includes(self, node_id: int | None) -> bool:
        return self.mode != "off" and (self.direct if node_id is None else node_id in self.node_ids)

    def permits_update(self, node_id: int | None) -> bool:
        return self.mode == "repair" and self.includes(node_id)

    async def plan_subscription(
        self, uow: UnitOfWork, subscription_id: int, *, event_key: str, now: datetime,
    ) -> int | None:
        if self.mode == "off":
            return None
        profile = await uow.vpn.get_latest_entity_for_subscription(subscription_id)
        if profile is None or profile.id is None or profile.status not in ("active", "provisioning"):
            return None
        return await self.plan(uow, profile.id, event_key=event_key, now=now)

    async def plan(
        self, uow: UnitOfWork, configuration_id: int, *, event_key: str, now: datetime,
    ) -> int | None:
        if self.mode == "off":
            return None
        row = await uow.vpn.get_configuration_with_endpoint(configuration_id)
        if row is None or not self.permits_update(row["node_id"]):
            await uow.expiry.refresh(configuration_id, now=now)
            return None
        task = await uow.expiry.plan(configuration_id, event_key=event_key, now=now)
        return task.id if task and task.status == ExpiryTaskStatus.PENDING else None


@dataclass(frozen=True, slots=True)
class Destination:
    client: ExpiryClient
    node: Mapping[str, Any] | None = None
    credential: Mapping[str, Any] | None = None

    def same_route(self, other: Destination) -> bool:
        if self.client != other.client:
            return False
        if self.node is None or other.node is None:
            return self.node is other.node
        return all(self.node[key] == other.node[key] for key in ("node_id", "node_key", "api_base_url"))


async def destination(
    uow: UnitOfWork, snapshot: VpnExpiryTask | VpnExpiryState, policy: ExpiryPolicy,
    *, lock_endpoint: bool = False,
) -> Destination:
    """Bind the call to the original issue record, never to today's default inbound."""
    ident = snapshot.vpn_configuration_id
    row = await uow.vpn.get_configuration_with_endpoint(ident, lock_endpoint=lock_endpoint)
    if (
        row is None or row["server_endpoint_id"] != snapshot.server_endpoint_id
        or row["generation"] != snapshot.vpn_generation
        or row["status"] != "active" or row["desired_state"] != "active"
    ):
        raise ExpiryFailure(ExpiryIssue.STALE)
    node_id = row["node_id"]
    if not policy.includes(node_id):
        raise ExpiryFailure(ExpiryIssue.WRONG_ENDPOINT)
    panel = await uow.vpn.get_panel_task_for_configuration(ident)
    agent = await uow.nodes.get_vpn_task_for_generation(
        ident, str(NodeTaskOperation.PROVISION_CLIENT), snapshot.vpn_generation,
    )
    if panel is not None and agent is not None:
        raise ExpiryFailure(ExpiryIssue.AMBIGUOUS)
    issue = panel if node_id is None else agent
    if (
        issue is None or issue.status != "succeeded"
        or issue.vpn_generation != snapshot.vpn_generation
        or str(issue.payload.get("client_uuid")) != str(row["client_uuid"])
        or (agent is not None and agent.node_id != node_id)
    ):
        raise ExpiryFailure(ExpiryIssue.WRONG_ENDPOINT)
    inbound = str(issue.payload.get("xui_inbound_id" if node_id is None else "inbound_id") or "")
    if not inbound.strip() or (row["local_inbound_id"] and str(row["local_inbound_id"]) != inbound):
        raise ExpiryFailure(ExpiryIssue.WRONG_ENDPOINT)
    ref = ExpiryClient(
        row["client_uuid"], inbound, ident, snapshot.server_endpoint_id,
        snapshot.vpn_generation, snapshot.expiry_revision,
    )
    if node_id is None:
        return Destination(ref)
    node = await uow.nodes.get_node(node_id)
    credential = await uow.nodes.get_active_credential(node_id)
    if node is None or credential is None:
        raise ExpiryFailure(ExpiryIssue.UNAVAILABLE)
    return Destination(ref, node, credential)


async def notify_expiry(queue: JobQueue, task_id: int | None) -> None:
    if task_id is not None:
        await notify_committed(queue, JobName.DISPATCH_VPN_EXPIRY, task_id)


@dataclass(slots=True)
class SyncVpnExpiry:
    uow_factory: UnitOfWorkFactory
    panel_gateway: PanelGateway
    node_gateway: NodeGateway
    job_queue: JobQueue
    clock: Callable[[], datetime]
    policy: ExpiryPolicy
    lease_seconds: int = 120
    max_attempts: int = 5
    retry_seconds: int = 10

    async def recover(self, *, stale: bool, limit: int = 100) -> dict[str, int]:
        if self.policy.mode != "repair":
            return {"queued": 0}
        async with self.uow_factory() as uow:
            query = uow.expiry.list_stale_task_ids if stale else uow.expiry.list_due_task_ids
            ids = await query(
                self.clock(), limit=limit, direct=self.policy.direct, node_ids=self.policy.node_ids,
            )
        return await recover_batch(self.job_queue, JobName.DISPATCH_VPN_EXPIRY, ids)

    async def read(self, remote: Destination) -> ExpiryReading:
        if remote.node is None:
            result = await self.panel_gateway.read_expiry(remote.client)
        else:
            assert remote.credential is not None
            result = await self.node_gateway.read_expiry(
                node=remote.node, credential=remote.credential, client=remote.client,
            )
        if result.client != remote.client:
            raise ExpiryFailure(ExpiryIssue.WRONG_ENDPOINT)
        return result

    async def _send(self, remote: Destination, task: VpnExpiryTask) -> ExpiryReading:
        change = UpdateClient(remote.client, task.desired_expires_at)
        if remote.node is None:
            result = await self.panel_gateway.update_client(change)
        else:
            assert remote.credential is not None
            result = await self.node_gateway.update_client(
                node=remote.node, credential=remote.credential, update=change,
            )
        if result.client != remote.client:
            raise ExpiryFailure(ExpiryIssue.WRONG_ENDPOINT)
        return result

    async def execute(self, *, task_id: int) -> dict[str, str | int]:
        if self.policy.mode != "repair":
            return {"status": "disabled", "task_id": task_id}
        now = self.clock()
        async with self.uow_factory() as uow:
            original = await uow.expiry.get_task(task_id)
            if original is None:
                return {"status": "missing", "task_id": task_id}
            row = await uow.vpn.get_configuration_with_endpoint(original.vpn_configuration_id)
            if row is None or not self.policy.permits_update(row["node_id"]):
                return {"status": "disabled", "task_id": task_id}
            task = await uow.expiry.claim(task_id, now=now, lease_seconds=self.lease_seconds)
            if task is None:
                current = await uow.expiry.get_task(task_id)
                assert current is not None
                if current.status != ExpiryTaskStatus.CANCELLED or current.status == original.status:
                    return {"status": current.status.value, "task_id": task_id}
            else:
                try:
                    remote = await destination(uow, task, self.policy)
                    if remote.node is not None and not await uow.expiry.bind_journal(task, remote.node["node_id"]):
                        raise ExpiryFailure(ExpiryIssue.WRONG_ENDPOINT)
                except ExpiryFailure as exc:
                    status = await self._failure(uow, task, exc.issue, now)
                    return {"status": status, "task_id": task_id, "error": exc.issue.value}
        if task is None:
            await self._converge(original, may_have_written=False)
            return {"status": "cancelled", "task_id": task_id}

        assert task.lease_token is not None
        try:
            async with asyncio.timeout(self.lease_seconds - 1):
                observed = await self._send(remote, task)
        except (ExpiryFailure, TimeoutError, ConnectionError) as exc:
            issue = exc.issue if isinstance(exc, ExpiryFailure) else ExpiryIssue.UNAVAILABLE
            async with self.uow_factory() as uow:
                status = await self._failure(uow, task, issue, self.clock())
            if status == "stale_attempt":
                await self._converge(task, may_have_written=True)
            return {"status": status, "task_id": task_id, "error": issue.value}

        finished = self.clock()
        async with self.uow_factory() as uow:
            confirmed = await uow.expiry.complete(
                task_id, lease_token=task.lease_token, observed_expires_at=observed.expires_at,
                observed_at=finished, now=finished,
            )
            if confirmed:
                return {"status": "succeeded", "task_id": task_id, "outcome": observed.outcome}
            latest = await uow.expiry.get_task(task_id)
            if latest and latest.status == ExpiryTaskStatus.FAILED:
                return {"status": "failed", "task_id": task_id}
        await self._converge(task, may_have_written=True)
        return {"status": "stale_attempt", "task_id": task_id}

    async def _failure(
        self, uow: UnitOfWork, task: VpnExpiryTask, issue: ExpiryIssue, now: datetime,
    ) -> str:
        assert task.lease_token is not None
        if issue.retryable and task.attempts < self.max_attempts:
            delay = min(3600, self.retry_seconds * 2 ** (task.attempts - 1))
            saved = await uow.expiry.retry(
                task.id, lease_token=task.lease_token, error=issue.value, now=now,
                next_retry_at=now + timedelta(seconds=delay),
            )
            return "retry_scheduled" if saved else "stale_attempt"
        saved = await uow.expiry.fail(task.id, lease_token=task.lease_token, error=issue.value, now=now)
        return "failed" if saved else "stale_attempt"

    async def _converge(self, task: VpnExpiryTask, *, may_have_written: bool) -> None:
        """A lost lease cannot confirm or overwrite a newer observation."""
        ident, now = task.vpn_configuration_id, self.clock()
        wake = None
        async with self.uow_factory() as uow:
            profile = await uow.vpn.get_entity(ident)
            if profile is None or profile.status != "active" or profile.generation != task.vpn_generation:
                return
            state = await uow.expiry.refresh(ident, now=now)
            if state.vpn_generation != task.vpn_generation or state.server_endpoint_id != task.server_endpoint_id:
                return
            if state.status == ExpiryStatus.PENDING:
                current = await uow.expiry.current_task(state)
                if current and current.id != task.id:
                    if (
                        may_have_written and current.status == ExpiryTaskStatus.IN_PROGRESS
                        and task.desired_expires_at != current.desired_expires_at
                    ):
                        # The newer call might have observed its target *before*
                        # this physical write. Fence its read in the same commit
                        # that schedules an independent confirmation.
                        if await uow.expiry.require_read(
                            state, reason="late_expiry_write", now=now, supersede_attempt=current.id,
                        ):
                            wake = await self.policy.plan(
                                uow, ident, event_key=f"converge:{task.id}:{task.attempts}", now=now,
                            )
                    elif current.ready(now):
                        wake = current.id
            elif state.status != ExpiryStatus.NO_ACCESS:
                if may_have_written:
                    await uow.expiry.require_read(state, reason="late_expiry_write", now=now)
                wake = await self.policy.plan(
                    uow, ident, event_key=f"converge:{task.id}:{task.attempts}", now=now,
                )
        if state.status == ExpiryStatus.NO_ACCESS:
            await notify_committed(self.job_queue, JobName.REVOKE_VPN_CONFIGURATION, ident, "expiration")
        else:
            await notify_expiry(self.job_queue, wake)
