"""Trace of the FISSA price searches (ticket 282). No user and no exact position."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

# 3 decimals is about 110 m: enough to know the neighbourhood, not the door.
POSITION_DECIMALS = 3


@dataclass(frozen=True)
class FissaSearch:
    id: UUID
    created_at: datetime
    pickup_lat: float
    pickup_lng: float
    dropoff_lat: float
    dropoff_lng: float
    offers: list[dict]  # [{"gamme", "price", "available"}], empty when nothing was offered
    response_ms: int


class FissaSearchRecorder(Protocol):
    async def record(self, search: FissaSearch) -> None: ...
