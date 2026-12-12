from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

import pytest

from shop_bot.domain.entities.vpn_expiry import ExpiryStatus, VpnExpiryState
from shop_bot.domain.errors import DomainValidationError, InvalidStateTransition
from shop_bot.infrastructure.persistence.sqlalchemy.mappers import vpn_expiry_state_from_row

NOW = datetime(2027, 1, 21, tzinfo=UTC)
OLD = NOW + timedelta(days=10)
NEW = NOW + timedelta(days=40)


def test_target_is_not_evidence_and_failed_read_keeps_last_observation() -> None:
    state = VpnExpiryState(1, 2, 1)
    assert state.status == "no_access"
    with pytest.raises(InvalidStateTransition):
        state.schedule()
    paid = state.with_target(NEW)
    assert paid.status == "unknown"
    pending = paid.schedule()
    assert pending.expiry_revision == 1 and pending.status == "pending"
    assert pending.observed_at is pending.observed_expires_at is None
    mismatch = pending.observed(OLD, NOW)
    assert mismatch.status == "mismatch" and mismatch.last_error == "expiry_mismatch"
    failed = mismatch.schedule().with_error("timeout")
    assert failed.last_error == "timeout"
    assert (failed.observed_at, failed.observed_expires_at) == (NOW, OLD)
    confirmed = failed.observed(NEW, NOW + timedelta(seconds=1))
    assert confirmed.status == "confirmed" and confirmed.last_error is None
    assert confirmed.observed(OLD, NOW) is confirmed
    assert confirmed.observed(OLD, confirmed.observed_at) is confirmed
    assert confirmed.with_target(None).status == "no_access"
    assert confirmed.with_target(None).observed_expires_at == NEW
    reverted = confirmed.with_target(OLD).schedule().with_target(NEW)
    assert reverted.status == "recheck"
    assert reverted.observed(NEW, NOW + timedelta(seconds=2)).status == "confirmed"


def test_observation_is_bound_to_profile_endpoint_generation_and_revision() -> None:
    state = VpnExpiryState(1, 2, 1).with_target(NEW).schedule()
    assert state.matches(1, 2, 1, 1)
    for args in ((3, 2, 1, 1), (1, 3, 1, 1), (1, 2, 2, 1), (1, 2, 1, 2)):
        assert not state.matches(*args)
    assert state.with_target(NEW) is state
    assert state.with_target(OLD).schedule().expiry_revision == 2


def test_mapper_preserves_revision_reason_and_normalizes_timestamp() -> None:
    state = vpn_expiry_state_from_row(dict(
        vpn_configuration_id=7, server_endpoint_id=5, vpn_generation=3,
        expiry_revision=4, status="mismatch", last_error="timeout", updated_at=NOW,
        desired_expires_at=NEW.astimezone(timezone(timedelta(hours=3))),
        observed_expires_at=OLD, observed_at=NOW,
    ))
    assert state.matches(7, 5, 3, 4)
    assert state.status is ExpiryStatus.MISMATCH
    assert state.last_error == "timeout"
    assert state.desired_expires_at.tzinfo is UTC
    assert (state.desired_expires_at, state.observed_expires_at, state.observed_at) == (NEW, OLD, NOW)
    with pytest.raises(DomainValidationError):
        replace(state, observed_at=None)
    with pytest.raises(DomainValidationError):
        state.with_target(OLD.replace(tzinfo=None))
    with pytest.raises(DomainValidationError):
        replace(state, expiry_revision=-1)
