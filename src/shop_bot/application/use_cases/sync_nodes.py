from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable

from shop_bot.application.ports import NodeGateway, UnitOfWorkFactory
from shop_bot.domain.entities.node import NodeStatus
from shop_bot.domain.node_health import NodeProbeClaim


@dataclass(slots=True)
class SyncNodeStatus:
    uow_factory: UnitOfWorkFactory
    node_gateway: NodeGateway
    clock: Callable[[], datetime]
    concurrency: int = 10
    batch_size: int = 100
    probe_lease_seconds: int = 30
    interval_seconds: int = 60

    async def execute(self, *, node_id: int | None = None) -> dict[str, Any]:
        now = self.clock()
        async with self.uow_factory() as uow:
            claims = await uow.nodes.claim_due_probe_targets(
                now, now - timedelta(seconds=self.interval_seconds),
                self.batch_size, self.probe_lease_seconds, node_id=node_id,
            )
        # The claim transaction has committed before any network I/O.
        queue: asyncio.Queue[NodeProbeClaim] = asyncio.Queue()
        for claim in claims:
            queue.put_nowait(claim)
        synced = offline = 0

        async def worker() -> None:
            nonlocal synced, offline
            while True:
                try:
                    claim = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                result = await self._probe(claim)
                if result is NodeStatus.OFFLINE:
                    offline += 1
                elif result is not None:
                    synced += 1

        async with asyncio.TaskGroup() as group:
            for _ in range(min(self.concurrency, len(claims))):
                group.create_task(worker())
        return {"status": "ok", "synced": synced, "offline": offline}

    async def _probe(self, claim: NodeProbeClaim) -> NodeStatus | None:
        async with self.uow_factory() as uow:
            credential = await uow.nodes.get_active_credential(claim.node_id)

        snapshot = None
        error = None
        if credential is None:
            error = "No active node credential"
        else:
            try:
                snapshot = await self.node_gateway.get_snapshot(node=claim.node, credential=credential)
            except Exception as exc:
                error = str(exc) or type(exc).__name__

        completed = self.clock()
        status = snapshot.health_status if snapshot else NodeStatus.OFFLINE
        # A persistence error must propagate, not be misclassified as a network failure.
        async with self.uow_factory() as uow:
            accepted = await uow.nodes.finalize_probe(
                node_id=claim.node_id,
                lease_token=claim.lease_token,
                health_status=status.value,
                completed_at=completed,
                last_seen_at=completed if snapshot else None,
                last_error=error,
                capabilities=snapshot.capabilities if snapshot else {},
                metrics=snapshot.capacity.as_metrics_payload() if snapshot else {},
                status_payload=snapshot.status_payload if snapshot else {},
                inbounds=list(snapshot.inbounds) if snapshot else [],
                agent_version=snapshot.agent_version if snapshot else None,
            )
        return status if accepted else None
