"""VTC pricing policy for Abidjan (ticket 408, decision 2026-12-10). Pure: no settings, no I/O.

    fare = max(minimum ; (pickup + km by tier + minutes x rate) x comfort x multiplier)

- Tiers are marginal: each km is paid at the rate of its own tier.
- `minutes` come from the traffic time when DiddiMap gave one, else from the normal time.
- `multiplier` is the HIGHER of the traffic multiplier and the demand multiplier (never added),
  capped. A manual surge (stored rule) joins that comparison; the `SURGE_MULTIPLIER_OVERRIDE`
  emergency lever replaces it (see `applied_multiplier`).
- The minimum is applied after comfort and multiplier, on the unrounded fare. Whole francs, halves
  up (`core/money.py`). Tolls are not here: they are supplements, paid out without commission.

Every number comes from the settings (`PRICING_*`), built into a `PricingPolicy` by the dependency
builder. The new formula is used only when a policy is given to `RideService`.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from app_base.core.money import xof

_ZERO = Decimal("0")
_ONE = Decimal("1")
_SIXTY = Decimal("60")


@dataclass(frozen=True)
class PricingPolicy:
    pickup_fee: Decimal
    tier1_upto_km: Decimal
    tier1_per_km: Decimal
    tier2_upto_km: Decimal
    tier2_per_km: Decimal
    tier3_per_km: Decimal
    per_minute: Decimal
    minimum_fare: Decimal
    comfort_standard: Decimal
    comfort_comfort: Decimal
    comfort_premium: Decimal
    traffic_ratio_medium: Decimal
    traffic_ratio_high: Decimal
    traffic_multiplier_medium: Decimal
    traffic_multiplier_high: Decimal
    surge_cap: Decimal

    def comfort_multiplier(self, level: str) -> Decimal:
        return {
            "standard": self.comfort_standard,
            "comfort": self.comfort_comfort,
            "premium": self.comfort_premium,
        }[level]

    def version(self) -> str:
        """Short text naming the grid, stored with the quote (`tariff_version`)."""
        parts = (
            self.pickup_fee, self.tier1_upto_km, self.tier1_per_km, self.tier2_upto_km, self.tier2_per_km,
            self.tier3_per_km, self.per_minute, self.minimum_fare, self.surge_cap,
        )
        return "pricing-v2:" + ":".join(str(part.normalize()) for part in parts)


def distance_fare(policy: PricingPolicy, distance_km: Decimal) -> Decimal:
    """Marginal tiers: 0..T1 at rate 1, T1..T2 at rate 2, beyond T2 at rate 3."""
    km = max(distance_km, _ZERO)
    first = min(km, policy.tier1_upto_km)
    second = max(min(km, policy.tier2_upto_km) - policy.tier1_upto_km, _ZERO)
    third = max(km - policy.tier2_upto_km, _ZERO)
    return first * policy.tier1_per_km + second * policy.tier2_per_km + third * policy.tier3_per_km


def traffic_multiplier(
    policy: PricingPolicy, duration_seconds: int, normal_duration_seconds: int | None,
) -> Decimal:
    """Ratio traffic time / normal time: below the medium threshold x1.00, up to the high one the
    medium multiplier, from the high one the high multiplier. No normal time = no traffic known = 1.00."""
    if not normal_duration_seconds or normal_duration_seconds <= 0 or duration_seconds <= 0:
        return _ONE
    ratio = Decimal(duration_seconds) / Decimal(normal_duration_seconds)
    if ratio >= policy.traffic_ratio_high:
        return policy.traffic_multiplier_high
    if ratio >= policy.traffic_ratio_medium:
        return policy.traffic_multiplier_medium
    return _ONE


def applied_multiplier(
    policy: PricingPolicy, *, traffic: Decimal, demand: Decimal = _ONE, manual: Decimal = _ONE,
    override: Decimal | None = None,
) -> Decimal:
    """The multiplier of a quote. An emergency override wins over everything (capped); otherwise the
    highest of traffic, demand and the manual surge, capped. Never a sum."""
    if override is not None:
        return min(override, policy.surge_cap)
    return min(max(traffic, demand, manual, _ONE), policy.surge_cap)


def price_trip(
    policy: PricingPolicy,
    *,
    distance_km: Decimal,
    duration_seconds: int,
    comfort: str,
    multiplier: Decimal,
    commission_rate: Decimal,
) -> dict:
    """The fare and its parts, in whole francs. Parts are rounded for display; the total is rounded
    once, from the unrounded figures. Commission + driver share always equal the fare."""
    km_fare = distance_fare(policy, distance_km)
    minutes_fare = Decimal(max(duration_seconds, 0)) / _SIXTY * policy.per_minute
    comfort_multiplier = policy.comfort_multiplier(comfort)
    raw = (policy.pickup_fee + km_fare + minutes_fare) * comfort_multiplier * multiplier
    minimum_applied = raw < policy.minimum_fare
    total = xof(max(raw, policy.minimum_fare))
    commission = xof(total * commission_rate)
    return {
        "base_fare": xof(policy.pickup_fee),
        "distance_fare": xof(km_fare),
        "duration_fare": xof(minutes_fare),
        "total_fare": total,
        "platform_commission": commission,
        "driver_payout_estimate": total - commission,
        "minimum_fare_applied": minimum_applied,
        "comfort_multiplier": comfort_multiplier,
    }


def price_quote(
    policy: PricingPolicy,
    *,
    distance_km: Decimal,
    duration_seconds: int,
    normal_duration_seconds: int | None,
    traffic_status: str,
    comfort: str,
    stored_surge: Decimal | None,
    override: Decimal | None,
    commission_rate: Decimal,
    stored_mode: str = "floor",
) -> tuple[dict, Decimal, dict]:
    """A quote: the priced parts, the multiplier applied, and the extra fields to show the app.

    `duration_seconds` is the time DiddiMap gave us to price with: the traffic time when
    `traffic_status == "ok"`, else the normal time (the quote says which, `duration_source`).
    """
    traffic_known = traffic_status == "ok" and bool(normal_duration_seconds)
    traffic = traffic_multiplier(policy, duration_seconds, normal_duration_seconds if traffic_known else None)
    manual = min(max(stored_surge or _ONE, _ONE), policy.surge_cap)
    fixed = stored_mode == "fixed" and stored_surge is not None
    if fixed and override is None:
        # Ticket 502: the operator's value replaces traffic and demand (1.00 switches surge off).
        multiplier = min(max(stored_surge, _ONE), policy.surge_cap)
    else:
        multiplier = applied_multiplier(policy, traffic=traffic, manual=manual, override=override)
    pricing = price_trip(
        policy, distance_km=distance_km, duration_seconds=duration_seconds, comfort=comfort,
        multiplier=multiplier, commission_rate=commission_rate,
    )
    if override is not None:
        source = "env_override"
    elif fixed:
        source = "rule"
    elif multiplier > _ONE and multiplier == traffic:
        source = "traffic"
    elif multiplier > _ONE:
        source = "rule"
    else:
        source = "none"
    extras = {
        "pricing_version": "v2",
        "duration_source": "traffic" if traffic_known else "normal",
        "traffic_status": traffic_status,
        "normal_duration_seconds": normal_duration_seconds if traffic_known else None,
        "traffic_multiplier": float(traffic),
        "surge_source": source,
        "minimum_fare_applied": pricing["minimum_fare_applied"],
    }
    return pricing, multiplier, extras
