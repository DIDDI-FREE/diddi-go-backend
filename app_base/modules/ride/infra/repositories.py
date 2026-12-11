"""SQLAlchemy-backed ride repositories (batch 5 infrastructure).

Maps between `ride.domain.entities` dataclasses and the ORM models in
`ride.infra.models`. Geography conversion (PostGIS ↔ `GeoPoint`) lives here:
    - write: `Geography` column receives a `WKBElement` from `from_shape(Point(lng, lat))`
    - read: `to_shape(wkb_element)` returns a shapely `Point(x=lng, y=lat)`
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

from geoalchemy2.shape import from_shape, to_shape
from shapely.geometry import Point
from sqlalchemy import case, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app_base.core.errors import ApiError
from app_base.core.money import xof
from app_base.modules.ride.domain.entities import (
    ComfortLevel,
    DriverProfile,
    DriverStatus,
    EmergencyContact,
    KycStatus,
    PaymentMethod,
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
    VehicleVerificationStatus,
)
from app_base.modules.ride.infra import models as orm
from app_base.shared_kernel.types import GeoPoint

_ACTIVE_STATES = {
    RideStatus.REQUESTED,
    RideStatus.MATCHED,
    RideStatus.DRIVER_EN_ROUTE,
    RideStatus.ARRIVED,
    RideStatus.IN_PROGRESS,
    RideStatus.WAITING,
}


def _to_orm_geo(point: GeoPoint) -> object:
    # GeoAlchemy2 + PostGIS: store points with (lng, lat) order — shapely's
    # Point takes (x=lng, y=lat). WGS84 SRID 4326.
    return from_shape(Point(point.lng, point.lat), srid=4326)


def _from_orm_geo(value: object) -> GeoPoint:
    pt = to_shape(value)
    return GeoPoint(lat=float(pt.y), lng=float(pt.x))


def _supplement_to_domain(row: orm.RideSupplementModel) -> RideSupplement:
    return RideSupplement(
        id=row.id,
        ride_id=row.ride_id,
        amount=Decimal(str(row.amount)),
        reason=row.reason,
        custom_label=row.custom_label,
        source=row.source,
        status=row.status,
        created_by_user_id=row.created_by_user_id,
        created_at=row.created_at,
        decided_by_user_id=row.decided_by_user_id,
        decided_at=row.decided_at,
    )


# ---------------------------------------------------------------------------
# Rides
# ---------------------------------------------------------------------------

class SqlAlchemyRideRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def commit(self) -> None:
        await self._session.commit()

    async def save(self, ride: Ride) -> Ride:
        row: orm.RideModel | None = await self._session.get(orm.RideModel, ride.id)
        if row is None:
            row = orm.RideModel(id=ride.id)
            self._session.add(row)
        self._apply(row, ride)
        row.updated_at = datetime.now(UTC)
        await self._session.flush()
        return ride

    async def find_by_id(self, ride_id: UUID) -> Ride | None:
        row = await self._session.get(orm.RideModel, ride_id)
        if row is None:
            return None
        return self._to_domain(row)

    async def find_by_share_token(self, token: str) -> Ride | None:
        result = await self._session.execute(
            select(orm.RideModel).where(orm.RideModel.share_token == token),
        )
        row = result.scalar_one_or_none()
        if row is None:
            return None
        return self._to_domain(row)

    async def driver_user_id(self, driver_profile_id: UUID) -> UUID | None:
        """DiddiFreeID user id of a driver profile (the id other modules know the driver by)."""
        result = await self._session.execute(
            select(orm.DriverProfileModel.user_id).where(orm.DriverProfileModel.id == driver_profile_id)
        )
        return result.scalar_one_or_none()

    async def find_active_by_driver_user_id(self, user_id: UUID) -> Ride | None:
        result = await self._session.execute(
            select(orm.RideModel)
            .join(orm.DriverProfileModel, orm.RideModel.driver_id == orm.DriverProfileModel.id)
            .where(
                orm.DriverProfileModel.user_id == user_id,
                orm.RideModel.status.in_([status.value for status in _ACTIVE_STATES]),
            )
            .order_by(orm.RideModel.requested_at.desc())
            .limit(1),
        )
        row = result.scalar_one_or_none()
        return self._to_domain(row) if row is not None else None

    async def list_abandoned(self, *, started_before: datetime, limit: int) -> list[Ride]:
        """Rides still in progress or waiting that started before the given time (ticket 456)."""
        result = await self._session.execute(
            select(orm.RideModel)
            .where(
                orm.RideModel.status.in_([RideStatus.IN_PROGRESS.value, RideStatus.WAITING.value]),
                orm.RideModel.started_at < started_before,
            )
            .order_by(orm.RideModel.started_at.asc())
            .limit(limit),
        )
        return [self._to_domain(row) for row in result.scalars().all()]

    async def find_active_by_passenger_user_id(self, user_id: UUID) -> Ride | None:
        """Return the latest live ride owned by a passenger.

        This mirrors the driver lookup used by the reconnect flow.  Keeping the
        query in the repository ensures ``GET /rides/active/current`` works for
        passengers without loading a paginated history first.
        """
        result = await self._session.execute(
            select(orm.RideModel)
            .where(
                orm.RideModel.passenger_user_id == user_id,
                orm.RideModel.status.in_([status.value for status in _ACTIVE_STATES]),
            )
            .order_by(orm.RideModel.requested_at.desc())
            .limit(1),
        )
        row = result.scalar_one_or_none()
        return self._to_domain(row) if row is not None else None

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
        q = select(orm.RideModel)
        if passenger_user_id is not None:
            q = q.where(orm.RideModel.passenger_user_id == passenger_user_id)
        if driver_id is not None:
            q = q.where(orm.RideModel.driver_id == driver_id)
        if status is not None:
            q = q.where(orm.RideModel.status == status.value)
        if from_date is not None:
            q = q.where(orm.RideModel.requested_at >= from_date)
        if to_date is not None:
            q = q.where(orm.RideModel.requested_at < to_date)

        count_q = select(func.count()).select_from(q.subquery())
        total = (await self._session.execute(count_q)).scalar() or 0

        q = q.order_by(orm.RideModel.requested_at.desc())
        q = q.offset((page - 1) * page_size).limit(page_size)
        result = await self._session.execute(q)
        rides = [self._to_domain(r) for r in result.scalars().all()]
        return rides, int(total)

    async def list_open_rewards_reservations(self, *, since: datetime, limit: int) -> list[Ride]:
        """Ended rides whose Rewards reservation is neither confirmed nor released (ticket 014)."""
        ended = [
            RideStatus.COMPLETED.value,
            RideStatus.CANCELLED_BY_PASSENGER.value,
            RideStatus.CANCELLED_BY_DRIVER.value,
            RideStatus.NO_DRIVER_FOUND.value,
        ]
        q = (
            select(orm.RideModel)
            .where(
                orm.RideModel.rewards_reservation_id.is_not(None),
                orm.RideModel.requested_at >= since,
                or_(
                    orm.RideModel.rewards_status == "release_deferred",
                    (orm.RideModel.rewards_status == "reserved") & orm.RideModel.status.in_(ended),
                ),
            )
            .order_by(orm.RideModel.requested_at)
            .limit(limit)
        )
        result = await self._session.execute(q)
        return [self._to_domain(row) for row in result.scalars().all()]

    async def has_active_ride(self, passenger_user_id: UUID) -> bool:
        statuses = [s.value for s in _ACTIVE_STATES]
        result = await self._session.execute(
            select(func.count(orm.RideModel.id)).where(
                orm.RideModel.passenger_user_id == passenger_user_id,
                orm.RideModel.status.in_(statuses),
            ),
        )
        return (result.scalar_one() or 0) > 0

    async def record_status_transition(self, transition: RideStatusTransition) -> None:
        row = orm.RideStatusHistoryModel(
            id=Ride.new_id(),
            ride_id=transition.ride_id,
            from_status=transition.from_status.value if transition.from_status else None,
            to_status=transition.to_status.value,
            changed_at=transition.changed_at,
            extra=transition.metadata,
        )
        self._session.add(row)
        await self._session.flush()

    async def latest_emergency_event(self, ride_id: UUID) -> RideEmergencyEvent | None:
        result = await self._session.execute(
            select(orm.RideEmergencyEventModel)
            .where(orm.RideEmergencyEventModel.ride_id == ride_id)
            .order_by(orm.RideEmergencyEventModel.sequence.desc())
            .limit(1),
        )
        row = result.scalar_one_or_none()
        if row is None:
            return None
        return RideEmergencyEvent(
            id=row.id,
            ride_id=row.ride_id,
            actor_user_id=row.actor_user_id,
            actor_role=row.actor_role,
            requested_at=row.requested_at,
            note=row.note,
            sequence=row.sequence,
            contact_notified=row.contact_notified,
            notification_results=row.notification_results,
        )

    async def save_emergency_event(self, event: RideEmergencyEvent) -> RideEmergencyEvent:
        self._session.add(
            orm.RideEmergencyEventModel(
                id=event.id,
                ride_id=event.ride_id,
                actor_user_id=event.actor_user_id,
                actor_role=event.actor_role,
                requested_at=event.requested_at,
                note=event.note,
                sequence=event.sequence,
                contact_notified=event.contact_notified,
                notification_results=event.notification_results,
            ),
        )
        await self._session.flush()
        return event

    async def save_rating(self, rating: RideRating) -> RideRating:
        row = orm.RideRatingModel(
            id=rating.id,
            ride_id=rating.ride_id,
            rater_role=rating.rater_role,
            rating=rating.rating,
            comment=rating.comment,
            created_at=rating.created_at or datetime.now(UTC),
        )
        self._session.add(row)
        try:
            await self._session.flush()
        except IntegrityError as exc:
            await self._session.rollback()
            if "ride_ratings_ride_rater_unique" in str(exc.orig):
                from app_base.core.errors import ApiError

                raise ApiError(409, "RATING_ALREADY_SUBMITTED", "La notation a deja ete envoyee pour ce role.") from exc
            raise
        return rating

    async def has_rated(self, ride_id: UUID, rater_role: str) -> bool:
        result = await self._session.execute(
            select(func.count(orm.RideRatingModel.id)).where(
                orm.RideRatingModel.ride_id == ride_id,
                orm.RideRatingModel.rater_role == rater_role,
            ),
        )
        return (result.scalar_one() or 0) > 0

    async def add_stop(self, stop: RideStop) -> RideStop:
        # Serialize passenger/driver additions so they cannot choose the same
        # sequence. Recheck state after waiting for the ride lock.
        result = await self._session.execute(
            select(orm.RideModel.status).where(orm.RideModel.id == stop.ride_id).with_for_update(),
        )
        status = result.scalar_one_or_none()
        if status not in {RideStatus.IN_PROGRESS.value, RideStatus.WAITING.value}:
            raise ApiError(409, "RIDE_NOT_ACTIVE", "Action possible uniquement pendant la course.")
        result = await self._session.execute(
            select(func.max(orm.RideStopModel.sequence)).where(orm.RideStopModel.ride_id == stop.ride_id),
        )
        previous = result.scalar_one_or_none()
        stop.sequence = 0 if previous is None else previous + 1
        row = orm.RideStopModel(
            id=stop.id,
            ride_id=stop.ride_id,
            sequence=stop.sequence,
            latitude=stop.latitude,
            longitude=stop.longitude,
            address=stop.address,
            note=stop.note,
            created_at=stop.created_at or datetime.now(UTC),
        )
        self._session.add(row)
        await self._session.flush()
        return stop

    async def list_stops(self, ride_id: UUID) -> list[RideStop]:
        result = await self._session.execute(
            select(orm.RideStopModel).where(orm.RideStopModel.ride_id == ride_id).order_by(
                orm.RideStopModel.sequence, orm.RideStopModel.created_at, orm.RideStopModel.id,
            ),
        )
        return [RideStop(
            id=row.id, ride_id=row.ride_id, sequence=row.sequence,
            latitude=float(row.latitude), longitude=float(row.longitude),
            address=row.address, note=row.note, created_at=row.created_at,
        ) for row in result.scalars().all()]

    async def count_stops(self, ride_id: UUID) -> int:
        result = await self._session.execute(
            select(func.count(orm.RideStopModel.id)).where(
                orm.RideStopModel.ride_id == ride_id,
            ),
        )
        return int(result.scalar_one() or 0)

    async def add_supplement(self, supplement: RideSupplement) -> RideSupplement:
        row = orm.RideSupplementModel(
            id=supplement.id,
            ride_id=supplement.ride_id,
            amount=xof(supplement.amount),
            reason=supplement.reason,
            custom_label=supplement.custom_label,
            source=supplement.source,
            status=supplement.status,
            created_by_user_id=supplement.created_by_user_id,
            created_at=supplement.created_at or datetime.now(UTC),
            decided_by_user_id=supplement.decided_by_user_id,
            decided_at=supplement.decided_at,
        )
        self._session.add(row)
        await self._session.flush()
        return supplement

    async def list_supplements(self, ride_id: UUID) -> list[RideSupplement]:
        result = await self._session.execute(
            select(orm.RideSupplementModel)
            .where(orm.RideSupplementModel.ride_id == ride_id)
            .order_by(orm.RideSupplementModel.created_at.asc()),
        )
        return [_supplement_to_domain(row) for row in result.scalars().all()]

    async def find_supplement_for_update(
        self, ride_id: UUID, supplement_id: UUID,
    ) -> RideSupplement | None:
        # Serialize decisions for one ride so two accepted proposals cannot
        # overwrite the aggregate fare total with stale values.
        await self._session.execute(
            select(orm.RideModel.id).where(orm.RideModel.id == ride_id).with_for_update(),
        )
        result = await self._session.execute(
            select(orm.RideSupplementModel)
            .where(
                orm.RideSupplementModel.id == supplement_id,
                orm.RideSupplementModel.ride_id == ride_id,
            )
            .with_for_update(),
        )
        row = result.scalar_one_or_none()
        return _supplement_to_domain(row) if row is not None else None

    async def save_supplement(self, supplement: RideSupplement) -> RideSupplement:
        row = await self._session.get(orm.RideSupplementModel, supplement.id)
        if row is None:
            raise ValueError("supplement not found")
        row.status = supplement.status
        row.decided_by_user_id = supplement.decided_by_user_id
        row.decided_at = supplement.decided_at
        await self._session.flush()
        return supplement

    async def accepted_supplements_total(self, ride_id: UUID) -> Decimal:
        result = await self._session.execute(
            select(func.coalesce(func.sum(orm.RideSupplementModel.amount), 0)).where(
                orm.RideSupplementModel.ride_id == ride_id,
                orm.RideSupplementModel.status == "accepted",
            ),
        )
        return Decimal(str(result.scalar_one()))

    async def save_route_points(self, points: list[RideRoutePoint]) -> None:
        for point in points:
            self._session.add(
                orm.RideRoutePointModel(
                    ride_id=point.ride_id,
                    location=_to_orm_geo(point.location),
                    recorded_at=point.recorded_at,
                    heading=point.heading,
                    speed_kmh=point.speed_kmh,
                    accuracy_m=point.accuracy_m,
                    source=point.source,
                    extra=point.extra,
                ),
            )
        await self._session.flush()

    async def save_route_point_batch(
        self,
        *,
        batch_id: UUID,
        actor_user_id: UUID,
        payload_hash: str,
        points: list[RideRoutePoint],
    ) -> tuple[int, bool, bool]:
        if not points:
            return 0, False, False
        statement = (
            pg_insert(orm.RideLocationBatchModel)
            .values(
                ride_id=points[0].ride_id,
                batch_id=batch_id,
                actor_user_id=actor_user_id,
                samples_count=len(points),
                payload_hash=payload_hash,
            )
            .on_conflict_do_nothing(constraint="uq_ride_location_batch")
            .returning(orm.RideLocationBatchModel.id)
        )
        inserted = (await self._session.execute(statement)).scalar_one_or_none()
        if inserted is None:
            existing = await self._session.execute(
                select(
                    orm.RideLocationBatchModel.samples_count,
                    orm.RideLocationBatchModel.payload_hash,
                ).where(
                    orm.RideLocationBatchModel.ride_id == points[0].ride_id,
                    orm.RideLocationBatchModel.batch_id == batch_id,
                )
            )
            samples_count, existing_hash = existing.one()
            return int(samples_count), True, existing_hash != payload_hash
        await self.save_route_points(points)
        return len(points), False, False

    async def latest_route_point(self, ride_id: UUID) -> RideRoutePoint | None:
        result = await self._session.execute(
            select(orm.RideRoutePointModel)
            .where(orm.RideRoutePointModel.ride_id == ride_id)
            .order_by(orm.RideRoutePointModel.recorded_at.desc())
            .limit(1),
        )
        row = result.scalar_one_or_none()
        if row is None:
            return None
        return RideRoutePoint(
            ride_id=row.ride_id,
            location=_from_orm_geo(row.location),
            recorded_at=row.recorded_at,
            heading=row.heading,
            speed_kmh=Decimal(str(row.speed_kmh)) if row.speed_kmh is not None else None,
            accuracy_m=Decimal(str(row.accuracy_m)) if row.accuracy_m is not None else None,
            source=row.source,
            extra=row.extra,
        )

    async def list_route_points(self, ride_id: UUID) -> list[RideRoutePoint]:
        result = await self._session.execute(
            select(orm.RideRoutePointModel)
            .where(orm.RideRoutePointModel.ride_id == ride_id)
            .order_by(orm.RideRoutePointModel.recorded_at.asc(), orm.RideRoutePointModel.id.asc()),
        )
        return [
            RideRoutePoint(
                ride_id=row.ride_id,
                location=_from_orm_geo(row.location),
                recorded_at=row.recorded_at,
                heading=row.heading,
                speed_kmh=Decimal(str(row.speed_kmh)) if row.speed_kmh is not None else None,
                accuracy_m=Decimal(str(row.accuracy_m)) if row.accuracy_m is not None else None,
                source=row.source,
                extra=row.extra,
            )
            for row in result.scalars().all()
        ]

    async def driver_scoring_stats(self, driver_id: UUID) -> dict:
        eligible = or_(
            orm.RideModel.status == RideStatus.COMPLETED.value,
            orm.RideModel.status == RideStatus.CANCELLED_BY_DRIVER.value,
        )
        ride_stats = await self._session.execute(
            select(
                func.count(orm.RideModel.id),
                func.coalesce(func.sum(case((eligible, 1), else_=0)), 0),
                func.coalesce(
                    func.sum(case((orm.RideModel.status == RideStatus.COMPLETED.value, 1), else_=0)),
                    0,
                ),
                func.coalesce(
                    func.sum(case((orm.RideModel.status == RideStatus.CANCELLED_BY_DRIVER.value, 1), else_=0)),
                    0,
                ),
                func.coalesce(
                    func.sum(case((orm.RideModel.emergency_status.is_not(None), 1), else_=0)),
                    0,
                ),
            ).where(orm.RideModel.driver_id == driver_id),
        )
        rating_stats = await self._session.execute(
            select(
                func.count(orm.RideRatingModel.id),
                func.avg(orm.RideRatingModel.rating),
            )
            .join(orm.RideModel, orm.RideRatingModel.ride_id == orm.RideModel.id)
            .where(
                orm.RideModel.driver_id == driver_id,
                orm.RideRatingModel.rater_role == "passenger",
                orm.RideModel.status == RideStatus.COMPLETED.value,
            ),
        )
        total, eligible_rides, completed, cancelled, emergencies = ride_stats.one()
        rating_count, rating_avg = rating_stats.one()
        return {
            "total_rides": int(total or 0),
            "eligible_rides": int(eligible_rides or 0),
            "completed_rides": int(completed or 0),
            "cancelled_rides": int(cancelled or 0),
            "emergency_reports": int(emergencies or 0),
            "rating_count": int(rating_count or 0),
            "rating_avg": Decimal(str(rating_avg)) if rating_avg is not None else None,
        }

    async def driver_rating_summary(self, driver_id: UUID) -> dict:
        result = await self._session.execute(
            select(
                func.count(orm.RideRatingModel.id),
                func.avg(orm.RideRatingModel.rating),
            )
            .join(orm.RideModel, orm.RideRatingModel.ride_id == orm.RideModel.id)
            .where(
                orm.RideModel.driver_id == driver_id,
                orm.RideModel.status == RideStatus.COMPLETED.value,
                orm.RideRatingModel.rater_role == "passenger",
            ),
        )
        rating_count, rating_avg = result.one()
        return {
            "rating_count": int(rating_count or 0),
            "rating_avg": Decimal(str(rating_avg)) if rating_avg is not None else None,
        }

    async def passenger_scoring_stats(self, passenger_user_id: UUID) -> dict:
        eligible = or_(
            orm.RideModel.status == RideStatus.COMPLETED.value,
            orm.RideModel.status == RideStatus.CANCELLED_BY_PASSENGER.value,
        )
        ride_stats = await self._session.execute(
            select(
                func.count(orm.RideModel.id),
                func.coalesce(func.sum(case((eligible, 1), else_=0)), 0),
                func.coalesce(
                    func.sum(case((orm.RideModel.status == RideStatus.COMPLETED.value, 1), else_=0)),
                    0,
                ),
                func.coalesce(
                    func.sum(case((orm.RideModel.status == RideStatus.CANCELLED_BY_PASSENGER.value, 1), else_=0)),
                    0,
                ),
                func.coalesce(
                    func.sum(case((orm.RideModel.emergency_status.is_not(None), 1), else_=0)),
                    0,
                ),
            ).where(orm.RideModel.passenger_user_id == passenger_user_id),
        )
        rating_stats = await self._session.execute(
            select(
                func.count(orm.RideRatingModel.id),
                func.avg(orm.RideRatingModel.rating),
            )
            .join(orm.RideModel, orm.RideRatingModel.ride_id == orm.RideModel.id)
            .where(
                orm.RideModel.passenger_user_id == passenger_user_id,
                orm.RideRatingModel.rater_role == "driver",
                orm.RideModel.status == RideStatus.COMPLETED.value,
            ),
        )
        total, eligible_rides, completed, cancelled, emergencies = ride_stats.one()
        rating_count, rating_avg = rating_stats.one()
        return {
            "total_rides": int(total or 0),
            "eligible_rides": int(eligible_rides or 0),
            "completed_rides": int(completed or 0),
            "cancelled_rides": int(cancelled or 0),
            "emergency_reports": int(emergencies or 0),
            "rating_count": int(rating_count or 0),
            "rating_avg": Decimal(str(rating_avg)) if rating_avg is not None else None,
        }

    async def ride_rating_summary(self, ride_id: UUID) -> dict:
        result = await self._session.execute(
            select(
                func.count(orm.RideRatingModel.id),
                func.avg(orm.RideRatingModel.rating),
            ).where(orm.RideRatingModel.ride_id == ride_id),
        )
        rating_count, rating_avg = result.one()
        return {
            "rating_count": int(rating_count or 0),
            "rating_avg": Decimal(str(rating_avg)) if rating_avg is not None else None,
        }

    # -- mapping helpers -----------------------------------------------------

    @staticmethod
    def _apply(row: orm.RideModel, ride: Ride) -> None:
        row.passenger_user_id = ride.passenger_user_id
        row.status = ride.status.value
        row.vehicle_category = ride.vehicle_category.value
        row.comfort_level = ride.comfort_level.value
        row.is_review_account = ride.is_review_account
        row.pickup_location = _to_orm_geo(ride.pickup_location) if ride.pickup_location else row.pickup_location  # type: ignore[assignment]
        row.pickup_address = ride.pickup_address
        row.dropoff_location = _to_orm_geo(ride.dropoff_location) if ride.dropoff_location else row.dropoff_location  # type: ignore[assignment]
        row.dropoff_address = ride.dropoff_address
        row.scheduled_at = ride.scheduled_at
        row.requested_at = ride.requested_at or datetime.now(UTC)
        row.matched_at = ride.matched_at
        row.arrived_at = ride.arrived_at
        row.started_at = ride.started_at
        row.completed_at = ride.completed_at
        row.cancelled_at = ride.cancelled_at
        row.cancellation_reason = ride.cancellation_reason
        row.completion_reason = ride.completion_reason
        row.early_stop_requested_at = ride.early_stop_requested_at
        row.early_stop_expires_at = ride.early_stop_expires_at
        row.early_stop_requested_by_user_id = ride.early_stop_requested_by_user_id
        row.early_stop_confirmed_at = ride.early_stop_confirmed_at
        row.estimated_fare = xof(ride.estimated_fare)
        row.final_fare = xof(ride.final_fare)
        row.waiting_started_at = ride.waiting_started_at
        row.waiting_duration_seconds = ride.waiting_duration_seconds
        row.waiting_fee = xof(ride.waiting_fee)
        row.supplements_total = xof(ride.supplements_total)
        row.waiting_rate_per_minute = ride.waiting_rate_per_minute
        row.pre_ride_wait_started_at = ride.pre_ride_wait_started_at
        row.pre_ride_wait_seconds = ride.pre_ride_wait_seconds
        row.pre_ride_wait_fee = xof(ride.pre_ride_wait_fee)
        row.currency = ride.currency
        row.distance_km = ride.distance_km
        row.duration_seconds = ride.duration_seconds
        row.base_fare = xof(ride.base_fare)
        row.distance_fare = xof(ride.distance_fare)
        row.duration_fare = xof(ride.duration_fare)
        row.surge_multiplier = ride.surge_multiplier
        row.surge_cap = ride.surge_cap
        row.commission_rate = ride.commission_rate
        row.driver_payout_estimate = xof(ride.driver_payout_estimate)
        row.platform_commission = xof(ride.platform_commission)
        row.actual_distance_km = ride.actual_distance_km
        row.actual_duration_seconds = ride.actual_duration_seconds
        row.actual_pricing_fare = xof(ride.actual_pricing_fare)
        row.pricing_delta = xof(ride.pricing_delta)
        row.map_trace_id = ride.map_trace_id
        row.trace_analysis_status = ride.trace_analysis_status
        row.trace_analysis_error_code = ride.trace_analysis_error_code
        row.trace_recommendation = ride.trace_recommendation
        row.trace_quality_label = ride.trace_quality_label
        row.trace_quality_score = ride.trace_quality_score
        row.trace_points_count = ride.trace_points_count
        row.trace_usable_points_count = ride.trace_usable_points_count
        row.payment_method = ride.payment_method.value
        row.quote_id = ride.quote_id
        row.rewards_campaign_id = ride.rewards_campaign_id
        row.rewards_entitlement_id = ride.rewards_entitlement_id
        row.rewards_campaign_version_id = ride.rewards_campaign_version_id
        row.rewards_discount_amount = xof(ride.rewards_discount_amount)
        row.rewards_reservation_id = ride.rewards_reservation_id
        row.rewards_consumption_id = ride.rewards_consumption_id
        row.rewards_status = ride.rewards_status
        row.rewards_offer = ride.rewards_offer
        row.start_code_hash = ride.start_code_hash
        row.start_code_attempts = ride.start_code_attempts
        row.start_code_blocked_at = ride.start_code_blocked_at
        row.start_code_used_at = ride.start_code_used_at
        row.driver_id = ride.driver_id
        row.vehicle_id = ride.vehicle_id
        row.payment_transaction_id = ride.payment_transaction_id
        row.share_token = ride.share_token
        row.share_expires_at = ride.share_expires_at
        row.emergency_requested_at = ride.emergency_requested_at
        row.emergency_status = ride.emergency_status
        row.emergency_note = ride.emergency_note

    @classmethod
    def _to_domain(cls, row: orm.RideModel) -> Ride:
        return Ride(
            id=row.id,
            passenger_user_id=row.passenger_user_id,
            status=RideStatus(row.status),
            vehicle_category=VehicleCategory(row.vehicle_category),
            comfort_level=ComfortLevel(row.comfort_level),
            is_review_account=row.is_review_account,
            pickup_location=_from_orm_geo(row.pickup_location) if row.pickup_location is not None else None,
            pickup_address=row.pickup_address,
            dropoff_location=_from_orm_geo(row.dropoff_location) if row.dropoff_location is not None else None,
            dropoff_address=row.dropoff_address,
            scheduled_at=row.scheduled_at,
            requested_at=row.requested_at,
            matched_at=row.matched_at,
            arrived_at=row.arrived_at,
            started_at=row.started_at,
            completed_at=row.completed_at,
            cancelled_at=row.cancelled_at,
            cancellation_reason=row.cancellation_reason,
            completion_reason=row.completion_reason,
            early_stop_requested_at=row.early_stop_requested_at,
            early_stop_expires_at=row.early_stop_expires_at,
            early_stop_requested_by_user_id=row.early_stop_requested_by_user_id,
            early_stop_confirmed_at=row.early_stop_confirmed_at,
            estimated_fare=Decimal(str(row.estimated_fare)) if row.estimated_fare is not None else None,
            final_fare=Decimal(str(row.final_fare)) if row.final_fare is not None else None,
            waiting_started_at=row.waiting_started_at,
            waiting_duration_seconds=row.waiting_duration_seconds,
            waiting_fee=Decimal(str(row.waiting_fee)),
            supplements_total=Decimal(str(row.supplements_total)),
            waiting_rate_per_minute=Decimal(str(row.waiting_rate_per_minute))
            if row.waiting_rate_per_minute is not None
            else None,
            pre_ride_wait_started_at=row.pre_ride_wait_started_at,
            pre_ride_wait_seconds=row.pre_ride_wait_seconds,
            pre_ride_wait_fee=Decimal(str(row.pre_ride_wait_fee)),
            currency=row.currency,
            distance_km=Decimal(str(row.distance_km)) if row.distance_km is not None else None,
            duration_seconds=row.duration_seconds,
            base_fare=Decimal(str(row.base_fare)) if row.base_fare is not None else None,
            distance_fare=Decimal(str(row.distance_fare)) if row.distance_fare is not None else None,
            duration_fare=Decimal(str(row.duration_fare)) if row.duration_fare is not None else None,
            surge_multiplier=Decimal(str(row.surge_multiplier)),
            surge_cap=Decimal(str(row.surge_cap)),
            commission_rate=Decimal(str(row.commission_rate)),
            driver_payout_estimate=Decimal(str(row.driver_payout_estimate))
            if row.driver_payout_estimate is not None
            else None,
            platform_commission=Decimal(str(row.platform_commission)) if row.platform_commission is not None else None,
            actual_distance_km=Decimal(str(row.actual_distance_km)) if row.actual_distance_km is not None else None,
            actual_duration_seconds=row.actual_duration_seconds,
            actual_pricing_fare=Decimal(str(row.actual_pricing_fare)) if row.actual_pricing_fare is not None else None,
            pricing_delta=Decimal(str(row.pricing_delta)) if row.pricing_delta is not None else None,
            map_trace_id=row.map_trace_id,
            trace_analysis_status=row.trace_analysis_status,
            trace_analysis_error_code=row.trace_analysis_error_code,
            trace_recommendation=row.trace_recommendation,
            trace_quality_label=row.trace_quality_label,
            trace_quality_score=Decimal(str(row.trace_quality_score)) if row.trace_quality_score is not None else None,
            trace_points_count=row.trace_points_count,
            trace_usable_points_count=row.trace_usable_points_count,
            payment_method=PaymentMethod(row.payment_method),
            quote_id=row.quote_id,
            rewards_campaign_id=row.rewards_campaign_id,
            rewards_entitlement_id=row.rewards_entitlement_id,
            rewards_campaign_version_id=row.rewards_campaign_version_id,
            rewards_discount_amount=Decimal(str(row.rewards_discount_amount))
            if row.rewards_discount_amount is not None
            else None,
            rewards_reservation_id=row.rewards_reservation_id,
            rewards_consumption_id=row.rewards_consumption_id,
            rewards_status=row.rewards_status,
            rewards_offer=row.rewards_offer,
            start_code_hash=row.start_code_hash,
            start_code_attempts=row.start_code_attempts,
            start_code_blocked_at=row.start_code_blocked_at,
            start_code_used_at=row.start_code_used_at,
            driver_id=row.driver_id,
            vehicle_id=row.vehicle_id,
            payment_transaction_id=row.payment_transaction_id,
            share_token=row.share_token,
            share_expires_at=row.share_expires_at,
            emergency_requested_at=row.emergency_requested_at,
            emergency_status=row.emergency_status,
            emergency_note=row.emergency_note,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )


class SqlAlchemyRideQuoteRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def save(self, quote: RideQuote) -> RideQuote:
        # A `fissa_ref` that matches no search is dropped, the quote is unchanged (ticket 282).
        if quote.fissa_search_id and await self._session.get(orm.FissaSearchModel, quote.fissa_search_id) is None:
            quote.fissa_search_id = None
        row = orm.RideQuoteModel(
            id=quote.id,
            passenger_user_id=quote.passenger_user_id,
            pickup_lat=Decimal(str(quote.pickup_location.lat)),
            pickup_lng=Decimal(str(quote.pickup_location.lng)),
            pickup_address=quote.pickup_address,
            dropoff_lat=Decimal(str(quote.dropoff_location.lat)),
            dropoff_lng=Decimal(str(quote.dropoff_location.lng)),
            dropoff_address=quote.dropoff_address,
            vehicle_category=quote.vehicle_category.value,
            comfort_level=quote.comfort_level.value,
            estimated_fare=xof(quote.estimated_fare),
            distance_km=quote.distance_km,
            duration_seconds=quote.duration_seconds,
            base_fare=xof(quote.base_fare),
            distance_fare=xof(quote.distance_fare),
            duration_fare=xof(quote.duration_fare),
            surge_multiplier=quote.surge_multiplier,
            surge_cap=quote.surge_cap,
            commission_rate=quote.commission_rate,
            platform_commission=xof(quote.platform_commission),
            driver_payout_estimate=xof(quote.driver_payout_estimate),
            tariff_version=quote.tariff_version,
            expires_at=quote.expires_at,
            consumed_at=quote.consumed_at,
            ride_id=quote.ride_id,
            rewards_campaign_id=quote.rewards_campaign_id,
            rewards_entitlement_id=quote.rewards_entitlement_id,
            rewards_campaign_version_id=quote.rewards_campaign_version_id,
            rewards_discount_amount=xof(quote.rewards_discount_amount),
            rewards_final_amount=xof(quote.rewards_final_amount),
            rewards_reason=quote.rewards_reason,
            rewards_quote_id=quote.rewards_quote_id,
            rewards_offer=quote.rewards_offer,
            fissa_search_id=quote.fissa_search_id,
        )
        self._session.add(row)
        await self._session.flush()

        return quote

    async def find_by_id(self, quote_id: UUID) -> RideQuote | None:
        result = await self._session.execute(
            select(orm.RideQuoteModel).where(orm.RideQuoteModel.id == quote_id).with_for_update(),
        )
        row = result.scalar_one_or_none()
        return self._to_domain(row) if row is not None else None

    async def find_active_by_passenger_user_id(self, user_id: UUID) -> Ride | None:
        result = await self._session.execute(
            select(orm.RideModel)
            .where(
                orm.RideModel.passenger_user_id == user_id,
                orm.RideModel.status.in_([status.value for status in _ACTIVE_STATES]),
            )
            .order_by(orm.RideModel.requested_at.desc())
            .limit(1),
        )
        row = result.scalar_one_or_none()
        return self._to_domain(row) if row is not None else None

    async def consume(self, quote: RideQuote, *, ride_id: UUID, consumed_at: datetime) -> None:
        row = await self._session.get(orm.RideQuoteModel, quote.id)
        if row is None:
            return
        row.ride_id = ride_id
        row.consumed_at = consumed_at
        quote.ride_id = ride_id
        quote.consumed_at = consumed_at
        await self._session.flush()

    @staticmethod
    def _to_domain(row: orm.RideQuoteModel) -> RideQuote:
        return RideQuote(
            id=row.id,
            passenger_user_id=row.passenger_user_id,
            pickup_location=GeoPoint(lat=float(row.pickup_lat), lng=float(row.pickup_lng)),
            pickup_address=row.pickup_address,
            dropoff_location=GeoPoint(lat=float(row.dropoff_lat), lng=float(row.dropoff_lng)),
            dropoff_address=row.dropoff_address,
            vehicle_category=VehicleCategory(row.vehicle_category),
            comfort_level=ComfortLevel(row.comfort_level),
            estimated_fare=Decimal(str(row.estimated_fare)),
            distance_km=Decimal(str(row.distance_km)),
            duration_seconds=row.duration_seconds,
            base_fare=Decimal(str(row.base_fare)),
            distance_fare=Decimal(str(row.distance_fare)),
            duration_fare=Decimal(str(row.duration_fare)),
            surge_multiplier=Decimal(str(row.surge_multiplier)),
            surge_cap=Decimal(str(row.surge_cap)),
            commission_rate=Decimal(str(row.commission_rate)),
            platform_commission=Decimal(str(row.platform_commission)),
            driver_payout_estimate=Decimal(str(row.driver_payout_estimate)),
            tariff_version=row.tariff_version,
            expires_at=row.expires_at,
            consumed_at=row.consumed_at,
            ride_id=row.ride_id,
            rewards_campaign_id=row.rewards_campaign_id,
            rewards_entitlement_id=row.rewards_entitlement_id,
            rewards_campaign_version_id=row.rewards_campaign_version_id,
            rewards_discount_amount=Decimal(str(row.rewards_discount_amount))
            if row.rewards_discount_amount is not None
            else None,
            rewards_final_amount=Decimal(str(row.rewards_final_amount))
            if row.rewards_final_amount is not None
            else None,
            rewards_reason=row.rewards_reason,
            rewards_quote_id=row.rewards_quote_id,
            rewards_offer=row.rewards_offer,
            created_at=row.created_at,
        )


# ---------------------------------------------------------------------------
# Drivers / vehicles / pricing
# ---------------------------------------------------------------------------

class SqlAlchemyDriverProfileRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def save(self, profile: DriverProfile) -> DriverProfile:
        row: orm.DriverProfileModel | None = await self._session.get(
            orm.DriverProfileModel, profile.id,
        )
        if row is None:
            row = orm.DriverProfileModel(id=profile.id)
            self._session.add(row)
        row.user_id = profile.user_id
        row.license_number = profile.license_number
        row.status = profile.status.value
        row.rating_avg = profile.rating_avg
        row.rating_count = profile.rating_count
        row.license_verified_at = profile.license_verified_at
        row.legal_name = profile.legal_name
        row.birth_date = profile.birth_date
        row.residence_address = profile.residence_address
        row.license_document_file_id = profile.license_document_file_id
        row.license_back_document_file_id = profile.license_back_document_file_id
        row.national_id_document_file_id = profile.national_id_document_file_id
        row.national_id_back_document_file_id = profile.national_id_back_document_file_id
        row.selfie_document_file_id = profile.selfie_document_file_id
        row.profile_photo_file_id = profile.profile_photo_file_id
        row.license_document_url = profile.license_document_url
        row.license_back_document_url = profile.license_back_document_url
        row.national_id_document_url = profile.national_id_document_url
        row.national_id_back_document_url = profile.national_id_back_document_url
        row.selfie_document_url = profile.selfie_document_url
        row.license_expires_at = profile.license_expires_at
        row.national_id_expires_at = profile.national_id_expires_at
        row.kyc_submitted_at = profile.kyc_submitted_at
        row.kyc_reviewed_at = profile.kyc_reviewed_at
        row.kyc_review_notes = profile.kyc_review_notes
        row.kyc_status = profile.kyc_status.value
        row.kyc_document_reviews = profile.kyc_document_reviews
        row.kyc_review_history = profile.kyc_review_history
        row.is_review_account = profile.is_review_account
        row.updated_at = datetime.now(UTC)
        await self._session.flush()
        return profile

    async def find_by_user_id(self, user_id: UUID) -> DriverProfile | None:
        result = await self._session.execute(
            select(orm.DriverProfileModel).where(orm.DriverProfileModel.user_id == user_id),
        )
        row = result.scalar_one_or_none()
        if row is None:
            return None
        return self._to_domain(row)

    async def find_by_id(self, profile_id: UUID) -> DriverProfile | None:
        row = await self._session.get(orm.DriverProfileModel, profile_id)
        if row is None:
            return None
        return self._to_domain(row)

    async def profile_ids_for_users(self, user_ids: list[UUID]) -> dict[UUID, UUID]:
        if not user_ids:
            return {}
        result = await self._session.execute(
            select(orm.DriverProfileModel.user_id, orm.DriverProfileModel.id).where(
                orm.DriverProfileModel.user_id.in_(user_ids),
            ),
        )
        return {user_id: profile_id for user_id, profile_id in result.all()}

    async def list_by_status(
        self,
        statuses: list[DriverStatus],
        *,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[DriverProfile], int]:
        status_values = [status.value for status in statuses]
        q = select(orm.DriverProfileModel).where(orm.DriverProfileModel.status.in_(status_values))
        count_q = select(func.count()).select_from(q.subquery())
        total = (await self._session.execute(count_q)).scalar() or 0

        q = (
            q.order_by(orm.DriverProfileModel.kyc_submitted_at.asc(), orm.DriverProfileModel.created_at.asc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        result = await self._session.execute(q)
        return [self._to_domain(row) for row in result.scalars().all()], int(total)

    async def list_by_kyc_status(
        self,
        statuses: list[str],
        *,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[DriverProfile], int]:
        q = select(orm.DriverProfileModel).where(orm.DriverProfileModel.kyc_status.in_(statuses))
        count_q = select(func.count()).select_from(q.subquery())
        total = (await self._session.execute(count_q)).scalar() or 0
        q = (
            q.order_by(orm.DriverProfileModel.kyc_submitted_at.asc(), orm.DriverProfileModel.created_at.asc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        result = await self._session.execute(q)
        return [self._to_domain(row) for row in result.scalars().all()], int(total)

    @staticmethod
    def _to_domain(row: orm.DriverProfileModel) -> DriverProfile:
        return DriverProfile(
            id=row.id,
            user_id=row.user_id,
            license_number=row.license_number,
            status=DriverStatus(row.status),
            kyc_status=KycStatus(row.kyc_status),
            kyc_document_reviews=row.kyc_document_reviews or {},
            kyc_review_history=row.kyc_review_history or [],
            is_review_account=row.is_review_account,
            rating_avg=row.rating_avg,
            rating_count=row.rating_count,
            license_verified_at=row.license_verified_at,
            legal_name=row.legal_name,
            birth_date=row.birth_date,
            residence_address=row.residence_address,
            license_document_file_id=row.license_document_file_id,
            license_back_document_file_id=row.license_back_document_file_id,
            national_id_document_file_id=row.national_id_document_file_id,
            national_id_back_document_file_id=row.national_id_back_document_file_id,
            selfie_document_file_id=row.selfie_document_file_id,
            profile_photo_file_id=row.profile_photo_file_id,
            license_document_url=row.license_document_url,
            license_back_document_url=row.license_back_document_url,
            national_id_document_url=row.national_id_document_url,
            national_id_back_document_url=row.national_id_back_document_url,
            selfie_document_url=row.selfie_document_url,
            license_expires_at=row.license_expires_at,
            national_id_expires_at=row.national_id_expires_at,
            kyc_submitted_at=row.kyc_submitted_at,
            kyc_reviewed_at=row.kyc_reviewed_at,
            kyc_review_notes=row.kyc_review_notes,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )


class SqlAlchemyVehicleRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def save(self, vehicle: Vehicle) -> Vehicle:
        row = await self._session.get(orm.VehicleModel, vehicle.id)
        if row is None:
            row = orm.VehicleModel(id=vehicle.id)
            self._session.add(row)
        row.driver_id = vehicle.driver_id
        row.plate_number = vehicle.plate_number
        row.make = vehicle.make
        row.model = vehicle.model
        row.color = vehicle.color
        row.registration_document_file_id = vehicle.registration_document_file_id
        row.insurance_document_file_id = vehicle.insurance_document_file_id
        row.technical_inspection_document_file_id = vehicle.technical_inspection_document_file_id
        row.transport_authorization_document_file_id = vehicle.transport_authorization_document_file_id
        row.vehicle_photo_file_id = vehicle.vehicle_photo_file_id
        row.vehicle_front_photo_file_id = vehicle.vehicle_front_photo_file_id
        row.vehicle_back_photo_file_id = vehicle.vehicle_back_photo_file_id
        row.vehicle_left_photo_file_id = vehicle.vehicle_left_photo_file_id
        row.vehicle_right_photo_file_id = vehicle.vehicle_right_photo_file_id
        row.vehicle_interior_photo_file_id = vehicle.vehicle_interior_photo_file_id
        row.vehicle_plate_photo_file_id = vehicle.vehicle_plate_photo_file_id
        row.registration_document_url = vehicle.registration_document_url
        row.insurance_document_url = vehicle.insurance_document_url
        row.technical_inspection_document_url = vehicle.technical_inspection_document_url
        row.transport_authorization_document_url = vehicle.transport_authorization_document_url
        row.vehicle_photo_url = vehicle.vehicle_photo_url
        row.vehicle_front_photo_url = vehicle.vehicle_front_photo_url
        row.vehicle_back_photo_url = vehicle.vehicle_back_photo_url
        row.vehicle_left_photo_url = vehicle.vehicle_left_photo_url
        row.vehicle_right_photo_url = vehicle.vehicle_right_photo_url
        row.vehicle_interior_photo_url = vehicle.vehicle_interior_photo_url
        row.vehicle_plate_photo_url = vehicle.vehicle_plate_photo_url
        row.verification_status = vehicle.verification_status.value
        row.verified_at = vehicle.verified_at
        row.reviewed_at = vehicle.reviewed_at
        row.review_notes = vehicle.review_notes
        row.document_reviews = vehicle.document_reviews
        row.review_history = vehicle.review_history
        row.owner_type = vehicle.owner_type
        row.partner_id = vehicle.partner_id
        row.category = vehicle.category.value
        row.comfort_level = vehicle.comfort_level.value
        row.active = vehicle.active
        await self._session.flush()
        return vehicle

    async def find_by_id(self, vehicle_id: UUID) -> Vehicle | None:
        row = await self._session.get(orm.VehicleModel, vehicle_id)
        if row is None:
            return None
        return self._vehicle_to_domain(row)

    async def find_active_for_driver(self, driver_id: UUID) -> Vehicle | None:
        result = await self._session.execute(
            select(orm.VehicleModel).where(
                orm.VehicleModel.driver_id == driver_id,
                orm.VehicleModel.active.is_(True),
            ).limit(1),
        )
        row = result.scalar_one_or_none()
        if row is None:
            return None
        return self._vehicle_to_domain(row)

    async def list_by_verification_status(
        self,
        statuses: list[str],
        *,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[Vehicle], int]:
        q = select(orm.VehicleModel).where(orm.VehicleModel.verification_status.in_(statuses))
        count_q = select(func.count()).select_from(q.subquery())
        total = (await self._session.execute(count_q)).scalar() or 0

        q = (
            q.order_by(orm.VehicleModel.reviewed_at.asc().nullsfirst(), orm.VehicleModel.created_at.asc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        result = await self._session.execute(q)
        return [self._vehicle_to_domain(row) for row in result.scalars().all()], int(total)

    @staticmethod
    def _vehicle_to_domain(row: orm.VehicleModel) -> Vehicle:
        return Vehicle(
            id=row.id,
            driver_id=row.driver_id,
            plate_number=row.plate_number,
            category=VehicleCategory(row.category),
            comfort_level=ComfortLevel(row.comfort_level),
            make=row.make,
            model=row.model,
            color=row.color,
            registration_document_file_id=row.registration_document_file_id,
            insurance_document_file_id=row.insurance_document_file_id,
            technical_inspection_document_file_id=row.technical_inspection_document_file_id,
            transport_authorization_document_file_id=row.transport_authorization_document_file_id,
            vehicle_photo_file_id=row.vehicle_photo_file_id,
            vehicle_front_photo_file_id=row.vehicle_front_photo_file_id,
            vehicle_back_photo_file_id=row.vehicle_back_photo_file_id,
            vehicle_left_photo_file_id=row.vehicle_left_photo_file_id,
            vehicle_right_photo_file_id=row.vehicle_right_photo_file_id,
            vehicle_interior_photo_file_id=row.vehicle_interior_photo_file_id,
            vehicle_plate_photo_file_id=row.vehicle_plate_photo_file_id,
            registration_document_url=row.registration_document_url,
            insurance_document_url=row.insurance_document_url,
            technical_inspection_document_url=row.technical_inspection_document_url,
            transport_authorization_document_url=row.transport_authorization_document_url,
            vehicle_photo_url=row.vehicle_photo_url,
            vehicle_front_photo_url=row.vehicle_front_photo_url,
            vehicle_back_photo_url=row.vehicle_back_photo_url,
            vehicle_left_photo_url=row.vehicle_left_photo_url,
            vehicle_right_photo_url=row.vehicle_right_photo_url,
            vehicle_interior_photo_url=row.vehicle_interior_photo_url,
            vehicle_plate_photo_url=row.vehicle_plate_photo_url,
            verification_status=VehicleVerificationStatus(row.verification_status),
            verified_at=row.verified_at,
            reviewed_at=row.reviewed_at,
            review_notes=row.review_notes,
            document_reviews=row.document_reviews or {},
            review_history=row.review_history or [],
            owner_type=row.owner_type,
            partner_id=row.partner_id,
            active=row.active,
            created_at=row.created_at,
        )


class SqlAlchemyPricingRuleRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def find_active(
        self,
        city: str,
        vehicle_category: VehicleCategory,
        as_of: datetime | None = None,
    ) -> PricingRule | None:
        now = as_of or datetime.now(UTC)
        result = await self._session.execute(
            select(orm.PricingRuleModel).where(
                orm.PricingRuleModel.city == city,
                orm.PricingRuleModel.vehicle_category == vehicle_category.value,
                orm.PricingRuleModel.active_from <= now,
                (orm.PricingRuleModel.active_to.is_(None) | (orm.PricingRuleModel.active_to >= now)),
            ).order_by(orm.PricingRuleModel.active_from.desc()).limit(1),
        )
        row = result.scalar_one_or_none()
        if row is None:
            return None
        return PricingRule(
            id=row.id,
            city=row.city,
            vehicle_category=VehicleCategory(row.vehicle_category),
            base_fare=row.base_fare,
            price_per_km=row.price_per_km,
            price_per_min=row.price_per_min,
            min_fare=row.min_fare,
            surge_multiplier=row.surge_multiplier,
            active_from=row.active_from,
            active_to=row.active_to,
            surge_mode=row.surge_mode,
        )

    async def list_active(self, as_of: datetime | None = None) -> list[PricingRule]:
        now = as_of or datetime.now(UTC)
        result = await self._session.execute(
            select(orm.PricingRuleModel).where(
                orm.PricingRuleModel.active_from <= now,
                (orm.PricingRuleModel.active_to.is_(None) | (orm.PricingRuleModel.active_to >= now)),
            ).order_by(orm.PricingRuleModel.city, orm.PricingRuleModel.vehicle_category,
                       orm.PricingRuleModel.active_from.desc()),
        )
        latest: dict[tuple[str, str], orm.PricingRuleModel] = {}
        for row in result.scalars():
            latest.setdefault((row.city, row.vehicle_category), row)  # newest first: the one find_active picks
        return [
            PricingRule(
                id=row.id,
                city=row.city,
                vehicle_category=VehicleCategory(row.vehicle_category),
                base_fare=row.base_fare,
                price_per_km=row.price_per_km,
                price_per_min=row.price_per_min,
                min_fare=row.min_fare,
                surge_multiplier=row.surge_multiplier,
                active_from=row.active_from,
                active_to=row.active_to,
                surge_mode=row.surge_mode,
            )
            for row in latest.values()
        ]

    async def update_surge(self, rule_id: UUID, surge_multiplier: Decimal, mode: str | None = None) -> None:
        values: dict = {"surge_multiplier": surge_multiplier}
        if mode is not None:
            values["surge_mode"] = mode
        await self._session.execute(
            update(orm.PricingRuleModel).where(orm.PricingRuleModel.id == rule_id).values(**values),
        )

    async def create(self, rule: PricingRule) -> PricingRule:
        """Insert a rule (ticket 483: the admin PUT creates the first one for a city / category)."""
        self._session.add(
            orm.PricingRuleModel(
                id=rule.id,
                city=rule.city,
                vehicle_category=rule.vehicle_category.value,
                base_fare=rule.base_fare,
                price_per_km=rule.price_per_km,
                price_per_min=rule.price_per_min,
                min_fare=rule.min_fare,
                surge_multiplier=rule.surge_multiplier,
                surge_mode=rule.surge_mode,
                active_from=rule.active_from or datetime.now(UTC),
                active_to=rule.active_to,
            ),
        )
        await self._session.flush()
        return rule


class SqlAlchemyEmergencyContactRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def find_by_user_id(self, user_id: UUID) -> EmergencyContact | None:
        result = await self._session.execute(
            select(orm.EmergencyContactModel).where(orm.EmergencyContactModel.user_id == user_id),
        )
        row = result.scalar_one_or_none()
        if row is None:
            return None
        return self._to_domain(row)

    async def save(self, contact: EmergencyContact) -> EmergencyContact:
        row = await self._session.get(orm.EmergencyContactModel, contact.id)
        if row is None:
            existing = await self._session.execute(
                select(orm.EmergencyContactModel).where(orm.EmergencyContactModel.user_id == contact.user_id),
            )
            row = existing.scalar_one_or_none()
        if row is None:
            row = orm.EmergencyContactModel(id=contact.id, user_id=contact.user_id)
            self._session.add(row)
        row.contact_name = contact.contact_name
        row.phone = contact.phone
        row.email = contact.email
        row.relationship = contact.relationship
        row.updated_at = datetime.now(UTC)
        await self._session.flush()
        contact.id = row.id
        contact.created_at = row.created_at
        contact.updated_at = row.updated_at
        return contact

    async def delete_for_user(self, user_id: UUID) -> bool:
        result = await self._session.execute(
            select(orm.EmergencyContactModel).where(orm.EmergencyContactModel.user_id == user_id),
        )
        row = result.scalar_one_or_none()
        if row is None:
            return False
        await self._session.delete(row)
        await self._session.flush()
        return True

    @staticmethod
    def _to_domain(row: orm.EmergencyContactModel) -> EmergencyContact:
        return EmergencyContact(
            id=row.id,
            user_id=row.user_id,
            contact_name=row.contact_name,
            phone=row.phone,
            email=row.email,
            relationship=row.relationship,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )
