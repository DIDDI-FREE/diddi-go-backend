"""The ride detail gives the passenger the driver's recent position (fallback when the WebSocket is down)."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest

from app_base.core.redis import create_redis_pool
from app_base.core.settings import settings
from app_base.modules.ride.application.services import RideService
from app_base.modules.ride.domain.entities import Ride, RideStatus
from app_base.modules.ride.infra.driver_location import LAST_AT_KEY_PREFIX, RedisDriverLocationService
from app_base.shared_kernel.types import GeoPoint

DRIVER_PROFILE, DRIVER_USER, PASSENGER = uuid4(), uuid4(), uuid4()
HERE = GeoPoint(lat=5.3201, lng=-4.0199)


async def test_live_position_is_dated_and_disappears_when_the_driver_stops_pushing() -> None:
    redis = create_redis_pool(settings.redis_url)
    locations = RedisDriverLocationService(redis=redis)
    try:
        before = datetime.now(UTC)
        await locations.update_position(DRIVER_USER, HERE)

        live = await locations.live_position(DRIVER_USER)

        assert live is not None
        position, received_at = live
        assert (round(position.lat, 4), round(position.lng, 4)) == (5.3201, -4.0199)
        assert before <= received_at <= datetime.now(UTC)

        await redis.delete(f"{LAST_AT_KEY_PREFIX}{DRIVER_USER}")  # what the TTL does after 30 s
        assert await locations.live_position(DRIVER_USER) is None
    finally:
        await redis.aclose()


class FakeRides:
    async def driver_user_id(self, driver_profile_id):
        return DRIVER_USER if driver_profile_id == DRIVER_PROFILE else None


class FakeLocations:
    def __init__(self, live=(HERE, datetime(2026, 12, 16, 10, 0, 5, tzinfo=UTC)), error: Exception | None = None):
        self.live, self.error = live, error

    async def live_position(self, user_id):
        if self.error:
            raise self.error
        return self.live if user_id == DRIVER_USER else None


def _service(locations) -> RideService:
    return RideService(ride_repo=FakeRides(), routing=None, pricing_rules=None, driver_locations=locations)


def _ride(status: RideStatus, driver=DRIVER_PROFILE) -> Ride:
    return Ride(id=uuid4(), passenger_user_id=PASSENGER, status=status, driver_id=driver,
                requested_at=datetime.now(UTC))


@pytest.mark.unit
@pytest.mark.parametrize("viewer", ["passenger", "admin"])
@pytest.mark.parametrize(
    "status", [RideStatus.MATCHED, RideStatus.DRIVER_EN_ROUTE, RideStatus.ARRIVED, RideStatus.IN_PROGRESS,
               RideStatus.WAITING],
)
async def test_the_passenger_sees_where_the_driver_is_while_the_ride_is_live(viewer, status) -> None:
    payload = await _service(FakeLocations())._driver_location_payload(_ride(status), viewer_role=viewer)

    assert payload == {"lat": 5.3201, "lng": -4.0199, "at": "2026-12-16T10:00:05Z"}


@pytest.mark.unit
@pytest.mark.parametrize(
    ("ride", "viewer"),
    [
        (_ride(RideStatus.IN_PROGRESS), "driver"),  # the driver knows where he is
        (_ride(RideStatus.COMPLETED), "passenger"),  # not after the trip
        (_ride(RideStatus.CANCELLED_BY_PASSENGER), "passenger"),
        (_ride(RideStatus.REQUESTED, driver=None), "passenger"),  # no driver yet
    ],
)
async def test_no_position_outside_a_live_ride_or_for_the_driver(ride, viewer) -> None:
    assert await _service(FakeLocations())._driver_location_payload(ride, viewer_role=viewer) is None


@pytest.mark.unit
async def test_no_recent_position_gives_none() -> None:
    payload = await _service(FakeLocations(live=None))._driver_location_payload(
        _ride(RideStatus.IN_PROGRESS), viewer_role="passenger",
    )

    assert payload is None


@pytest.mark.unit
async def test_redis_down_never_breaks_the_ride_detail() -> None:
    service = _service(FakeLocations(error=ConnectionError("redis down")))

    assert await service._driver_location_payload(_ride(RideStatus.IN_PROGRESS), viewer_role="passenger") is None


@pytest.mark.unit
async def test_without_the_location_service_there_is_no_position() -> None:
    assert await _service(None)._driver_location_payload(_ride(RideStatus.IN_PROGRESS), viewer_role="passenger") is None
