"""One rounding rule for every amount of money in DiddiGo (human, 2026-11-28).

XOF has no cents: every amount is a whole number of francs, rounded to the NEAREST franc,
halves up (1234.4 -> 1234, 1234.5 -> 1235, 1234.6 -> 1235). Every amount goes through `xof`
the moment it is computed or received, so what is stored, sent to DiddiPay / Rewards and
shown to the app is always the same whole number. The database is unchanged: its
Numeric(10, 2) columns simply hold `.00` values.

Never use `round()` (halves to even, through float) or a bare `quantize` (also halves to
even) on money, and never `int()` (truncates).
"""

from __future__ import annotations

from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal, InvalidOperation

_ONE = Decimal("1")


def xof(value: Decimal | int | float | str | None) -> Decimal | None:
    """Round an amount to the nearest whole franc, halves up. None stays None."""
    if value is None:
        return None
    try:
        amount = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"not an amount of money: {value!r}") from exc
    return amount.quantize(_ONE, rounding=ROUND_HALF_UP)


def xof_down(value: Decimal | int | float | str | None) -> Decimal | None:
    """Round DOWN to the whole franc: what a professional can withdraw or is shown as available
    (decision 2026-11-30: 64 202.50 -> 64 202). None stays None."""
    if value is None:
        return None
    try:
        amount = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"not an amount of money: {value!r}") from exc
    return amount.quantize(_ONE, rounding=ROUND_FLOOR)


def is_whole_francs(value: Decimal | int | float | str) -> bool:
    """True when an amount typed by a user has no decimals (decision 2026-11-30: refused, not rounded)."""
    amount = value if isinstance(value, Decimal) else Decimal(str(value))
    return amount == amount.to_integral_value()


def xof_int(value: Decimal | int | float | str | None) -> int | None:
    """`xof` as an int, for API answers and payloads. None stays None."""
    rounded = xof(value)
    return int(rounded) if rounded is not None else None
