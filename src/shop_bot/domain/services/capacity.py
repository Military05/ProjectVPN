from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from shop_bot.domain.services.node_selection import NodeAvailabilityPolicy, NodeSelectionCandidate


@dataclass(frozen=True, slots=True)
class CapacityPolicy:
    enabled: bool = False
    hold_minutes: int = 15
    direct_quota: int = 0
    managed_nodes: frozenset[int] = frozenset()
    stale_seconds: int = 180
    reopen_seconds: int = 60
    sales_paused: bool = False

    @property
    def availability(self) -> NodeAvailabilityPolicy:
        return NodeAvailabilityPolicy(self.stale_seconds)

    def evaluate(self, row: Mapping[str, Any], now: datetime, *, paid: bool = False) -> tuple[NodeSelectionCandidate, str]:
        direct = row["node_id"] is None
        candidate = NodeSelectionCandidate(
            node_id=row["pool_id"], endpoint_id=row["server_endpoint_id"],
            node_status="online" if direct else row["health_status"] or "unknown",
            is_enabled=row["enabled"], last_checked_at=now if direct else row["last_checked_at"],
            active_clients=0 if direct else row["active_clients"],
            max_clients=self.direct_quota if direct else row["max_clients"],
            selection_weight=row["selection_weight"] or 1,
            local_reserved_clients=int(row["assigned"]), held_clients=int(row["held"]),
            managed=direct or row["pool_id"] in self.managed_nodes,
        )
        if not candidate.is_enabled or (not row["sales_enabled"] and not paid):
            return candidate, "maintenance"
        if not candidate.max_clients or candidate.active_clients is None:
            return candidate, "unverified"
        if not candidate.last_checked_at or candidate.last_checked_at < now - timedelta(seconds=self.stale_seconds):
            return candidate, "stale"
        if candidate.node_status not in ("online", "degraded"):
            return candidate, "offline"
        if not self.availability.eligible(candidate, now):
            return candidate, "full"
        if not paid and row["blocked_at"] is not None:
            return candidate, "stabilizing"
        return candidate, "open"
