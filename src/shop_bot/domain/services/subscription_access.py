"""Paid time coverage for a single subscription, with half-open intervals."""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

from shop_bot.domain.entities.subscription import SubscriptionPeriod, SubscriptionStatus


@dataclass(frozen=True, slots=True)
class SubscriptionAccess:
    current: SubscriptionPeriod | None = None
    access_until: datetime | None = None
    next_starts_at: datetime | None = None

    @property
    def has_access(self) -> bool:
        return self.current is not None


def calculate_access(
    *,
    now: datetime,
    status: SubscriptionStatus | str,
    periods: Iterable[SubscriptionPeriod],
    previous: SubscriptionAccess = SubscriptionAccess(),
) -> SubscriptionAccess:
    """Fold a set of periods or the next page ordered by start time.

    Pages must be from the same snapshot and subscription. The first gap
    terminates the current chain, even if later pages contain paid time.
    """
    if status != SubscriptionStatus.ACTIVE:
        return SubscriptionAccess()
    if previous.next_starts_at is not None:
        return previous

    current = previous.current
    until = previous.access_until
    eligible = (p for p in periods if p.is_paid and p.expires_at > now)
    for period in sorted(eligible, key=lambda p: (p.starts_at, p.expires_at, p.id or 0)):
        if period.starts_at > (until or now):
            return SubscriptionAccess(current, until, period.starts_at)
        # Keep the original API's longest period covering now separate from
        # any extensions which have not started yet.
        if period.contains(now) and (current is None or period.expires_at > current.expires_at):
            current = period
        if until is None or period.expires_at > until:
            until = period.expires_at
    return SubscriptionAccess(current, until)
