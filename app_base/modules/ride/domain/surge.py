"""Surge multiplier policy (ticket 393).

Where the multiplier of a quote comes from, first match wins:
1. `SURGE_MULTIPLIER_OVERRIDE` (env var): one value for every city and category. Emergency lever;
   `1.00` switches surge off.
2. The stored rule (`ride.pricing_rules.surge_multiplier`), changed by the admin endpoint.
3. `1.00` when there is no rule.

`SURGE_CAP` (1.60) is the default of the cap. Since ticket 408 the cap is the setting
`PRICING_SURGE_CAP` (1.00 to 3.00, checked at startup), passed as `cap` by the callers.
Writes (env var at startup, endpoint) must be within `SURGE_FLOOR..cap`. Reads are only
clamped at the cap, as before, so an old stored value below 1.00 is still honoured.
"""

from __future__ import annotations

from decimal import Decimal

SURGE_FLOOR = Decimal("1.00")
SURGE_CAP = Decimal("1.60")

SOURCE_OVERRIDE = "env_override"
SOURCE_RULE = "rule"
SOURCE_DEFAULT = "default"


def validate_surge(value: Decimal, cap: Decimal = SURGE_CAP) -> Decimal:
    """The value, rounded to 2 decimals, or ValueError when outside `SURGE_FLOOR..cap`."""
    if not value.is_finite() or value < SURGE_FLOOR or value > cap:
        raise ValueError(f"The surge multiplier must be between {SURGE_FLOOR} and {cap}.")
    return value.quantize(Decimal("0.01"))


def effective_surge(
    stored: Decimal | None, override: Decimal | None, cap: Decimal = SURGE_CAP,
) -> tuple[Decimal, str]:
    """The multiplier to apply and where it comes from."""
    if override is not None:
        return min(override, cap), SOURCE_OVERRIDE
    if stored is not None:
        return min(stored, cap), SOURCE_RULE
    return SURGE_FLOOR, SOURCE_DEFAULT
