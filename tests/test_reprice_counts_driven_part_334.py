"""Price after a stop or a destination change counts what is already driven (ticket 334)."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app_base.modules.ride.application.services import RideService, _distance_meters
from app_base.modules.ride.domain.entities import RideRoutePoint, RideStatus, RideStop
from app_base.shared_kernel.types import GeoPoint
from tests.test_ride_authorization_service import PASSENGER_ID, FakeDriverRepo, matched_ride
from tests.test_stops_history import Legs, NoRules, StopsRepo

pytestmark = pytest.mark.unit

NEW_DROPOFF = GeoPoint(lat=5.40, lng=-3.95)
START = GeoPoint(lat=5.3600, lng=-4.0080)
HERE = GeoPoint(lat=5.3825, lng=-4.0080)  # about 2.5 km north of START
DRIVEN_KM = _distance_meters(START, HERE) / 1000


class TraceRepo(StopsRepo):
    def __init__(self, ride, points):
        super().__init__(ride)
        self.points = points

    async def list_route_points(self, ride_id):
        return self.points


def make(*, trace=True, started_ago=600):
    ride = matched_ride()
    ride.status = RideStatus.IN_PROGRESS
    ride.estimated_fare = Decimal("2500")
    ride.pickup_location = START
    ride.dropoff_location = GeoPoint(lat=5.32, lng=-4.03)
    ride.started_at = datetime.now(UTC) - timedelta(seconds=started_ago)
    points = [
        RideRoutePoint(ride_id=ride.id, location=START, recorded_at=ride.started_at + timedelta(seconds=5)),
        RideRoutePoint(
            ride_id=ride.id, location=HERE, recorded_at=ride.started_at + timedelta(seconds=started_ago - 5),
        ),
    ] if trace else []
    repo = TraceRepo(ride, points)
    service = RideService(ride_repo=repo, routing=Legs(), pricing_rules=NoRules(), driver_repo=FakeDriverRepo())
    return service, repo, ride


async def change(service, ride):
    await service.change_destination(
        ride.id, actor_user_id=PASSENGER_ID, actor_role="user", dropoff=NEW_DROPOFF, dropoff_address=None,
    )


async def test_destination_change_adds_the_driven_part_to_the_remaining_leg() -> None:
    service, _, ride = make()

    await change(service, ride)

    # one remaining leg: last known position -> new destination (3 km, 300 s in the fake)
    assert service.routing.calls == [(HERE, NEW_DROPOFF)]
    assert float(ride.distance_km) == pytest.approx(DRIVEN_KM + 3, abs=0.01)
    assert 890 <= ride.duration_seconds <= 910  # 600 s driven + 300 s to go


async def test_added_stop_is_priced_between_the_position_and_the_destination() -> None:
    service, _, ride = make()

    await service.add_stop(ride.id, actor_user_id=PASSENGER_ID, actor_role="user", latitude=5.39, longitude=-4.0)

    assert [call[0] for call in service.routing.calls] == [HERE, GeoPoint(lat=5.39, lng=-4.0)]
    assert float(ride.distance_km) == pytest.approx(DRIVEN_KM + 6, abs=0.01)


async def test_a_stop_already_passed_is_not_driven_to_again() -> None:
    service, repo, ride = make()
    repo.stops.append(RideStop(
        id=ride.id, ride_id=ride.id, sequence=0, latitude=HERE.lat, longitude=HERE.lng,
        created_at=ride.started_at,  # added before the driver got there
    ))

    await change(service, ride)

    assert service.routing.calls == [(HERE, NEW_DROPOFF)]  # no leg to the stop already reached


async def test_a_stop_not_reached_yet_stays_on_the_route() -> None:
    service, repo, ride = make()
    far = GeoPoint(lat=5.45, lng=-4.0)
    repo.stops.append(RideStop(
        id=ride.id, ride_id=ride.id, sequence=0, latitude=far.lat, longitude=far.lng, created_at=ride.started_at,
    ))

    await change(service, ride)

    assert service.routing.calls == [(HERE, far), (far, NEW_DROPOFF)]


async def test_paid_waiting_time_is_not_counted_twice() -> None:
    service, _, ride = make(started_ago=900)
    ride.waiting_duration_seconds = 300

    await change(service, ride)

    assert 890 <= ride.duration_seconds <= 910  # 900 - 300 driven + 300 to go


async def test_without_a_gps_trace_the_whole_route_is_priced_from_the_pickup() -> None:
    service, _, ride = make(trace=False)

    await change(service, ride)

    assert service.routing.calls == [(START, NEW_DROPOFF)]
    assert ride.distance_km == Decimal("3.0")


async def test_before_the_trip_starts_nothing_is_counted_as_driven() -> None:
    service, _, ride = make()
    ride.status = RideStatus.DRIVER_EN_ROUTE
    ride.started_at = None

    await change(service, ride)

    assert service.routing.calls == [(START, NEW_DROPOFF)]
