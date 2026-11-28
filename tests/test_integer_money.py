"""Whole francs everywhere: nearest franc, halves up (human, 2026-11-28)."""

from decimal import Decimal
from types import SimpleNamespace

import pytest

from app_base.core.money import xof, xof_int
from app_base.modules.payment.application.services import _client_payable_amount
from app_base.modules.ride.application.services import _pricing_breakdown, _settle_fare

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("1234.4", 1234), ("1234.5", 1235), ("1234.6", 1235), ("1235.5", 1236), ("0.5", 1), ("0.49", 0),
        (1234.5, 1235), (2.675, 3), (1234, 1234), (Decimal("988.50"), 989),
    ],
)
def test_nearest_franc_halves_up(value, expected) -> None:
    assert xof(value) == Decimal(expected)
    assert xof_int(value) == expected


def test_none_stays_none_and_garbage_is_refused() -> None:
    assert xof(None) is None and xof_int(None) is None
    with pytest.raises(ValueError):
        xof("abc")


def test_estimate_rounds_halves_up_and_driver_share_is_fare_minus_commission() -> None:
    # base 500 + 3 km * 200 + 4.5 min * 50 = 1325 -> x1.1 surge = 1457.5: the old code gave 1458
    # by luck of float, 1234.5-type cases went to the even number. Now always half up.
    pricing = _pricing_breakdown(
        distance_km=Decimal("3"), duration_seconds=270, base_fare=Decimal("500"),
        price_per_km=Decimal("200"), price_per_min=Decimal("50"),
        surge_multiplier=Decimal("1.1"), comfort_multiplier=Decimal("1"),
    )
    assert pricing["total_fare"] == Decimal("1458")
    for key in ("base_fare", "distance_fare", "duration_fare", "total_fare", "platform_commission"):
        assert pricing[key] == pricing[key].to_integral_value(), key
    assert pricing["platform_commission"] + pricing["driver_payout_estimate"] == pricing["total_fare"]


def test_a_half_franc_total_goes_up_not_to_the_even_number() -> None:
    # 1234.5 exactly: base 1234.5 with no distance or time.
    pricing = _pricing_breakdown(
        distance_km=Decimal("0"), duration_seconds=0, base_fare=Decimal("1234.5"),
        price_per_km=Decimal("0"), price_per_min=Decimal("0"),
        surge_multiplier=Decimal("1"), comfort_multiplier=Decimal("1"),
    )
    assert pricing["total_fare"] == Decimal("1235")  # Python round() gave 1234


def test_finished_ride_amounts_are_whole_and_add_up() -> None:
    ride = SimpleNamespace(commission_rate=Decimal("0.18"), final_fare=None, platform_commission=None,
                           driver_payout_estimate=None)
    _settle_fare(ride, Decimal("1234.5"))
    assert ride.final_fare == Decimal("1235")
    assert ride.platform_commission == Decimal("222")  # 222.3 -> 222
    assert ride.driver_payout_estimate == Decimal("1013")
    assert ride.platform_commission + ride.driver_payout_estimate == ride.final_fare


def test_amount_to_pay_is_whole() -> None:
    ride = SimpleNamespace(final_fare=Decimal("1234.6"), estimated_fare=None, rewards_discount_amount=Decimal("246.5"))
    assert _client_payable_amount(ride) == Decimal("1235") - Decimal("247")
