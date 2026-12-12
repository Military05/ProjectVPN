"""One subscription target, the last reliable read and independently leased work."""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from uuid import UUID

from shop_bot.domain.errors import DomainValidationError, InvalidStateTransition


class ExpiryStatus(StrEnum):
    NO_ACCESS = "no_access"
    UNKNOWN = "unknown"
    RECHECK = "recheck"
    PENDING = "pending"
    CONFIRMED = "confirmed"
    MISMATCH = "mismatch"


def as_utc(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise DomainValidationError("Expiry timestamps must have a time zone")
    return value.astimezone(UTC)


def expiry_matches(desired: datetime, observed: datetime) -> bool:
    """Compare exact UTC values, allowing the panel to truncate to a millisecond."""
    desired = as_utc(desired)
    return observed == desired or observed == desired.replace(
        microsecond=desired.microsecond // 1000 * 1000,
    )


def _status(desired: datetime | None, observed: datetime | None) -> ExpiryStatus:
    if desired is None:
        return ExpiryStatus.NO_ACCESS
    if observed is None:
        return ExpiryStatus.UNKNOWN
    return ExpiryStatus.CONFIRMED if expiry_matches(desired, observed) else ExpiryStatus.MISMATCH


@dataclass(frozen=True, slots=True)
class VpnExpiryState:
    vpn_configuration_id: int
    server_endpoint_id: int
    vpn_generation: int
    expiry_revision: int = 0
    desired_expires_at: datetime | None = None
    observed_expires_at: datetime | None = None
    observed_at: datetime | None = None
    status: ExpiryStatus = ExpiryStatus.NO_ACCESS
    last_error: str | None = None
    updated_at: datetime | None = None

    def __post_init__(self) -> None:
        if self.vpn_generation <= 0 or self.expiry_revision < 0:
            raise DomainValidationError("Invalid VPN generation or expiry revision")
        if (self.observed_expires_at is None) != (self.observed_at is None):
            raise DomainValidationError("An observation needs both the expiry and the read time")
        for field in ("desired_expires_at", "observed_expires_at", "observed_at", "updated_at"):
            if (value := getattr(self, field)) is not None:
                object.__setattr__(self, field, as_utc(value))
        if self.status == ExpiryStatus.PENDING:
            if self.desired_expires_at is None or self.expiry_revision == 0:
                raise DomainValidationError("Pending expiry requires a target and a revision")
        elif self.status == ExpiryStatus.RECHECK:
            if (
                self.desired_expires_at is None or self.observed_expires_at is None
                or not expiry_matches(self.desired_expires_at, self.observed_expires_at)
            ):
                raise DomainValidationError("Recheck requires an earlier matching observation")
        elif self.status != _status(self.desired_expires_at, self.observed_expires_at):
            raise DomainValidationError("Expiry status disagrees with the stored dates")

    def matches(self, configuration_id: int, endpoint_id: int, generation: int, revision: int) -> bool:
        return (
            self.vpn_configuration_id == configuration_id
            and self.server_endpoint_id == endpoint_id
            and self.vpn_generation == generation
            and self.expiry_revision == revision
        )

    def with_target(self, target: datetime | None) -> VpnExpiryState:
        if target == self.desired_expires_at:
            return self
        status = _status(target, self.observed_expires_at)
        # A refund can undo the target while an earlier operation is still in flight.
        # Only a new read, never a new target, may establish confirmation.
        if status == ExpiryStatus.CONFIRMED:
            status = ExpiryStatus.RECHECK
        return replace(
            self, desired_expires_at=target, status=status,
            last_error="expiry_mismatch" if status == ExpiryStatus.MISMATCH else None,
        )

    def schedule(self) -> VpnExpiryState:
        if self.status not in (ExpiryStatus.UNKNOWN, ExpiryStatus.RECHECK, ExpiryStatus.MISMATCH):
            raise InvalidStateTransition("No new expiry correction is needed")
        return replace(self, expiry_revision=self.expiry_revision + 1, status=ExpiryStatus.PENDING)

    def observed(self, expires_at: datetime, at: datetime) -> VpnExpiryState:
        """Only a successful read can move the observation watermark."""
        at = as_utc(at)
        if self.updated_at is not None and at < self.updated_at:
            return self
        # A fenced task may finish in the same clock tick as an earlier
        # revision. Independent reads must advance the observation watermark.
        if self.observed_at is not None and (
            at < self.observed_at or (at == self.observed_at and self.status != ExpiryStatus.PENDING)
        ):
            return self
        status = _status(self.desired_expires_at, expires_at)
        return replace(
            self, observed_expires_at=expires_at, observed_at=at, status=status,
            last_error="expiry_mismatch" if status == ExpiryStatus.MISMATCH else None,
        )

    def require_read(self, reason: str) -> VpnExpiryState:
        status = _status(self.desired_expires_at, self.observed_expires_at)
        if status == ExpiryStatus.CONFIRMED:
            status = ExpiryStatus.RECHECK
        return replace(self.with_error(reason), status=status)

    def with_error(self, reason: str) -> VpnExpiryState:
        if not reason.strip():
            raise DomainValidationError("An expiry error needs a reason")
        return replace(self, last_error=reason)


class ExpiryTaskStatus(StrEnum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass(frozen=True, slots=True)
class VpnExpiryTask:
    id: int
    vpn_configuration_id: int
    server_endpoint_id: int
    vpn_generation: int
    expiry_revision: int
    desired_expires_at: datetime
    event_key: str
    idempotency_key: str
    status: ExpiryTaskStatus
    attempts: int
    next_retry_at: datetime
    lease_token: UUID | None
    lease_expires_at: datetime | None
    last_error: str | None
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None
    journal_node_id: int | None = None
    journal_retired_at: datetime | None = None

    def ready(self, now: datetime) -> bool:
        if self.status == ExpiryTaskStatus.PENDING:
            return self.next_retry_at <= now
        return (
            self.status == ExpiryTaskStatus.IN_PROGRESS
            and self.lease_expires_at is not None and self.lease_expires_at <= now
        )

    def owned_by(self, token: UUID, now: datetime) -> bool:
        return (
            self.status == ExpiryTaskStatus.IN_PROGRESS
            and self.lease_token == token
            and self.lease_expires_at is not None and self.updated_at <= now < self.lease_expires_at
        )
