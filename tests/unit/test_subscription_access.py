from datetime import UTC, datetime, timedelta
from itertools import permutations

import pytest

from shop_bot.apps.bot.handlers import _home_screen, _my_vpn_screen
from shop_bot.domain.entities.subscription import Subscription, SubscriptionPeriod, SubscriptionStatus
from shop_bot.domain.services.subscription_access import SubscriptionAccess, calculate_access
from shop_bot.schemas.bot import BotDashboardResponse

START = datetime(2027, 1, 1, tzinfo=UTC)
DAY = timedelta(days=1)


def period(start, end, paid=True):
    return SubscriptionPeriod(None, 1, START + DAY * start, START + DAY * end, paid, START)


@pytest.mark.parametrize("moment, current, until, following", [
    (-1, None, None, 0), (0, 30, 60, 67), (20, 30, 60, 67),
    (30, 60, 60, 67), (60, None, None, 67), (66, None, None, 67),
    (67, 97, 97, None), (97, None, None, None),
])
def test_half_open_boundaries_and_separate_future(moment, current, until, following):
    def at(day):
        return START + day * DAY if day is not None else None

    window = calculate_access(
        now=at(moment), status="active",
        periods=[period(67, 97), period(30, 60), period(60, 67, False), period(0, 30)],
    )
    assert window.has_access == (current is not None)
    assert (window.current.expires_at if window.current else None) == at(current)
    assert window.access_until == at(until)
    assert window.next_starts_at == at(following)


@pytest.mark.parametrize("status", ["ended", "cancelled", "paused"])
def test_non_active_status_gives_no_immediate_or_scheduled_access(status):
    assert calculate_access(
        now=START, status=status, periods=[period(0, 30), period(40, 60)],
    ) == SubscriptionAccess()


def test_overlaps_containment_and_duplicates_are_order_independent():
    periods = [period(0, 12), period(4, 25), period(5, 6), period(23, 30), period(23, 30)]
    for ordering in permutations(periods):
        window = calculate_access(
            now=START + 5 * DAY, status=SubscriptionStatus.ACTIVE, periods=ordering,
        )
        assert window.current is periods[1]
        assert window.access_until == START + 30 * DAY
        assert window.next_starts_at is None


def test_empty_unpaid_and_expired_give_no_access():
    for periods in ([], [period(-12, 0), period(0, 5, False), period(5, 20, False)]):
        assert calculate_access(now=START, status="active", periods=periods) == SubscriptionAccess()


def test_even_one_microsecond_breaks_a_chain_across_pages():
    second = period(1, 2)
    second.starts_at += timedelta(microseconds=1)
    window = SubscriptionAccess()
    for item in [period(0, 1), second, period(2, 3)]:
        window = calculate_access(now=START, status="active", periods=[item], previous=window)
    assert window.access_until == START + DAY
    assert window.next_starts_at == second.starts_at


def test_unpaid_last_period_is_ignored_by_domain_extension():
    subscription = Subscription.start(user_id=1, tariff_id=1, now=START)
    added = subscription.extend(now=START, period_days=30, last_period=period(0, 30, False))
    assert added.starts_at == START and added.expires_at == START + 30 * DAY


@pytest.mark.parametrize("screen", [_home_screen, _my_vpn_screen])
def test_bot_reads_previous_contract_and_prefers_continuous_expiry(screen):
    old = {"subscription_id": 1, "tariff_id": 1, "tariff_name": "30",
           "status": "active", "starts_at": START, "expires_at": START + DAY * 30}
    assert "31.01.2027" in screen(BotDashboardResponse.model_validate({"subscription": old}))[0]
    new = {**old, "access_until": START + DAY * 60}
    text, _ = screen(BotDashboardResponse.model_validate({"subscription": new}))
    assert "02.03.2027" in text and "31.01.2027" not in text
