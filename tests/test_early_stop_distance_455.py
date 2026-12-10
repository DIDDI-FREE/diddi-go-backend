"""Ticket 455: after an early stop the ride shows the distance and time driven."""

from decimal import Decimal
from uuid import uuid4

from app_base.modules.ride.application.services import _ride_detail_payload
from app_base.modules.ride.domain.entities import ComfortLevel, Ride, RideStatus, VehicleCategory


def _ride(**changes) -> Ride:
    values = dict(
        id=uuid4(),
        passenger_user_id=uuid4(),
        status=RideStatus.COMPLETED,
        vehicle_category=VehicleCategory.STANDARD,
        comfort_level=ComfortLevel.STANDARD,
        distance_km=Decimal("2.02"),
        duration_seconds=600,
        actual_distance_km=Decimal("1.164"),
        actual_duration_seconds=240,
    )
    values.update(changes)
    return Ride(**values)


def _shown(ride: Ride) -> dict:
    return _ride_detail_payload(ride, driver=None, viewer_role="passenger")


def test_early_stop_shows_the_distance_and_time_driven() -> None:
    payload = _shown(_ride(completion_reason="early_stop"))
    assert payload["distance_km"] == 1.164
    assert payload["duration_seconds"] == 240


def test_early_stop_without_a_measure_keeps_the_planned_distance() -> None:
    payload = _shown(_ride(completion_reason="early_stop", actual_distance_km=None, actual_duration_seconds=None))
    assert payload["distance_km"] == 2.02
    assert payload["duration_seconds"] == 600


def test_a_ride_that_reached_its_destination_keeps_the_planned_distance() -> None:
    payload = _shown(_ride(completion_reason="destination_reached"))
    assert payload["distance_km"] == 2.02
    assert payload["duration_seconds"] == 600
