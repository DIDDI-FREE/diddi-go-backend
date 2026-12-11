"""Ride domain interfaces — repository + service protocols.

Clean architecture rule: these protocols define WHAT the ride module needs
from its data / external layers, regardless of HOW. The SQLAlchemy-backed
implementations in `ride/infra/repositories.py` + `ride/infra/driver_location.py`
satisfy them today; tomorrow a Redis/DiddiMap swap or a DiddiPay migration
happens by changing the `infra/` without touching `application/` or `domain/`.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Protocol
from uuid import UUID

from app_base.modules.ride.domain.breakdown import (
    BreakdownDimension,
    BreakdownItem,
    BreakdownMetric,
    RideBreakdown,
)
from app_base.modules.ride.domain.entities import (
    DriverProfile,
    DriverStatus,
    EmergencyContact,
    PricingRule,
    Ride,
    RideEmergencyEvent,
    RideQuote,
    RideRating,
    RideRoutePoint,
    RideStatus,
    RideStatusTransition,
    RideStop,
    RideSupplement,
    Vehicle,
    VehicleCategory,
)
from app_base.modules.ride.domain.priority import (
    DispatchConfig,
    PriorityEvent,
    PriorityScore,
)
from app_base.modules.ride.domain.summary import RideFinanceSummaryTotals, RideSummaryTotals
from app_base.shared_kernel.types import GeoPoint


class RideSummaryRepository(Protocol):
    async def summarize_period(self, start: datetime, end: datetime) -> RideSummaryTotals: ...

    async def summarize_finance_period(self, start: datetime, end: datetime) -> RideFinanceSummaryTotals: ...


class RideBreakdownRepository(Protocol):
    async def aggregate(
        self,
        start: datetime,
        end: datetime,
        dimension: BreakdownDimension,
        metric: BreakdownMetric,
    ) -> tuple[BreakdownItem, ...]: ...


class RideBreakdownCache(Protocol):
    async def get(self, day: str, dimension: str, metric: str) -> RideBreakdown | None: ...

    async def set(
        self,
        day: str,
        dimension: str,
        metric: str,
        breakdown: RideBreakdown,
        *,
        ttl_seconds: int,
    ) -> None: ...


class RideRepository(Protocol):
    async def commit(self) -> None: ...

    async def save(self, ride: Ride) -> Ride: ...

    async def find_by_id(self, ride_id: UUID) -> Ride | None: ...

    async def find_by_share_token(self, token: str) -> Ride | None: ...

    async def find_active_by_driver_user_id(self, user_id: UUID) -> Ride | None: ...

    async def find_active_by_passenger_user_id(self, user_id: UUID) -> Ride | None: ...

    async def list_by(
        self,
        *,
        passenger_user_id: UUID | None = None,
        driver_id: UUID | None = None,
        status: RideStatus | None = None,
        from_date: datetime | None = None,
        to_date: datetime | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[Ride], int]:
        """Return a page of rides + the total item count for pagination."""
        ...

    async def has_active_ride(self, passenger_user_id: UUID) -> bool:
        """A passenger cannot have two rides in active states simultaneously.
        Active = {requested, matched, driver_en_route, in_progress, waiting}."""
        ...

    async def record_status_transition(self, transition: RideStatusTransition) -> None: ...

    async def latest_emergency_event(self, ride_id: UUID) -> RideEmergencyEvent | None: ...

    async def save_emergency_event(self, event: RideEmergencyEvent) -> RideEmergencyEvent: ...

    async def save_rating(self, rating: RideRating) -> RideRating: ...

    async def has_rated(self, ride_id: UUID, rater_role: str) -> bool: ...

    async def add_stop(self, stop: RideStop) -> RideStop: ...

    async def count_stops(self, ride_id: UUID) -> int: ...

    async def list_stops(self, ride_id: UUID) -> list[RideStop]: ...

    async def add_supplement(self, supplement: RideSupplement) -> RideSupplement: ...

    async def list_supplements(self, ride_id: UUID) -> list[RideSupplement]: ...

    async def find_supplement_for_update(
        self, ride_id: UUID, supplement_id: UUID,
    ) -> RideSupplement | None: ...

    async def save_supplement(self, supplement: RideSupplement) -> RideSupplement: ...

    async def accepted_supplements_total(self, ride_id: UUID) -> Decimal: ...

    async def save_route_points(self, points: list[RideRoutePoint]) -> None: ...

    async def save_route_point_batch(
        self,
        *,
        batch_id: UUID,
        actor_user_id: UUID,
        payload_hash: str,
        points: list[RideRoutePoint],
    ) -> tuple[int, bool, bool]: ...

    async def latest_route_point(self, ride_id: UUID) -> RideRoutePoint | None: ...

    async def list_route_points(self, ride_id: UUID) -> list[RideRoutePoint]: ...

    async def driver_scoring_stats(self, driver_id: UUID) -> dict:
        """Aggregate ride/rating stats for a DiddiGo driver score."""
        ...

    async def driver_rating_summary(self, driver_id: UUID) -> dict:
        """Aggregate valid passenger ratings used by the public driver profile."""
        ...

    async def passenger_scoring_stats(self, passenger_user_id: UUID) -> dict:
        """Aggregate ride/rating stats for a DiddiGo passenger score."""
        ...

    async def ride_rating_summary(self, ride_id: UUID) -> dict:
        """Aggregate ratings attached to one ride for the trip score."""
        ...


class DriverProfileRepository(Protocol):
    async def save(self, profile: DriverProfile) -> DriverProfile: ...

    async def find_by_user_id(self, user_id: UUID) -> DriverProfile | None: ...

    async def find_by_id(self, profile_id: UUID) -> DriverProfile | None: ...

    async def profile_ids_for_users(self, user_ids: list[UUID]) -> dict[UUID, UUID]:
        """Map auth user_ids -> driver_profile ids in one query.

        Lets the matcher translate its user-id shortlist to the profile ids the
        priority ledger is keyed by, without an N+1."""
        ...

    async def list_by_status(
        self,
        statuses: list[DriverStatus],
        *,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[DriverProfile], int]:
        """Return driver KYC/admin review queue entries + total count."""
        ...


class VehicleRepository(Protocol):
    async def find_active_for_driver(self, driver_id: UUID) -> Vehicle | None: ...

    async def find_by_id(self, vehicle_id: UUID) -> Vehicle | None: ...

    async def save(self, vehicle: Vehicle) -> Vehicle: ...

    async def list_by_verification_status(
        self,
        statuses: list[str],
        *,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[Vehicle], int]:
        """Return vehicle KYV/admin review queue entries + total count."""
        ...


class PricingRuleRepository(Protocol):
    async def find_active(
        self,
        city: str,
        vehicle_category: VehicleCategory,
        as_of: datetime | None = None,
    ) -> PricingRule | None:
        """Returns the single pricing rule in force for this city / category
        at time `as_of` (defaults to now). None if no rule has been seeded yet."""
        ...

    async def create(self, rule: PricingRule) -> PricingRule:
        """Store a new rule (ticket 483)."""
        ...

    async def list_active(self, as_of: datetime | None = None) -> list[PricingRule]:
        """The rule in force for every city / category (ticket 393)."""
        ...

    async def update_surge(self, rule_id: UUID, surge_multiplier: Decimal) -> None:
        """Change the surge multiplier of one rule (ticket 393). Caller commits."""
        ...

    async def list_by_kyc_status(
        self,
        statuses: list[str],
        *,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[DriverProfile], int]:
        """Return profiles filtered by the independent KYC dossier status."""
        ...


class RideQuoteRepository(Protocol):
    async def save(self, quote: RideQuote) -> RideQuote: ...

    async def find_by_id(self, quote_id: UUID) -> RideQuote | None: ...

    async def consume(self, quote: RideQuote, *, ride_id: UUID, consumed_at: datetime) -> None: ...


class DriverLocationService(Protocol):
    """Redis GEO-backed port for live driver position and availability.

    Members are the driver's **auth user_id** (what the JWT and WebSocket
    carry), not `driver_profiles.id`.
    """

    async def update_position(
        self, driver_id: UUID, location: GeoPoint, *, speed_kmh: float | None = None,
    ) -> None: ...

    async def get_speed_kmh(self, driver_id: UUID) -> float | None: ...

    async def set_available(self, driver_id: UUID, *, available: bool) -> None:
        """Add to / remove from the pool of candidates for new rides."""
        ...

    async def is_available(self, driver_id: UUID) -> bool: ...

    async def find_nearby(
        self, location: GeoPoint, radius_km: float, limit: int = 20,
    ) -> list[UUID]:
        """Driver IDs sorted nearest-first, filtered on presence only."""
        ...

    async def find_available_nearby(
        self, location: GeoPoint, radius_km: float, limit: int = 20,
    ) -> list[UUID]:
        """Matching candidates: present, idle, nearest first."""
        ...

    async def get_position(self, driver_id: UUID) -> GeoPoint | None: ...

    async def coordinates_for(self, user_ids: list[UUID]) -> dict[UUID, GeoPoint]:
        """Last known position for each given driver, for ETA ranking.

        Missing drivers are simply absent from the returned mapping."""
        ...

    async def go_offline(self, driver_id: UUID) -> None: ...


class OfferStore(Protocol):
    """Short-lived state for in-flight ride offers.

    Implemented against Redis (`ride/infra/offer_store.py`) because every
    entry is transient and TTL-driven: the offer key's expiry *is* the
    driver's response window.
    """

    async def open_offers(self, ride_id: UUID, driver_user_ids: list[UUID]) -> None:
        """Record the active offer wave and mark every driver as tried."""
        ...


class EmergencyContactRepository(Protocol):
    async def find_by_user_id(self, user_id: UUID) -> EmergencyContact | None: ...

    async def save(self, contact: EmergencyContact) -> EmergencyContact: ...

    async def delete_for_user(self, user_id: UUID) -> bool: ...

    async def current_offers(self, ride_id: UUID) -> set[UUID]:
        """Drivers currently holding the active offer wave."""
        ...

    async def close_offer(self, ride_id: UUID) -> None: ...

    async def decline_offer(self, ride_id: UUID, driver_user_id: UUID) -> bool:
        """Remove one driver from the active wave.

        Returns True if other drivers still hold the offer.
        """
        ...

    async def already_tried(self, ride_id: UUID) -> set[UUID]:
        """Drivers this ride has been offered to, so none is asked twice."""
        ...

    async def claim(self, ride_id: UUID, driver_user_id: UUID) -> bool:
        """Atomically claim the ride. True for exactly one caller."""
        ...

    async def release_claim(self, ride_id: UUID) -> None: ...

    async def clear(self, ride_id: UUID) -> None: ...


class PriorityLedgerPort(Protocol):
    """Append-only driver priority ledger (keyed by driver_profile_id)."""

    async def append(self, event: PriorityEvent) -> None: ...

    async def windowed_points(
        self,
        driver_ids: list[UUID],
        *,
        since: datetime,
        zone_id: UUID,
        now: datetime,
    ) -> dict[UUID, int]:
        """Sum of live points per driver over the window, for the given zone or
        global (zone_id NULL), excluding expired temp boosts. One query."""
        ...

    async def recent_events(self, driver_id: UUID, *, limit: int = 50) -> list[PriorityEvent]:
        """A driver's recent ledger entries, newest first (admin view, UC-110)."""
        ...

    async def active_rules(self, *, now: datetime) -> list[PriorityEvent]:
        """Currently-active explicit rules (unexpired temp boosts), UC-110."""
        ...


class PriorityProvider(Protocol):
    """Matcher-facing read port: windowed scores + the point→seconds bonus."""

    async def scores_for(
        self, driver_ids: list[UUID], *, zone_id: UUID, at: datetime,
    ) -> dict[UUID, PriorityScore]: ...

    def bonus_seconds(self, points: int) -> int: ...


class DispatchConfigStore(Protocol):
    """DB-backed dispatch configuration (UC-288), settings as seed defaults."""

    async def load(self) -> DispatchConfig: ...

    async def save(self, config: DispatchConfig) -> DispatchConfig: ...
