"""Clean-up of the place search answer (ticket 325)."""

from __future__ import annotations

import math
import re
import unicodedata
from collections.abc import Iterable
from typing import Any

# Two results with the same name this close are one place listed twice. Farther apart they are
# two real places (two pharmacies of the same chain), so both stay.
SAME_PLACE_METERS = 300.0


def normalize_label(label: str) -> str:
    """Name without accents, case or punctuation, so "Nestlé  Cocody" equals "nestle cocody"."""
    plain = unicodedata.normalize("NFKD", label).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", " ", plain.lower()).strip()


def _meters_between(first: Any, second: Any) -> float:
    lat1, lat2 = math.radians(first.lat), math.radians(second.lat)
    delta_lat, delta_lng = lat2 - lat1, math.radians(second.lng - first.lng)
    a = math.sin(delta_lat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(delta_lng / 2) ** 2
    return 6_371_000.0 * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def drop_duplicate_places(results: Iterable[Any]) -> list[Any]:
    """Keep the first of each group of same-name results close together; the order is unchanged."""
    kept: list[Any] = []
    for item in results:
        name = normalize_label(item.label)
        if not any(
            normalize_label(other.label) == name and _meters_between(other.point, item.point) <= SAME_PLACE_METERS
            for other in kept
        ):
            kept.append(item)
    return kept
