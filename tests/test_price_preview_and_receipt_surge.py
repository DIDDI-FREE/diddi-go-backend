"""Price preview before a stop or a destination change, and the surge amount in the ride detail (2026-12-17)."""

from decimal import Decimal
from uuid import uuid4

import pytest

from app_base.core.errors import ApiError
from app_base.modules.ride.application.services import _ride_surge_amount
from app_base.modules.ride.domain.entities import RideStatus
from app_base.shared_kernel.types import GeoPoint
from tests.test_reprice_counts_driven_part_334 import HERE, NEW_DROPOFF, make
from tests.test_ride_authorization_service import PASSENGER_ID

pytestmark = pytest.mark.unit


async def test_stop_preview_gives_the_new_price_and_saves_nothing() -> None:
    service, repo, ride = make()
    before = (ride.estimated_fare, ride.distance_km, len(repo.stops))

    preview = await service.preview_stop_price(
        ride.id, actor_user_id=PASSENGER_ID, actor_role="user", latitude=5.39, longitude=-4.0,
    )

    # same route as a real add: last position -> new stop -> destination
    assert [call[0] for call in service.routing.calls] == [HERE, GeoPoint(lat=5.39, lng=-4.0)]
    assert preview["current_fare"] == 2500
    assert preview["difference"] == preview["new_fare"] - 2500
    assert preview["currency"] == ride.currency
    assert (ride.estimated_fare, ride.distance_km, len(repo.stops)) == before  # nothing changed


async def test_stop_preview_matches_the_price_of_the_real_add() -> None:
    service, _, ride = make()
    preview = await service.preview_stop_price(
        ride.id, actor_user_id=PASSENGER_ID, actor_role="user", latitude=5.39, longitude=-4.0,
    )

    await service.add_stop(ride.id, actor_user_id=PASSENGER_ID, actor_role="user", latitude=5.39, longitude=-4.0)

    assert int(ride.estimated_fare) == preview["new_fare"]


async def test_destination_preview_matches_the_real_change_and_saves_nothing() -> None:
    service, _, ride = make()
    old_dropoff = ride.dropoff_location
    preview = await service.preview_destination_price(
        ride.id, actor_user_id=PASSENGER_ID, actor_role="user", dropoff=NEW_DROPOFF,
    )
    assert ride.dropoff_location == old_dropoff and ride.estimated_fare == Decimal("2500")

    await service.change_destination(
        ride.id, actor_user_id=PASSENGER_ID, actor_role="user", dropoff=NEW_DROPOFF, dropoff_address=None,
    )

    assert int(ride.estimated_fare) == preview["new_fare"]


async def test_only_the_passenger_may_preview() -> None:
    service, _, ride = make()

    with pytest.raises(ApiError) as exc:
        await service.preview_stop_price(
            ride.id, actor_user_id=uuid4(), actor_role="user", latitude=5.39, longitude=-4.0,
        )

    assert exc.value.status_code == 403


async def test_no_stop_preview_outside_the_trip() -> None:
    service, _, ride = make()
    ride.status = RideStatus.COMPLETED

    with pytest.raises(ApiError) as exc:
        await service.preview_stop_price(
            ride.id, actor_user_id=PASSENGER_ID, actor_role="user", latitude=5.39, longitude=-4.0,
        )

    assert exc.value.code == "RIDE_NOT_ACTIVE"


@pytest.mark.parametrize(
    ("fare", "multiplier", "minimum", "expected"),
    [
        (Decimal("3000"), Decimal("1.5"), Decimal("1000"), 1000),  # 3000 - 3000/1.5
        (Decimal("3000"), Decimal("1"), Decimal("1000"), 0),  # no surge
        (Decimal("1000"), Decimal("1.5"), Decimal("1000"), 0),  # the minimum fare decided the price
        (Decimal("2500"), Decimal("1.2"), None, 417),  # no pricing policy: no minimum check
        (None, Decimal("1.5"), None, 0),
    ],
)
def test_surge_amount_of_a_ride_follows_the_quote_rule(fare, multiplier, minimum, expected) -> None:
    _, _, ride = make()
    ride.estimated_fare, ride.surge_multiplier = fare, multiplier

    assert _ride_surge_amount(ride, minimum) == expected
