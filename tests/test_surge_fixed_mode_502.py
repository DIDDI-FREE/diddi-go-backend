"""Ticket 502: a `fixed` surge rule replaces traffic and demand, so the operator can switch surge off."""

from __future__ import annotations

from decimal import Decimal as D
from uuid import uuid4

import pytest

from app_base.modules.ride.application.services import RideService
from app_base.modules.ride.domain.entities import PricingRule, VehicleCategory
from app_base.modules.ride.domain.pricing_policy import price_quote
from app_base.modules.ride.infra.routing_client import RouteEstimateResult
from app_base.shared_kernel.types import GeoPoint
from tests.test_pricing_v2_408 import COMMISSION, _policy

pytestmark = pytest.mark.unit

HEAVY_TRAFFIC = {"duration_seconds": 2400, "normal_duration_seconds": 1000}  # ratio 2.4 -> traffic x1.20


def _quote(stored: str | None, mode: str, override: str | None = None, **traffic) -> tuple[D, dict]:
    values = {
        "distance_km": D("11"), "traffic_status": "ok", "comfort": "standard",
        "stored_surge": D(stored) if stored is not None else None,
        "stored_mode": mode, "override": D(override) if override is not None else None,
        "commission_rate": COMMISSION, **(traffic or HEAVY_TRAFFIC),
    }
    _pricing, multiplier, extras = price_quote(_policy(), **values)
    return multiplier, extras


def test_floor_cannot_lower_a_traffic_surge_as_before() -> None:
    multiplier, extras = _quote("1.00", "floor")

    assert multiplier == D("1.20") and extras["surge_source"] == "traffic"


def test_floor_still_raises_above_traffic() -> None:
    multiplier, extras = _quote("1.50", "floor")

    assert multiplier == D("1.50") and extras["surge_source"] == "rule"


def test_fixed_at_one_switches_the_surge_off_even_in_heavy_traffic() -> None:
    multiplier, extras = _quote("1.00", "fixed")

    assert multiplier == D("1.00")
    assert extras["surge_source"] == "rule"
    assert extras["traffic_multiplier"] == 1.2  # still shown: it is what traffic would have given


def test_fixed_replaces_a_higher_traffic_surge_with_a_lower_value() -> None:
    assert _quote("1.10", "fixed")[0] == D("1.10")


def test_fixed_can_also_be_above_traffic_and_is_capped() -> None:
    assert _quote("1.40", "fixed")[0] == D("1.40")
    assert _quote("2.50", "fixed")[0] == D("1.60")  # the policy cap


def test_the_env_override_still_wins_over_a_fixed_rule() -> None:
    multiplier, extras = _quote("1.30", "fixed", override="1.00")

    assert multiplier == D("1.00") and extras["surge_source"] == "env_override"


def test_without_a_rule_traffic_applies_whatever_the_mode() -> None:
    assert _quote(None, "fixed")[0] == D("1.20")


class _Routing:
    async def estimate(self, origin, destination, profile="palh_vtc"):
        return RouteEstimateResult(
            distance_km=11, duration_seconds=2400, normal_duration_seconds=1000, traffic_status="ok",
        )


class _Rules:
    def __init__(self, mode: str, surge: str) -> None:
        self.rule = PricingRule(
            id=uuid4(), city="Abidjan", vehicle_category=VehicleCategory.STANDARD, base_fare=D("250"),
            price_per_km=D("240"), price_per_min=D("0"), min_fare=D("0"), surge_multiplier=D(surge),
            surge_mode=mode,
        )

    async def find_active(self, city, vehicle_category):
        return self.rule


async def _estimate(mode: str, surge: str) -> dict:
    service = RideService(
        ride_repo=None, routing=_Routing(), pricing_rules=_Rules(mode, surge), pricing_policy=_policy(),
    )
    return await service.estimate_pricing(GeoPoint(lat=5.36, lng=-4.01), GeoPoint(lat=5.32, lng=-4.03), "standard")


async def test_a_quote_through_the_service_follows_the_rule_mode() -> None:
    floor = await _estimate("floor", "1.00")
    fixed = await _estimate("fixed", "1.00")

    assert floor["surge_multiplier"] == 1.2 and floor["surge_source"] == "traffic"
    assert fixed["surge_multiplier"] == 1.0 and fixed["surge_amount"] == 0
    assert fixed["estimated_fare"] < floor["estimated_fare"]
