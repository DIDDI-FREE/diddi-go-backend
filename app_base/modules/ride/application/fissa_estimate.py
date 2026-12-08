"""Read-only price comparison answer for FISSA (DGTTC), ticket 281.

No `ride_quotes` row, no Rewards call, no user; the only write is the search trace (ticket 282).
It reuses `RideService.estimate_pricing`
for the public price of each range, and `NearbyDriversService` for the nearest free vehicle.
One DiddiMap route call serves the three ranges (`SharedRouteEstimates`).
"""

from __future__ import annotations

import asyncio
import math
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from urllib.parse import urlencode
from uuid import UUID, uuid4

from app_base.core.observability import log_event
from app_base.modules.ride.application.nearby_drivers import NearbyDriversService
from app_base.modules.ride.application.services import RideService
from app_base.modules.ride.domain.entities import ComfortLevel, VehicleCategory
from app_base.modules.ride.domain.fissa_trace import FissaSearch, FissaSearchRecorder
from app_base.shared_kernel.contracts.routing import MapProvider, RouteEstimate
from app_base.shared_kernel.types import GeoPoint

FISSA_CATEGORY = "vtc"
PRICE_KIND = "estimate"
DEEP_LINK_BASE = "diddifree://go/commande"

# Coarse box around Abidjan (Songon to Bingerville, Port-Bouet to Anyama). Outside it: no offer.
ABIDJAN_LAT = (5.15, 5.60)
ABIDJAN_LNG = (-4.35, -3.75)


@dataclass(frozen=True)
class FissaRange:
    name: str
    gamme: str  # value of `gamme=` in the app deep link
    comfort: ComfortLevel


RANGES = (
    FissaRange("DiddiGo Standard", "standard", ComfortLevel.STANDARD),
    FissaRange("DiddiGo Confort", "confort", ComfortLevel.COMFORT),
    FissaRange("DiddiGo Premium", "premium", ComfortLevel.PREMIUM),
)


def in_abidjan(point: GeoPoint) -> bool:
    return ABIDJAN_LAT[0] <= point.lat <= ABIDJAN_LAT[1] and ABIDJAN_LNG[0] <= point.lng <= ABIDJAN_LNG[1]


class SharedRouteEstimates:
    """Map provider wrapper that asks DiddiMap once per route, for the length of one request."""

    def __init__(self, inner: MapProvider) -> None:
        self._inner = inner
        self._results: dict[tuple, RouteEstimate] = {}

    async def estimate(self, origin: GeoPoint, destination: GeoPoint, profile: str) -> RouteEstimate:
        key = (origin.lat, origin.lng, destination.lat, destination.lng, profile)
        if key not in self._results:
            self._results[key] = await self._inner.estimate(origin, destination, profile)
        return self._results[key]


@dataclass
class FissaEstimateService:
    pricing: RideService  # built with a `SharedRouteEstimates`; only `estimate_pricing` is used
    nearby: NearbyDriversService
    routing: MapProvider  # for the approach time of the nearest vehicle
    ttl_seconds: int
    nearby_radius_km: float
    availability_timeout_seconds: float = 1.2
    recorder: FissaSearchRecorder | None = None
    record_timeout_seconds: float = 1.0
    _eta_cache: dict[tuple, int | None] = field(default_factory=dict, init=False, repr=False)

    async def estimate(self, *, pickup: GeoPoint, dropoff: GeoPoint, category: str) -> list[dict]:
        started = time.perf_counter()
        search_id = uuid4() if self.recorder else None
        offers = await self._offers(pickup, dropoff, category, search_id)
        if search_id:
            await self._record(search_id, pickup, dropoff, offers, int((time.perf_counter() - started) * 1000))
        return offers

    async def _record(
        self, search_id: UUID, pickup: GeoPoint, dropoff: GeoPoint, offers: list[dict], response_ms: int,
    ) -> None:
        """Best effort: FISSA is answered even when the trace cannot be written."""
        search = FissaSearch(
            id=search_id,
            created_at=datetime.now(UTC),
            pickup_lat=pickup.lat,
            pickup_lng=pickup.lng,
            dropoff_lat=dropoff.lat,
            dropoff_lng=dropoff.lng,
            offers=[
                {"gamme": rng.gamme, "price": offer["price"], "available": offer["available"]}
                for rng, offer in zip(RANGES, offers, strict=False)
            ],
            response_ms=response_ms,
        )
        try:
            await asyncio.wait_for(self.recorder.record(search), timeout=self.record_timeout_seconds)
        except Exception as exc:  # noqa: BLE001
            # Type only: a database error message can carry the positions.
            log_event("fissa.search.record_failed", level="warning", exception_type=type(exc).__name__)

    async def _offers(
        self, pickup: GeoPoint, dropoff: GeoPoint, category: str, search_id: UUID | None,
    ) -> list[dict]:
        if category != FISSA_CATEGORY or not in_abidjan(pickup) or not in_abidjan(dropoff):
            return []
        offers = []
        for rng in RANGES:
            quote = await self.pricing.estimate_pricing(
                pickup, dropoff, VehicleCategory.STANDARD.value, rng.comfort.value,
            )
            available, eta_seconds = await self._availability(pickup, rng.comfort)
            offers.append({
                "name": rng.name,
                "category": FISSA_CATEGORY,
                "price": int(quote["estimated_fare"]),
                "price_kind": PRICE_KIND,
                "available": available,
                "eta_seconds": eta_seconds,
                "duration_min": max(1, math.ceil(int(quote["duration_seconds"]) / 60)),
                "distance_km": round(float(quote["distance_km"]), 2),
                "ttl_seconds": self.ttl_seconds,
                "deep_link": _deep_link(pickup, dropoff, rng.gamme, search_id),
            })
        return offers

    async def _availability(self, pickup: GeoPoint, comfort: ComfortLevel) -> tuple[bool, int | None]:
        """(a vehicle is free nearby, its approach time in seconds or None when unknown)."""
        try:
            found = await asyncio.wait_for(
                self.nearby.search(
                    origin=pickup,
                    radius_km=self.nearby_radius_km,
                    limit=1,
                    vehicle_category=VehicleCategory.STANDARD,
                    comfort_level=comfort,
                    is_review_account=False,
                ),
                timeout=self.availability_timeout_seconds,
            )
        except Exception as exc:  # noqa: BLE001 - the price is still answered; availability is just unknown
            log_event(
                "fissa.availability.failed",
                level="warning",
                comfort=comfort.value,
                exception_type=type(exc).__name__,
            )
            return False, None
        drivers = found["drivers"]
        if not drivers:
            return False, None
        position = drivers[0]["position"]
        return True, await self._eta_seconds(GeoPoint(lat=position["lat"], lng=position["lng"]), pickup)

    async def _eta_seconds(self, driver: GeoPoint, pickup: GeoPoint) -> int | None:
        key = (driver.lat, driver.lng, pickup.lat, pickup.lng)
        if key not in self._eta_cache:
            try:
                route = await asyncio.wait_for(
                    self.routing.estimate(driver, pickup, "palh_vtc"),
                    timeout=self.availability_timeout_seconds,
                )
                self._eta_cache[key] = int(route.duration_seconds)
            except Exception as exc:  # noqa: BLE001 - unknown approach time is answered as null
                log_event("fissa.eta.failed", level="warning", exception_type=type(exc).__name__)
                self._eta_cache[key] = None
        return self._eta_cache[key]


def _deep_link(pickup: GeoPoint, dropoff: GeoPoint, gamme: str, search_id: UUID | None) -> str:
    params = {
        "from_lat": pickup.lat,
        "from_lng": pickup.lng,
        "to_lat": dropoff.lat,
        "to_lng": dropoff.lng,
        "gamme": gamme,
        "source": "fissa",
    }
    if search_id:
        params["fissa_ref"] = str(search_id)
    return f"{DEEP_LINK_BASE}?{urlencode(params)}"
