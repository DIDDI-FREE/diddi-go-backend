"""Ticket 474: the quote says how much of the total is the surge."""

from decimal import Decimal

from app_base.modules.ride.application.services import _pricing_breakdown, _pricing_response
from app_base.modules.ride.domain.entities import ComfortLevel


def _quote(surge: str, extras: dict | None = None) -> dict:
    pricing = _pricing_breakdown(
        distance_km=Decimal("10"), duration_seconds=1200, base_fare=Decimal("350"),
        price_per_km=Decimal("65.6"), price_per_min=Decimal("23.95"),
        surge_multiplier=Decimal(surge), comfort_multiplier=Decimal("1"),
    )
    return _pricing_response(
        Decimal("10"), 1200, pricing, Decimal(surge), ComfortLevel.STANDARD, extras=extras,
    )


def test_the_surge_is_a_line_of_its_own() -> None:
    quote = _quote("1.2")
    parts = quote["base_fare"] + quote["distance_fare"] + quote["duration_fare"]
    assert quote["surge_amount"] > 0
    assert abs(parts + quote["surge_amount"] - quote["estimated_fare"]) <= 1


def test_no_surge_means_no_surge_amount() -> None:
    assert _quote("1.00")["surge_amount"] == 0


def test_the_minimum_fare_hides_the_surge_line() -> None:
    assert _quote("1.2", {"minimum_fare_applied": True})["surge_amount"] == 0
