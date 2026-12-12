"""Shared worker outcome. Its scope is one job, never the entire checkout."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from shop_bot.application.job_names import JobName
from shop_bot.domain.entities.node import PROVISION_SUCCESS_STATUSES, REVOKE_SUCCESS_STATUSES


class OperationState(StrEnum):
    ACCEPTED = "accepted"
    IN_PROGRESS = "in_progress"
    CONFIRMED = "confirmed"
    NEEDS_REVIEW = "needs_review"
    REJECTED = "rejected"


_CONFIRMED = {
    JobName.RECONCILE_PAYMENTS: {"ok"},
    JobName.PROCESS_PAYMENT_EVENT: {"processed"},
    JobName.PROVISION_SUBSCRIPTION: {"active"},
    JobName.REVOKE_VPN_CONFIGURATION: {"revoked", "succeeded"},
    JobName.DISPATCH_VPN_EXPIRY: {"succeeded"},
    JobName.DISPATCH_NODE_TASK: {"succeeded", *PROVISION_SUCCESS_STATUSES, *REVOKE_SUCCESS_STATUSES},
    JobName.DISPATCH_PANEL_PROVISION_TASK: {"succeeded"},
    JobName.DISPATCH_PANEL_REVOKE_TASK: {"succeeded"},
}
_RUNNING = {
    "in_progress", "provisioning", "revoking", "scheduled", "retry_scheduled",
    "cleanup_required", "waiting_for_node_capacity", "node_unavailable",
}
_STOPPED = {
    "rejected", "ignored", "cancelled", "reselect", "skipped_current_access", "no_current_access",
    "ended", "expired", "disabled",
}


def _state(job: JobName, status: str) -> OperationState:
    if status in _CONFIRMED[job]:
        return OperationState.CONFIRMED
    if status in {"queued", "pending"}:
        return OperationState.ACCEPTED
    if status in _RUNNING:
        return OperationState.IN_PROGRESS
    if status in _STOPPED:
        return OperationState.REJECTED
    # Failed delivery or an expired lease cannot prove remote non-execution.
    return OperationState.NEEDS_REVIEW


@dataclass(frozen=True, slots=True)
class OperationResult:
    job: JobName
    state: OperationState
    details: Mapping[str, Any]

    @classmethod
    def from_response(cls, job: JobName, response: Mapping[str, Any]) -> OperationResult:
        return cls(job, _state(job, str(response.get("status", ""))), MappingProxyType(dict(response)))

    def as_legacy(self) -> dict[str, Any]:
        """Keep the original reason, identifiers and absent/nullable fields intact."""
        return dict(self.details)
