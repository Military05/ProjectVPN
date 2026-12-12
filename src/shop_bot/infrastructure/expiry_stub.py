"""In-memory clients for local smoke tests and the node's stub runtime."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from shop_bot.domain.errors import DomainValidationError
from shop_bot.domain.vpn.expiry import (
    ExpiryClient, ExpiryFailure, ExpiryIssue, ExpiryReading, UpdateClient,
)


def stub_read(clients: dict[str, dict[str, Any]], ref: ExpiryClient) -> ExpiryReading:
    row = clients.get(str(ref.client_uuid))
    if row is None:
        raise ExpiryFailure(ExpiryIssue.MISSING)
    if str(row["inbound_id"]) != ref.inbound_id:
        raise ExpiryFailure(ExpiryIssue.WRONG_ENDPOINT)
    if row.get("enable", True) is not True:
        raise ExpiryFailure(ExpiryIssue.DISABLED)
    value = row.get("expires_at")
    try:
        if isinstance(value, str):
            value = datetime.fromisoformat(value)
        if not isinstance(value, datetime):
            raise ExpiryFailure(ExpiryIssue.INVALID)
        return ExpiryReading(ref, value)
    except (ValueError, DomainValidationError) as exc:
        raise ExpiryFailure(ExpiryIssue.INVALID) from exc


def stub_update(clients: dict[str, dict[str, Any]], update: UpdateClient) -> ExpiryReading:
    ref = update.client
    previous = stub_read(clients, ref)
    row = clients[str(ref.client_uuid)]
    version = (ref.vpn_generation, ref.expiry_revision)
    if version < row.get("version", (0, 0)) or (
        version == row.get("version") and row["target"] != update.expires_at
    ):
        raise ExpiryFailure(ExpiryIssue.STALE)
    row.update(version=version, target=update.expires_at)
    if previous.expires_at == update.expires_at:
        return ExpiryReading(ref, previous.expires_at, "unchanged")
    row["expires_at"] = update.expires_at
    return ExpiryReading(ref, update.expires_at, "updated")
