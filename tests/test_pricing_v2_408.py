"""Ticket 408: VTC pricing policy for Abidjan.

    fare = max(minimum ; (pickup + km by tier + minutes x rate) x comfort x max(traffic, demand)) + tolls

The figures of the decision (option B, 2026-12-10) are the reference: 11 km / 40 min is 3 310 Standard
and 3 807 Comfort, and so on. Every number comes from settings, so the tests build the policy
the way the dependency builder does.
"""

from __future__ import annotations

from decimal import Decimal as D

import pytest

from app_base.core import deps
from app_base.core.settings import Settings
from app_base.modules.ride.application.services import RideService
from app_base.modules.ride.domain.entities import ComfortLevel, PricingRule, VehicleCategory
from app_base.modules.ride.domain.pricing_policy import (
    PricingPolicy,
    applied_multiplier,
    distance_fare,
    price_quote,
    price_trip,
    traffic_multiplier,
)
from app_base.modules.ride.infra.routing_client import RouteEstimateResult
from app_base.shared_kernel.types import GeoPoint

COMMISSION = D("0.18")


def _policy(**changes) -> PricingPolicy:
    values = {
        "pickup_fee": D("350"), "tier1_upto_km": D("12"), "tier1_per_km": D("160"),
        "tier2_upto_km": D("20"), "tier2_per_km": D("130"), "tier3_per_km": D("105"),
        "per_minute": D("30"), "minimum_fare": D("1200"),
        "comfort_standard": D("1.00"), "comfort_comfort": D("1.15"), "comfort_premium": D("1.30"),
        "traffic_ratio_medium": D("1.6"), "traffic_ratio_high": D("2.1"),
        "traffic_multiplier_medium": D("1.10"), "traffic_multiplier_high": D("1.20"),
        "surge_cap": D("1.60"),
    }
    values.update(changes)
    return PricingPolicy(**values)


def _fare(km: str, minutes: int, comfort: str = "standard", multiplier: str = "1.00", **changes) -> int:
    pricing = price_trip(
        _policy(**changes), distance_km=D(km), duration_seconds=minutes * 60, comfort=comfort,
        multiplier=D(multiplier), commission_rate=COMMISSION,
    )
    return int(pricing["total_fare"])


# ---- the figures of the decision -------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    ("km", "minutes", "standard", "comfort"),
    [
        ("11", 40, 3310, 3807),   # Angre CHU -> Sofitel Hotel Ivoire
        ("17", 35, 3970, 4566),   # Marcory Zone 4 -> Yopougon Saint-Andre
        ("22", 45, 4870, 5601),   # Angre CHU -> Yopougon Sapeurs-Pompiers
        ("32", 55, 6220, 7153),   # Bingerville Gare -> Yopougon Sapeurs-Pompiers
        ("3", 8, 1200, 1231),
        ("5", 12, 1510, 1737),
        ("10", 25, 2700, 3105),
        ("20", 50, 4810, 5532),
    ],
)
def test_the_decision_figures_standard_and_comfort(km, minutes, standard, comfort) -> None:
    assert _fare(km, minutes) == standard
    assert _fare(km, minutes, "comfort") == comfort


@pytest.mark.unit
def test_premium_is_the_base_grid_times_1_30() -> None:
    assert _fare("11", 40, "premium") == 4303  # 3310 x 1.30 = 4303


@pytest.mark.unit
def test_tiers_are_marginal_and_the_boundaries_are_exact() -> None:
    policy = _policy()
    assert distance_fare(policy, D("0")) == 0
    assert distance_fare(policy, D("12")) == 1920                    # 12 x 160
    assert distance_fare(policy, D("12.5")) == 1920 + 65             # 0.5 x 130
    assert distance_fare(policy, D("20")) == 1920 + 8 * 130          # 2 960
    assert distance_fare(policy, D("21")) == 2960 + 105
    assert distance_fare(policy, D("32")) == 2960 + 12 * 105


# ---- minimum, comfort, rounding --------------------------------------------------------------


@pytest.mark.unit
def test_the_minimum_applies_after_comfort_on_the_unrounded_fare() -> None:
    # 3 km / 8 min = 1 070 before comfort: Standard is the minimum, Comfort 1 070 x 1.15 = 1 230.5 -> 1 231.
    assert _fare("3", 8) == 1200
    assert _fare("3", 8, "comfort") == 1231
    # a very short ride is the minimum for every level
    assert _fare("0.5", 2) == 1200
    assert _fare("0.5", 2, "premium") == 1200


@pytest.mark.unit
def test_minimum_fare_applied_is_reported() -> None:
    policy = _policy()
    short = price_trip(policy, distance_km=D("1"), duration_seconds=240, comfort="standard", multiplier=D("1"),
                       commission_rate=COMMISSION)
    long = price_trip(policy, distance_km=D("10"), duration_seconds=1500, comfort="standard", multiplier=D("1"),
                      commission_rate=COMMISSION)
    assert short["minimum_fare_applied"] is True and short["total_fare"] == 1200
    assert long["minimum_fare_applied"] is False


@pytest.mark.unit
@pytest.mark.parametrize("km", ["3", "7.3", "11", "17.77", "32"])
@pytest.mark.parametrize("comfort", ["standard", "comfort", "premium"])
def test_whole_francs_and_the_driver_gets_the_full_price(km, comfort) -> None:
    """Rounding rule (ticket 146) and rule D6: commission + driver share = the fare, whole francs."""
    pricing = price_trip(_policy(), distance_km=D(km), duration_seconds=2113, comfort=comfort,
                         multiplier=D("1.10"), commission_rate=COMMISSION)
    for key in ("total_fare", "platform_commission", "driver_payout_estimate", "base_fare",
                "distance_fare", "duration_fare"):
        assert pricing[key] == pricing[key].to_integral_value()
    assert pricing["platform_commission"] + pricing["driver_payout_estimate"] == pricing["total_fare"]


@pytest.mark.unit
def test_every_number_is_a_parameter() -> None:
    assert _fare("11", 40, per_minute=D("0")) == 350 + 1760
    assert _fare("11", 40, pickup_fee=D("0"), tier1_per_km=D("100"), per_minute=D("0")) == 1200  # minimum
    assert _fare("11", 40, comfort="comfort", comfort_comfort=D("1.50")) == 4965  # 3310 x 1.5


# ---- traffic multiplier ---------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    ("traffic", "normal", "expected"),
    [
        (1000, 1000, "1.00"),
        (1599, 1000, "1.00"),
        (1600, 1000, "1.10"),   # the threshold belongs to the higher tier
        (2099, 1000, "1.10"),
        (2100, 1000, "1.20"),
        (5000, 1000, "1.20"),
    ],
)
def test_traffic_multiplier_by_ratio(traffic, normal, expected) -> None:
    assert traffic_multiplier(_policy(), traffic, normal) == D(expected)


@pytest.mark.unit
@pytest.mark.parametrize("normal", [None, 0])
def test_no_normal_time_means_no_traffic_surge(normal) -> None:
    assert traffic_multiplier(_policy(), 3000, normal) == D("1.00")


# ---- the multiplier: higher of, never added, capped, override ------------------------------


@pytest.mark.unit
def test_the_higher_of_traffic_demand_and_manual_wins_never_the_sum() -> None:
    policy = _policy()
    assert applied_multiplier(policy, traffic=D("1.10"), demand=D("1.15")) == D("1.15")
    assert applied_multiplier(policy, traffic=D("1.20"), demand=D("1.15")) == D("1.20")
    assert applied_multiplier(policy, traffic=D("1.20"), manual=D("1.30")) == D("1.30")
    assert applied_multiplier(policy, traffic=D("1.00")) == D("1.00")


@pytest.mark.unit
def test_the_cap_is_a_setting_and_applies_to_the_multiplier() -> None:
    assert applied_multiplier(_policy(), traffic=D("1.20"), demand=D("1.90")) == D("1.60")
    assert applied_multiplier(_policy(surge_cap=D("2.00")), traffic=D("1.20"), demand=D("1.90")) == D("1.90")
    assert applied_multiplier(_policy(surge_cap=D("1.00")), traffic=D("1.20")) == D("1.00")


@pytest.mark.unit
def test_the_emergency_override_replaces_the_automatic_multiplier() -> None:
    policy = _policy()
    assert applied_multiplier(policy, traffic=D("1.20"), override=D("1.00")) == D("1.00")   # switch off
    assert applied_multiplier(policy, traffic=D("1.00"), override=D("1.40")) == D("1.40")
    assert applied_multiplier(policy, traffic=D("1.00"), override=D("2.50")) == D("1.60")   # capped


@pytest.mark.unit
def test_premium_in_a_critical_shortage_reaches_two_point_oh_eight_of_the_base() -> None:
    """Decision 2026-12-10, point 6: the cap is on the multiplier only, comfort stays on top."""
    base = _fare("11", 40)
    premium_peak = _fare("11", 40, "premium", multiplier="1.60")
    assert premium_peak == round(base * 1.30 * 1.60)


# ---- a quote --------------------------------------------------------------------------------


def _quote(traffic: int, normal: int | None, status: str = "ok", **kwargs) -> tuple[dict, D, dict]:
    values = {
        "distance_km": D("11"), "duration_seconds": traffic, "normal_duration_seconds": normal,
        "traffic_status": status, "comfort": "standard", "stored_surge": None, "override": None,
        "commission_rate": COMMISSION,
    }
    values.update(kwargs)
    return price_quote(_policy(), **values)


@pytest.mark.unit
def test_a_quote_prices_the_traffic_time_and_says_so() -> None:
    pricing, multiplier, extras = _quote(2400, 2400)
    assert pricing["total_fare"] == 3310 and multiplier == D("1.00")
    assert extras["duration_source"] == "traffic" and extras["traffic_status"] == "ok"
    assert extras["pricing_version"] == "v2" and extras["surge_source"] == "none"


@pytest.mark.unit
def test_heavy_traffic_raises_the_multiplier_and_the_minutes() -> None:
    pricing, multiplier, extras = _quote(2400, 1000)   # ratio 2.4
    assert multiplier == D("1.20") and extras["surge_source"] == "traffic"
    assert extras["traffic_multiplier"] == 1.2
    assert pricing["total_fare"] == round((350 + 1760 + 40 * 30) * 1.20)


@pytest.mark.unit
def test_without_traffic_the_normal_time_is_used_and_the_quote_says_so() -> None:
    _pricing, multiplier, extras = _quote(2400, None, status="unavailable")
    assert multiplier == D("1.00")
    assert extras["duration_source"] == "normal" and extras["traffic_status"] == "unavailable"
    assert extras["normal_duration_seconds"] is None


@pytest.mark.unit
def test_a_manual_surge_joins_the_comparison_and_the_override_replaces_it() -> None:
    _p, multiplier, extras = _quote(2400, 2400, stored_surge=D("1.30"))
    assert multiplier == D("1.30") and extras["surge_source"] == "rule"
    _p, multiplier, extras = _quote(2400, 1000, stored_surge=D("1.30"), override=D("1.00"))
    assert multiplier == D("1.00") and extras["surge_source"] == "env_override"


@pytest.mark.unit
def test_tariff_version_names_the_grid() -> None:
    assert _policy().version() == _policy().version()
    assert _policy(per_minute=D("35")).version() != _policy().version()
    assert _policy().version().startswith("pricing-v2:")


# ---- the service: on / off, frozen, same fields --------------------------------------------

PICKUP = GeoPoint(lat=5.3599, lng=-4.0083)
DROPOFF = GeoPoint(lat=5.3167, lng=-4.0333)


class _Routing:
    def __init__(self, result: RouteEstimateResult) -> None:
        self.result = result

    async def estimate(self, origin, destination, profile="palh_vtc"):
        return self.result


class _Rules:
    async def find_active(self, city, vehicle_category):
        return PricingRule(
            id=__import__("uuid").uuid4(), city="Abidjan", vehicle_category=VehicleCategory.STANDARD,
            base_fare=D("250"), price_per_km=D("240"), price_per_min=D("0"), min_fare=D("0"),
            surge_multiplier=D("1.00"),
        )


def _service(result: RouteEstimateResult, policy: PricingPolicy | None) -> RideService:
    return RideService(ride_repo=None, routing=_Routing(result), pricing_rules=_Rules(), pricing_policy=policy)


@pytest.mark.unit
async def test_policy_off_keeps_todays_price_and_adds_no_field() -> None:
    estimate = await _service(RouteEstimateResult(distance_km=9.702, duration_seconds=1661), None).estimate_pricing(
        PICKUP, DROPOFF, "standard",
    )
    assert estimate["estimated_fare"] == 2578  # 250 + 9.702 x 240, no minute rate
    assert "pricing_version" not in estimate


@pytest.mark.unit
async def test_policy_on_prices_with_the_new_formula_and_keeps_the_old_fields() -> None:
    result = RouteEstimateResult(
        distance_km=11, duration_seconds=2400, normal_duration_seconds=2400, traffic_status="ok",
    )
    estimate = await _service(result, _policy()).estimate_pricing(PICKUP, DROPOFF, "standard", "comfort")
    assert estimate["estimated_fare"] == 3807 and estimate["pricing_version"] == "v2"
    assert estimate["base_fare"] == 350 and estimate["distance_fare"] == 1760 and estimate["duration_fare"] == 1200
    assert estimate["comfort_multiplier"] == 1.15 and estimate["surge_multiplier"] == 1.0
    assert estimate["surge_cap"] == 1.6 and estimate["duration_source"] == "traffic"
    for key in ("currency", "distance_km", "duration_seconds", "commission_rate", "platform_commission",
                "driver_payout_estimate"):
        assert key in estimate


@pytest.mark.unit
async def test_policy_on_with_a_jam_applies_the_traffic_multiplier() -> None:
    result = RouteEstimateResult(
        distance_km=11, duration_seconds=2400, normal_duration_seconds=1000, traffic_status="ok",
    )
    estimate = await _service(result, _policy()).estimate_pricing(PICKUP, DROPOFF, "standard")
    assert estimate["surge_multiplier"] == 1.2 and estimate["surge_source"] == "traffic"
    assert estimate["estimated_fare"] == round((350 + 1760 + 1200) * 1.2)


@pytest.mark.unit
async def test_policy_on_without_traffic_data_has_no_traffic_surge() -> None:
    result = RouteEstimateResult(distance_km=11, duration_seconds=2400)  # traffic not requested
    estimate = await _service(result, _policy()).estimate_pricing(PICKUP, DROPOFF, "standard")
    assert estimate["surge_multiplier"] == 1.0 and estimate["duration_source"] == "normal"


# ---- settings: every variable, validated at startup -----------------------------------------


def _settings(**env) -> Settings:
    return Settings(_env_file=None, **env)


@pytest.mark.unit
def test_defaults_are_option_b_and_the_policy_is_off() -> None:
    config = _settings()
    assert config.pricing_v2_enabled is False
    assert (config.pricing_pickup_fee_xof, config.pricing_per_minute_xof, config.pricing_minimum_fare_xof) == (
        D("350"), D("30"), D("1200"),
    )
    assert (config.pricing_tier1_per_km_xof, config.pricing_tier2_per_km_xof, config.pricing_tier3_per_km_xof) == (
        D("160"), D("130"), D("105"),
    )
    assert config.pricing_surge_cap == D("1.60") and config.pricing_toll_fixed_xof == D("500")


@pytest.mark.unit
def test_the_policy_is_built_from_settings_only_when_enabled(monkeypatch) -> None:
    monkeypatch.setattr(deps.settings, "pricing_v2_enabled", False)
    assert deps.pricing_policy_from_settings() is None
    monkeypatch.setattr(deps.settings, "pricing_v2_enabled", True)
    monkeypatch.setattr(deps.settings, "pricing_per_minute_xof", D("35"))
    policy = deps.pricing_policy_from_settings()
    assert policy is not None and policy.per_minute == D("35") and policy.pickup_fee == D("350")


@pytest.mark.unit
@pytest.mark.parametrize(
    "env",
    [
        {"PRICING_TIER1_UPTO_KM": "25"},                     # above the second tier
        {"PRICING_TRAFFIC_RATIO_MEDIUM": "3"},               # above the high ratio
        {"PRICING_TRAFFIC_MULTIPLIER_MEDIUM": "1.5"},        # above the high multiplier
        {"PRICING_SURGE_CAP": "0.9"},                        # below 1.00
        {"PRICING_SURGE_CAP": "5"},                          # typo guard: above 3.00
        {"PRICING_MINIMUM_FARE_XOF": "1200.5"},              # not whole francs
        {"PRICING_PER_MINUTE_XOF": "-1"},
        {"PRICING_COMFORT_MULTIPLIER_COMFORT": "0.5"},
    ],
)
def test_a_bad_value_stops_the_app_at_startup(env) -> None:
    with pytest.raises(ValueError):
        _settings(**env)


@pytest.mark.unit
def test_comfort_level_values_match_the_policy_keys() -> None:
    policy = _policy()
    for level in ComfortLevel:
        assert policy.comfort_multiplier(level.value) >= D("1")


# ---- cap setting, ride-based prices, toll ---------------------------------------------------


@pytest.mark.unit
def test_the_surge_validation_follows_the_cap_setting() -> None:
    from app_base.modules.ride.domain.surge import effective_surge, validate_surge

    assert validate_surge(D("1.60")) == D("1.60")
    with pytest.raises(ValueError):
        validate_surge(D("2.00"))                       # default cap 1.60
    assert validate_surge(D("2.00"), D("2.50")) == D("2.00")
    with pytest.raises(ValueError):
        validate_surge(D("2.60"), D("2.50"))
    assert effective_surge(D("2.00"), None, D("1.80"))[0] == D("1.80")   # reads clamp at the cap
    assert effective_surge(None, D("2.00"), D("2.50"))[0] == D("2.00")


@pytest.mark.unit
def test_an_early_stop_or_a_measured_trip_is_priced_with_the_policy_and_the_ride_multiplier() -> None:
    from types import SimpleNamespace

    ride = SimpleNamespace(surge_multiplier=D("1.20"), comfort_level=ComfortLevel.COMFORT)
    service = RideService(ride_repo=None, routing=None, pricing_rules=None, pricing_policy=_policy())
    pricing = service._breakdown_for_ride(ride, D("11"), 2400)
    assert pricing["total_fare"] == round((350 + 1760 + 1200) * 1.15 * 1.20)
    assert pricing["platform_commission"] + pricing["driver_payout_estimate"] == pricing["total_fare"]


@pytest.mark.unit
def test_the_toll_supplement_follows_the_fixed_toll_setting() -> None:
    from app_base.core.errors import ApiError
    from app_base.modules.ride.application.services import _supplement_amount

    assert _supplement_amount("toll", None) == D("500")
    assert _supplement_amount("toll", None, toll_amount=D("700")) == D("700")
    with pytest.raises(ApiError):
        _supplement_amount("toll", D("500"), toll_amount=D("700"))
    assert _supplement_amount("parking", None, toll_amount=D("700")) == D("200")
