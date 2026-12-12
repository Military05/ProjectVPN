"""Expiry-only contract. A write never provisions or enables a client."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal
from uuid import UUID

from shop_bot.domain.entities.vpn_expiry import as_utc
from shop_bot.domain.errors import DomainValidationError


class ExpiryIssue(StrEnum):
    UNAVAILABLE = "expiry_unavailable"
    BUSY = "expiry_busy"
    UNVERIFIED = "expiry_unverified"
    UNSUPPORTED = "expiry_unsupported"
    INVALID = "expiry_unknown"
    WRONG_ENDPOINT = "expiry_wrong_endpoint"
    MISSING = "expiry_client_missing"
    AMBIGUOUS = "expiry_client_ambiguous"
    DISABLED = "expiry_client_disabled"
    STALE = "expiry_stale"
    CHANGED = "expiry_client_changed"

    @property
    def retryable(self) -> bool:
        return self in (self.UNAVAILABLE, self.BUSY, self.UNVERIFIED)


class ExpiryFailure(RuntimeError):
    def __init__(self, issue: ExpiryIssue) -> None:
        super().__init__(issue.value)
        self.issue = issue


@dataclass(frozen=True, slots=True)
class ExpiryClient:
    client_uuid: UUID
    inbound_id: str
    vpn_configuration_id: int
    server_endpoint_id: int
    vpn_generation: int
    expiry_revision: int

    def __post_init__(self) -> None:
        if not isinstance(self.client_uuid, UUID) or not self.inbound_id.strip():
            raise DomainValidationError("Expiry requires the original VPN client and inbound")
        if min(self.vpn_configuration_id, self.server_endpoint_id, self.vpn_generation) < 1:
            raise DomainValidationError("Invalid VPN configuration, endpoint or generation")
        if self.expiry_revision < 0:
            raise DomainValidationError("Invalid expiry revision")

    @property
    def idempotency_key(self) -> str:
        return f"expiry:{self.vpn_configuration_id}:{self.vpn_generation}:{self.expiry_revision}"


def _finite(value: datetime) -> datetime:
    value = as_utc(value)
    if value <= datetime(1970, 1, 1, tzinfo=UTC):
        raise DomainValidationError("Expiry must be a positive absolute timestamp")
    return value


@dataclass(frozen=True, slots=True)
class UpdateClient:
    client: ExpiryClient
    expires_at: datetime

    def __post_init__(self) -> None:
        if not self.client.expiry_revision:
            raise DomainValidationError("An expiry update requires a revision")
        object.__setattr__(self, "expires_at", _finite(self.expires_at))


@dataclass(frozen=True, slots=True)
class ExpiryReading:
    client: ExpiryClient
    expires_at: datetime
    outcome: Literal["read", "unchanged", "updated"] = "read"

    def __post_init__(self) -> None:
        object.__setattr__(self, "expires_at", _finite(self.expires_at))
