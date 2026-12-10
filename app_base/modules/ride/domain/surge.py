"""Surge multiplier policy (ticket 393).

Where the multiplier of a quote comes from, first match wins:
1. `SURGE_MULTIPLIER_OVERRIDE` (env var): one value for every city and category. Emergency lever;
   `1.00` switches surge off.
2. The stored rule (`ride.pricing_rules.surge_multiplier`), changed by the admin endpoint.
3. `1.00` when there is no rule.

The cap is a constant here, not a setting: neither the env var nor the endpoint can raise it.
Writes (env var at startup, endpoint) must be within `SURGE_FLOOR..SURGE_CAP`. Reads are only
clamped at the cap, as before, so an old stored value below 1.00 is still honoured.
"""

from __future__ import annotations

from decimal import Decimal

SURGE_FLOOR = Decimal("1.00")
SURGE_CAP = Decimal("1.60")

SOURCE_OVERRIDE = "env_override"
SOURCE_RULE = "rule"
SOURCE_DEFAULT = "default"


def validate_surge(value: Decimal) -> Decimal:
    """The value, rounded to 2 decimals, or ValueError when outside `SURGE_FLOOR..SURGE_CAP`."""
    if not value.is_finite() or value < SURGE_FLOOR or value > SURGE_CAP:
        raise ValueError(f"The surge multiplier must be between {SURGE_FLOOR} and {SURGE_CAP}.")
    return value.quantize(Decimal("0.01"))


def effective_surge(stored: Decimal | None, override: Decimal | None) -> tuple[Decimal, str]:
    """The multiplier to apply and where it comes from."""
    if override is not None:
        return min(override, SURGE_CAP), SOURCE_OVERRIDE
    if stored is not None:
        return min(stored, SURGE_CAP), SOURCE_RULE
    return SURGE_FLOOR, SOURCE_DEFAULT
