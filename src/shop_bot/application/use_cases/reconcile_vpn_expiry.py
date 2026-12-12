"""Read the panel independently of settlement and correct only verified differences."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
from time import monotonic
from uuid import uuid4

from shop_bot.application.delivery import notify_committed
from shop_bot.application.job_names import JobName
from shop_bot.application.use_cases.revoke_vpn import RevokePlan, RevokeVpn
from shop_bot.application.use_cases.sync_vpn_expiry import (
    Destination, SyncVpnExpiry, destination, notify_expiry,
)
from shop_bot.domain.audit import AuditAggregateType, AuditEventName
from shop_bot.domain.entities.vpn_expiry import ExpiryStatus, VpnExpiryState, expiry_matches
from shop_bot.domain.repositories.interfaces import UnitOfWork
from shop_bot.domain.vpn.expiry import ExpiryFailure, ExpiryIssue

_LEASE = "vpn-expiry-scan"


@dataclass(slots=True)
class ReconcileVpnExpiry:
    sync: SyncVpnExpiry
    revoke: RevokeVpn
    scan_size: int = 100
    reads_per_minute: int = 12
    repairs_per_minute: int = 2
    interval_seconds: int = 21600
    priority_seconds: int = 300
    near_hours: int = 24

    async def metrics(self) -> dict[str, int | str]:
        async with self.sync.uow_factory() as uow:
            counts = await uow.expiry_scan.metrics(now=self.sync.clock())
        return {"mode": self.sync.policy.mode, **counts}

    async def _batch(self, now: datetime) -> list[tuple[int, bool]]:
        """Reserve part of each batch for ordinary profiles to avoid starvation."""
        policy = self.sync.policy
        near = now + timedelta(hours=self.near_hours)
        async with self.sync.uow_factory() as uow:
            cursor = await uow.expiry_scan.cursor()
            urgent = await uow.expiry_scan.candidates(
                direct=policy.direct, node_ids=policy.node_ids, priority=True,
                after_id=0, near=near, checked_before=now - timedelta(seconds=self.priority_seconds),
                limit=self.scan_size,
            )
            ordinary = await uow.expiry_scan.candidates(
                direct=policy.direct, node_ids=policy.node_ids, priority=False,
                after_id=cursor, near=near, checked_before=now - timedelta(seconds=self.interval_seconds),
                limit=self.scan_size,
            )
            if not ordinary and cursor:
                await uow.expiry_scan.advance(0)
                ordinary = await uow.expiry_scan.candidates(
                    direct=policy.direct, node_ids=policy.node_ids, priority=False,
                    after_id=0, near=near, checked_before=now - timedelta(seconds=self.interval_seconds),
                    limit=self.scan_size,
                )
        limit = min(self.scan_size, self.reads_per_minute)
        reserved = min(len(ordinary), max(1, limit // 3))
        if limit == 1 and now.minute % 2 == 0:
            reserved = 0
        fast = urgent[:limit - reserved]
        seen = set(fast)
        batch = [(ident, False) for ident in fast]
        batch.extend((ident, True) for ident in ordinary if ident not in seen)
        return batch[:limit]

    async def execute(self) -> dict[str, int | str]:
        if self.sync.policy.mode == "off":
            return {"status": "disabled"}
        started = monotonic()
        owner = uuid4()
        now = self.sync.clock()
        async with self.sync.uow_factory() as uow:
            if not await uow.maintenance.acquire_lease(
                lease_name=_LEASE, owner_token=owner, now=now, lease_seconds=self.sync.lease_seconds,
            ):
                return {"status": "in_progress"}
        counts: dict[str, int] = {}
        status = "completed"
        try:
            for ident, advance in await self._batch(now):
                outcome = await self.check(ident, repair=self.sync.policy.mode == "repair")
                counts[outcome] = counts.get(outcome, 0) + 1
                if outcome == "read_limit":
                    break
                async with self.sync.uow_factory() as uow:
                    if not await uow.maintenance.renew_lease(
                        lease_name=_LEASE, owner_token=owner, now=self.sync.clock(),
                        lease_seconds=self.sync.lease_seconds,
                    ):
                        status = "lease_lost"
                        break
                    if advance:
                        await uow.expiry_scan.advance(ident)
        finally:
            async with self.sync.uow_factory() as uow:
                await uow.maintenance.release_lease(lease_name=_LEASE, owner_token=owner)
        return {"status": status, "duration_ms": round((monotonic() - started) * 1000), **counts}

    async def check(
        self, configuration_id: int, *, repair: bool, reason: str | None = None,
    ) -> str:
        policy = self.sync.policy
        now = self.sync.clock()
        async with self.sync.uow_factory() as uow:
            row = await uow.vpn.get_configuration_with_endpoint(configuration_id)
            if row is None:
                return "missing"
            if reason is not None:
                await uow.audit.append(
                    event_name=AuditEventName(
                        AuditEventName.VPN_EXPIRY_RETRY_REQUESTED if repair
                        else AuditEventName.VPN_EXPIRY_CHECK_REQUESTED
                    ),
                    aggregate_type=AuditAggregateType.VPN_CONFIGURATION,
                    aggregate_id=configuration_id,
                    payload={"reason": reason, "mode": policy.mode},
                    created_at=now,
                )
            if not policy.includes(row["node_id"]) or (repair and policy.mode != "repair"):
                return "disabled"
            if row["status"] != "active" or row["desired_state"] != "active":
                return "inactive"
            snapshot = await uow.expiry.refresh(configuration_id, now=now)
            if snapshot.status == ExpiryStatus.PENDING:
                return "pending"
            if snapshot.desired_expires_at is None:
                # The existing subscription reconciler owns expired rights.
                return "no_access"
            try:
                remote = await destination(uow, snapshot, policy)
            except ExpiryFailure as exc:
                await uow.expiry.require_read(snapshot, reason=exc.issue.value, now=now)
                return exc.issue.value
            if not await uow.expiry_scan.reserve(now=now, repair=False, limit=self.reads_per_minute):
                return "read_limit"

        try:
            async with asyncio.timeout(self.sync.lease_seconds - 1):
                observed = await self.sync.read(remote)
        except (ExpiryFailure, ConnectionError, TimeoutError) as exc:
            issue = exc.issue if isinstance(exc, ExpiryFailure) else ExpiryIssue.UNAVAILABLE
            return await self._unavailable(snapshot, remote, issue, repair=repair)

        finished = self.sync.clock()
        async with self.sync.uow_factory() as uow:
            latest = await uow.expiry.refresh(configuration_id, now=finished)
            if latest != snapshot:
                return "stale"
            if not await self._same_route(uow, latest, remote, finished):
                return "stale"
            accepted = await uow.expiry.observe(
                configuration_id, vpn_generation=snapshot.vpn_generation,
                server_endpoint_id=snapshot.server_endpoint_id, expiry_revision=snapshot.expiry_revision,
                observed_expires_at=observed.expires_at, observed_at=finished,
            )
            if not accepted:
                return "stale"
            if expiry_matches(snapshot.desired_expires_at, observed.expires_at):
                return "confirmed"
            if not repair:
                return "mismatch"
            if not await self._repair_slot(uow, finished):
                return "repair_limit"
            task_id = await policy.plan(
                uow, configuration_id, event_key=f"scan:{uuid4()}", now=finished,
            )
        await notify_expiry(self.sync.job_queue, task_id)
        return "queued" if task_id is not None else "stale"

    async def _same_route(
        self, uow: UnitOfWork, latest: VpnExpiryState, remote: Destination, now: datetime,
    ) -> bool:
        # Keep the endpoint stable only for this short local commit. A read
        # from a previous route must never count as evidence for recovery.
        try:
            current = await destination(uow, latest, self.sync.policy, lock_endpoint=True)
        except ExpiryFailure as exc:
            issue = exc.issue
        else:
            if current.same_route(remote):
                return True
            issue = ExpiryIssue.WRONG_ENDPOINT
        await uow.expiry.require_read(latest, reason=issue.value, now=now)
        return False

    async def _repair_slot(self, uow: UnitOfWork, now: datetime) -> bool:
        return await uow.expiry_scan.reserve(now=now, repair=True, limit=self.repairs_per_minute)

    async def _unavailable(
        self, snapshot: VpnExpiryState, remote: Destination, issue: ExpiryIssue, *, repair: bool,
    ) -> str:
        ident = snapshot.vpn_configuration_id
        now = self.sync.clock()
        plan: RevokePlan | None = None
        async with self.sync.uow_factory() as uow:
            latest = await uow.expiry.refresh(ident, now=now)
            if latest != snapshot:
                return "stale"
            if issue == ExpiryIssue.MISSING and not await self._same_route(uow, latest, remote, now):
                return "stale"
            if not await uow.expiry.require_read(snapshot, reason=issue.value, now=now):
                return "stale"
            if (
                not repair or issue != ExpiryIssue.MISSING or snapshot.last_error != issue.value
                or snapshot.updated_at is None or now <= snapshot.updated_at
            ):
                return issue.value
            if not await self._repair_slot(uow, now):
                return "repair_limit"
            plan = await self.revoke.prepare_missing(uow, remote.client, now=now)
            if plan is None:
                return "stale"
            await uow.audit.append(
                event_name=AuditEventName.VPN_EXPIRY_RECOVERY_STARTED,
                aggregate_type=AuditAggregateType.VPN_CONFIGURATION, aggregate_id=ident,
                payload={"reason": issue.value, "generation": snapshot.vpn_generation},
                created_at=now,
            )
        if plan.panel_task_id is not None:
            await notify_committed(self.sync.job_queue, JobName.DISPATCH_PANEL_REVOKE_TASK, plan.panel_task_id)
        if plan.node_task_id is not None:
            await notify_committed(self.sync.job_queue, JobName.DISPATCH_NODE_TASK, plan.node_task_id)
        return "cleanup_required"
