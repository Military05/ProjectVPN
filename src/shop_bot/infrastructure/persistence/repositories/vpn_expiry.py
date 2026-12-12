"""Transactional expiry planning. No network I/O or queue dispatch in this layer."""
from __future__ import annotations

from dataclasses import asdict, replace
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import ColumnElement, Select, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from shop_bot.domain.entities.vpn import VpnConfiguration
from shop_bot.domain.entities.vpn_expiry import (
    ExpiryStatus,
    ExpiryTaskStatus,
    VpnExpiryState,
    VpnExpiryTask,
    as_utc,
)
from shop_bot.domain.errors import DomainValidationError, InvalidStateTransition
from shop_bot.infrastructure.persistence.repositories.subscriptions import SubscriptionRepository
from shop_bot.infrastructure.persistence.repositories.vpn import VpnRepository
from shop_bot.infrastructure.persistence.sqlalchemy.mappers import (
    vpn_expiry_state_from_row,
    vpn_expiry_task_from_row,
)
from shop_bot.infrastructure.persistence.sqlalchemy.tables import (
    server_endpoints,
    vpn_configurations,
    vpn_expiry_states as states,
    vpn_expiry_tasks as tasks,
)


class VpnExpiryRepository:
    def __init__(self, connection: AsyncConnection) -> None:
        self.connection = connection
        self._subscriptions = SubscriptionRepository(connection)
        self._vpn = VpnRepository(connection)

    async def get_state(self, vpn_configuration_id: int) -> VpnExpiryState | None:
        """A previous generation's observation never describes a replacement."""
        profile = vpn_configurations.c
        result = await self.connection.execute(
            select(states).join(vpn_configurations).where(
                states.c.vpn_configuration_id == vpn_configuration_id,
                states.c.vpn_generation == profile.generation,
                states.c.server_endpoint_id == profile.server_endpoint_id,
            )
        )
        row = result.mappings().one_or_none()
        return vpn_expiry_state_from_row(row) if row is not None else None

    async def _save(self, state: VpnExpiryState, now: datetime) -> None:
        values = asdict(state)
        configuration_id = values.pop("vpn_configuration_id")
        values["updated_at"] = now
        await self.connection.execute(
            insert(states).values(vpn_configuration_id=configuration_id, **values)
            .on_conflict_do_update(index_elements=[states.c.vpn_configuration_id], set_=values)
        )

    async def _lock_profile(self, configuration_id: int) -> VpnConfiguration:
        # ADR 0002: first read the link, then subscription -> profile. The profile
        # serializes even the very first plan when there is no state row to lock.
        subscription_id = await self.connection.scalar(
            select(vpn_configurations.c.subscription_id)
            .where(vpn_configurations.c.vpn_configuration_id == configuration_id)
        )
        if subscription_id is None:
            raise LookupError("Unknown VPN configuration")
        await self._subscriptions.get_entity(subscription_id, for_update=True)
        profile = await self._vpn.get_entity(configuration_id, for_update=True)
        if profile is None or profile.subscription_id != subscription_id:
            raise InvalidStateTransition("VPN configuration changed subscription")
        return profile

    async def _snapshot(
        self, profile: VpnConfiguration, now: datetime
    ) -> tuple[VpnExpiryState | None, VpnExpiryState]:
        """Return persisted and recalculated state. Only the caller decides what to commit."""
        assert profile.id is not None
        result = await self.connection.execute(
            select(states).where(states.c.vpn_configuration_id == profile.id)
        )
        row = result.mappings().one_or_none()
        previous = vpn_expiry_state_from_row(row) if row is not None else None
        state = previous
        if state is None or state.vpn_generation != profile.generation:
            state = VpnExpiryState(profile.id, profile.server_endpoint_id, profile.generation)
        elif state.server_endpoint_id != profile.server_endpoint_id:
            # Even an unexpected endpoint change cannot recycle a revision number.
            state = VpnExpiryState(
                profile.id, profile.server_endpoint_id, profile.generation, state.expiry_revision,
            )
        elif state.updated_at is not None and now < state.updated_at:
            return state, state
        target = None
        if profile.desired_state == "active" and profile.status in ("active", "provisioning"):
            target = await self._subscriptions.access_until(profile.subscription_id, now)
        return previous, state.with_target(target)

    async def refresh(self, vpn_configuration_id: int, *, now: datetime) -> VpnExpiryState:
        """Record paid coverage only. Issuance is not confirmation from the panel."""
        now = as_utc(now)
        previous, state = await self._snapshot(await self._lock_profile(vpn_configuration_id), now)
        if state != previous:
            await self._save(state, now)
            state = replace(state, updated_at=now)
        return state

    async def _find_task(
        self, *conditions: ColumnElement[bool], lock: bool = False
    ) -> VpnExpiryTask | None:
        query = select(tasks).where(*conditions)
        if lock:
            query = query.with_for_update()
        row = (await self.connection.execute(query)).mappings().one_or_none()
        return vpn_expiry_task_from_row(row) if row is not None else None

    async def get_task(self, task_id: int) -> VpnExpiryTask | None:
        return await self._find_task(tasks.c.vpn_expiry_task_id == task_id)

    async def plan(
        self, vpn_configuration_id: int, *, event_key: str, now: datetime
    ) -> VpnExpiryTask | None:
        """Resolve the current entitlement under lock, never trust an event payload's date."""
        if not event_key.strip():
            raise DomainValidationError("Missing expiry event key")
        now = as_utc(now)
        profile = await self._lock_profile(vpn_configuration_id)
        scope = (
            tasks.c.vpn_configuration_id == vpn_configuration_id,
            tasks.c.vpn_generation == profile.generation,
        )
        # No task lock here: a finalizer can already own it while waiting for the profile.
        replay = await self._find_task(*scope, tasks.c.event_key == event_key)
        if replay is not None:
            return replay
        previous, state = await self._snapshot(profile, now)
        if state.updated_at is not None and now < state.updated_at:
            return None
        if profile.status != "active" or state.status in (
            ExpiryStatus.NO_ACCESS, ExpiryStatus.CONFIRMED, ExpiryStatus.PENDING,
        ):
            # A different event with no change is a no-op, not an alias for an older task.
            if state != previous:
                await self._save(state, now)
            return None

        state = state.schedule()
        await self._save(state, now)
        key = f"expiry:{vpn_configuration_id}:{profile.generation}:{state.expiry_revision}"
        result = await self.connection.execute(
            tasks.insert().values(
                vpn_configuration_id=vpn_configuration_id,
                server_endpoint_id=profile.server_endpoint_id,
                vpn_generation=profile.generation,
                expiry_revision=state.expiry_revision,
                desired_expires_at=state.desired_expires_at,
                event_key=event_key,
                idempotency_key=key,
                next_retry_at=now,
                created_at=now,
                updated_at=now,
            ).returning(tasks)
        )
        return vpn_expiry_task_from_row(result.mappings().one())

    @staticmethod
    def _delivery_ids(direct: bool, node_ids: frozenset[int] | None) -> Select:
        query = select(tasks.c.vpn_expiry_task_id)
        if node_ids is None:
            return query
        node_id = server_endpoints.c.node_id
        permitted = node_id.in_(node_ids)
        if direct:
            permitted = permitted | node_id.is_(None)
        return query.join(server_endpoints).where(permitted)

    async def list_due_task_ids(
        self, now: datetime, limit: int = 100, *, direct: bool = True,
        node_ids: frozenset[int] | None = None,
    ) -> list[int]:
        ids = await self.connection.scalars(
            self._delivery_ids(direct, node_ids)
            .where(tasks.c.status == "pending", tasks.c.next_retry_at <= now)
            .order_by(tasks.c.next_retry_at, tasks.c.vpn_expiry_task_id).limit(limit)
        )
        return list(ids)

    async def list_stale_task_ids(
        self, now: datetime, limit: int = 100, *, direct: bool = True,
        node_ids: frozenset[int] | None = None,
    ) -> list[int]:
        ids = await self.connection.scalars(
            self._delivery_ids(direct, node_ids)
            .where(tasks.c.status == "in_progress", tasks.c.lease_expires_at <= now)
            .order_by(tasks.c.lease_expires_at, tasks.c.vpn_expiry_task_id).limit(limit)
        )
        return list(ids)

    async def _finish(
        self, task: VpnExpiryTask, now: datetime, status: ExpiryTaskStatus, error: str | None,
    ) -> None:
        await self.connection.execute(
            update(tasks).where(tasks.c.vpn_expiry_task_id == task.id).values(
                status=status, last_error=error, completed_at=now, updated_at=now,
                lease_token=None, lease_expires_at=None,
            )
        )

    async def _current(self, task: VpnExpiryTask, now: datetime) -> VpnExpiryState | None:
        """Called only after acquiring the task lock. Cancel obsolete work lazily."""
        profile = await self._lock_profile(task.vpn_configuration_id)
        if (
            profile.generation == task.vpn_generation
            and profile.server_endpoint_id == task.server_endpoint_id
            and profile.status == "active" and profile.desired_state == "active"
        ):
            state = await self.get_state(task.vpn_configuration_id)
            if (
                state is not None and state.status == ExpiryStatus.PENDING
                and state.expiry_revision == task.expiry_revision
                and state.desired_expires_at == task.desired_expires_at
            ):
                # A stale task must never recalculate a newer revision using its old clock.
                if state.updated_at is not None and now < state.updated_at:
                    return None
                target = await self._subscriptions.access_until(profile.subscription_id, now)
                if target == task.desired_expires_at:
                    return state
                await self._save(state.with_target(target), now)
        await self._finish(task, now, ExpiryTaskStatus.CANCELLED, "superseded")
        return None

    async def claim(
        self, task_id: int, *, now: datetime, lease_seconds: int = 60
    ) -> VpnExpiryTask | None:
        now = as_utc(now)
        if lease_seconds <= 0:
            raise DomainValidationError("Expiry lease must be positive")
        task = await self._find_task(tasks.c.vpn_expiry_task_id == task_id, lock=True)
        if task is None or not task.ready(now) or await self._current(task, now) is None:
            return None
        # _current holds the profile lock. A newer revision waits for the
        # previous physical operation to return or lose its bounded lease.
        if await self.busy(task.vpn_configuration_id, now=now):
            return None
        result = await self.connection.execute(
            update(tasks).where(tasks.c.vpn_expiry_task_id == task_id).values(
                status="in_progress", attempts=task.attempts + 1, updated_at=now,
                lease_token=uuid4(), lease_expires_at=now + timedelta(seconds=lease_seconds),
            ).returning(tasks)
        )
        return vpn_expiry_task_from_row(result.mappings().one())

    async def busy(self, configuration_id: int, *, now: datetime) -> bool:
        return bool(await self.connection.scalar(
            select(tasks.c.vpn_expiry_task_id).where(
                tasks.c.vpn_configuration_id == configuration_id, tasks.c.status == "in_progress",
                tasks.c.lease_expires_at > now,
            ).limit(1)
        ))

    async def fail(
        self, task_id: int, *, lease_token: UUID, error: str, now: datetime,
    ) -> bool:
        task = await self._find_task(tasks.c.vpn_expiry_task_id == task_id, lock=True)
        if task is None or not task.owned_by(lease_token, now):
            return False
        state = await self._current(task, now)
        if state is None:
            return False
        await self._save(state.require_read(error), now)
        await self._finish(task, now, ExpiryTaskStatus.FAILED, error)
        return True

    async def require_read(
        self, snapshot: VpnExpiryState, *, reason: str, now: datetime,
        supersede_attempt: int | None = None,
    ) -> bool:
        profile = await self._lock_profile(snapshot.vpn_configuration_id)
        if profile.status != "active" or profile.desired_state != "active":
            return False
        current = await self.get_state(snapshot.vpn_configuration_id)
        if current != snapshot or (current.updated_at and now < current.updated_at):
            return False
        if current.status == ExpiryStatus.PENDING:
            if supersede_attempt is None:
                return False
            # A late write can invalidate an observation that is still in flight.
            # Read without locking the task. Its finalizer needs our profile lock.
            active = await self.current_task(current)
            if (
                active is None or active.id != supersede_attempt
                or active.status != ExpiryTaskStatus.IN_PROGRESS
            ):
                return False
        await self._save(current.require_read(reason), now)
        return True

    async def current_task(self, state: VpnExpiryState) -> VpnExpiryTask | None:
        return await self._find_task(
            tasks.c.vpn_configuration_id == state.vpn_configuration_id,
            tasks.c.vpn_generation == state.vpn_generation,
            tasks.c.expiry_revision == state.expiry_revision,
        )

    async def bind_journal(self, task: VpnExpiryTask, node_id: int) -> bool:
        result = await self.connection.execute(
            update(tasks).where(
                tasks.c.vpn_expiry_task_id == task.id,
                tasks.c.status == "in_progress", tasks.c.lease_token == task.lease_token,
                tasks.c.journal_node_id.is_(None) | (tasks.c.journal_node_id == node_id),
            ).values(journal_node_id=node_id).returning(tasks.c.vpn_expiry_task_id)
        )
        return result.scalar_one_or_none() is not None

    async def list_terminal_unretired_tasks(
        self, *, node_ids: frozenset[int], limit: int = 100,
    ) -> list[VpnExpiryTask]:
        result = await self.connection.execute(
            select(tasks).where(
                tasks.c.status.in_(("succeeded", "failed", "cancelled")),
                tasks.c.journal_node_id.in_(node_ids), tasks.c.journal_retired_at.is_(None),
            ).order_by(tasks.c.vpn_expiry_task_id).limit(limit)
        )
        return [vpn_expiry_task_from_row(row) for row in result.mappings()]

    async def mark_task_journal_retired(
        self, *, task_id: int, idempotency_key: str, retired_at: datetime,
    ) -> bool:
        return (await self.connection.scalar(
            update(tasks).where(
                tasks.c.vpn_expiry_task_id == task_id, tasks.c.idempotency_key == idempotency_key,
                tasks.c.journal_node_id.is_not(None), tasks.c.journal_retired_at.is_(None),
                tasks.c.status.in_(("succeeded", "failed", "cancelled")),
            ).values(journal_retired_at=retired_at).returning(tasks.c.vpn_expiry_task_id)
        )) is not None

    async def complete(
        self, task_id: int, *, lease_token: UUID, observed_expires_at: datetime,
        observed_at: datetime, now: datetime,
    ) -> bool:
        """True only for a matching read made within the current attempt."""
        now, observed_at = as_utc(now), as_utc(observed_at)
        task = await self._find_task(tasks.c.vpn_expiry_task_id == task_id, lock=True)
        if task is None or not task.owned_by(lease_token, now):
            return False
        if not task.updated_at <= observed_at <= now:
            return False
        state = await self._current(task, now)
        if state is None:
            return False
        result = state.observed(observed_expires_at, observed_at)
        if result is state:
            return False
        await self._save(result, now)
        matched = result.status == ExpiryStatus.CONFIRMED
        status = ExpiryTaskStatus.SUCCEEDED if matched else ExpiryTaskStatus.FAILED
        await self._finish(task, now, status, result.last_error)
        return matched

    async def retry(
        self, task_id: int, *, lease_token: UUID, error: str, next_retry_at: datetime, now: datetime,
    ) -> bool:
        now, next_retry_at = as_utc(now), as_utc(next_retry_at)
        task = await self._find_task(tasks.c.vpn_expiry_task_id == task_id, lock=True)
        if task is None or not task.owned_by(lease_token, now):
            return False
        if next_retry_at < now:
            raise DomainValidationError("Retry cannot precede the failure")
        state = await self._current(task, now)
        if state is None:
            return False
        await self._save(state.with_error(error), now)
        await self.connection.execute(
            update(tasks).where(tasks.c.vpn_expiry_task_id == task_id).values(
                status="pending", last_error=error, updated_at=now, next_retry_at=next_retry_at,
                lease_token=None, lease_expires_at=None,
            )
        )
        return True

    async def observe(
        self, vpn_configuration_id: int, *, vpn_generation: int, server_endpoint_id: int,
        expiry_revision: int, observed_expires_at: datetime, observed_at: datetime,
    ) -> bool:
        """Accept an independent read. Only the lease owner may close a pending operation."""
        profile = await self._lock_profile(vpn_configuration_id)
        if profile.status != "active" or profile.desired_state != "active":
            return False
        state = await self.get_state(vpn_configuration_id)
        if state is None or state.status == ExpiryStatus.PENDING or not state.matches(
            vpn_configuration_id, server_endpoint_id, vpn_generation, expiry_revision,
        ):
            return False
        result = state.observed(observed_expires_at, observed_at)
        if result is state:
            return False
        await self._save(result, observed_at)
        return True
