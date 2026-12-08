"""Commission outside toll and parking (ticket 315) and destination change (ticket 316)."""

from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app_base.core.errors import ApiError
from app_base.modules.ride.application.services import RideService, _settle_fare
from app_base.modules.ride.domain.entities import DriverProfile, Ride, RideStatus, RideSupplement
from app_base.shared_kernel.types import GeoPoint
from tests.test_ride_supplements_service import FakeDriverRepo, FakeRideRepo

PICKUP = GeoPoint(lat=5.36, lng=-4.008)
OLD_DROPOFF = GeoPoint(lat=5.32, lng=-4.03)
NEW_DROPOFF = GeoPoint(lat=5.40, lng=-3.95)


class Repo(FakeRideRepo):
    async def list_stops(self, ride_id):
        return []


class Drivers(FakeDriverRepo):
    async def find_by_id(self, profile_id):
        return self.profile if self.profile.id == profile_id else None


class Routing:
    async def estimate(self, origin, destination, profile="palh_vtc"):
        return SimpleNamespace(distance_km=20.0, duration_seconds=1800)


class Rules:
    async def find_active(self, city, vehicle_category):
        return None


def make(status=RideStatus.IN_PROGRESS):
    driver_user_id, driver_id = uuid4(), uuid4()
    ride = Ride(
        id=uuid4(),
        passenger_user_id=uuid4(),
        driver_id=driver_id,
        status=status,
        pickup_location=PICKUP,
        dropoff_location=OLD_DROPOFF,
        estimated_fare=Decimal("2500"),
    )
    repo = Repo(ride)
    service = RideService(
        ride_repo=repo,
        routing=Routing(),
        pricing_rules=Rules(),
        driver_repo=Drivers(DriverProfile(id=driver_id, user_id=driver_user_id, license_number="T")),
    )
    return service, repo, ride


def accepted(ride, reason, amount):
    return RideSupplement(
        id=uuid4(), ride_id=ride.id, amount=Decimal(amount), reason=reason, status="accepted",
    )


async def accept(service, repo, ride, reason, amount):
    supplement = accepted(ride, reason, amount)
    supplement.status = "pending"
    await repo.add_supplement(supplement)
    await service.decide_supplement(
        ride.id, supplement.id, actor_user_id=ride.passenger_user_id, actor_role="user", decision="accepted",
    )


def test_commission_is_not_taken_on_toll_and_parking() -> None:
    ride = Ride(id=uuid4(), passenger_user_id=uuid4(), commission_rate=Decimal("0.18"))

    _settle_fare(ride, Decimal("3000"), commission_free=Decimal("700"))

    assert ride.final_fare == Decimal("3000")
    assert ride.platform_commission == Decimal("414")  # 18 % of 2300
    assert ride.driver_payout_estimate == Decimal("2586")


def test_commission_free_amount_never_makes_a_negative_commission() -> None:
    ride = Ride(id=uuid4(), passenger_user_id=uuid4(), commission_rate=Decimal("0.18"))

    _settle_fare(ride, Decimal("500"), commission_free=Decimal("900"))

    assert ride.platform_commission == Decimal("0")
    assert ride.driver_payout_estimate == Decimal("500")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reason", "amount", "commission", "payout"),
    [
        ("toll", "500", "450", "2550"),  # 18 % of 2500; the toll goes to the driver whole
        ("parking", "200", "450", "2250"),
        ("baggage_standard", "500", "540", "2460"),  # 18 % of 3000
        ("other", "300", "504", "2296"),
    ],
)
async def test_driver_net_gain_follows_an_accepted_supplement_at_once(reason, amount, commission, payout) -> None:
    service, repo, ride = make()

    await accept(service, repo, ride, reason, amount)

    assert repo.ride.platform_commission == Decimal(commission)
    assert repo.ride.driver_payout_estimate == Decimal(payout)
    assert repo.ride.final_fare is None  # the fare itself is only fixed when the ride ends


@pytest.mark.asyncio
async def test_commission_free_total_counts_only_accepted_toll_and_parking() -> None:
    service, repo, ride = make()
    await accept(service, repo, ride, "toll", "500")
    await accept(service, repo, ride, "baggage_large", "1000")
    pending = accepted(ride, "parking", "200")
    pending.status = "pending"
    await repo.add_supplement(pending)

    assert await service._commission_free_supplements_total(ride) == Decimal("500")


@pytest.mark.asyncio
async def test_passenger_changes_the_destination_and_the_price_follows() -> None:
    service, repo, ride = make(RideStatus.DRIVER_EN_ROUTE)

    detail = await service.change_destination(
        ride.id, actor_user_id=ride.passenger_user_id, actor_role="user",
        dropoff=NEW_DROPOFF, dropoff_address="Marcory",
    )

    assert detail["dropoff"] == {"lat": NEW_DROPOFF.lat, "lng": NEW_DROPOFF.lng, "address": "Marcory"}
    assert repo.ride.dropoff_location == NEW_DROPOFF
    assert repo.ride.estimated_fare != Decimal("2500")
    assert detail["estimated_fare"] == int(repo.ride.estimated_fare)
    assert detail["distance_km"] == 20.0
    assert repo.ride.platform_commission + repo.ride.driver_payout_estimate == repo.ride.estimated_fare


@pytest.mark.asyncio
async def test_destination_change_keeps_an_accepted_toll_outside_the_commission() -> None:
    service, repo, ride = make()
    await accept(service, repo, ride, "toll", "500")

    await service.change_destination(
        ride.id, actor_user_id=ride.passenger_user_id, actor_role="user", dropoff=NEW_DROPOFF, dropoff_address=None,
    )

    gross = repo.ride.estimated_fare + Decimal("500")
    assert repo.ride.driver_payout_estimate == gross - repo.ride.platform_commission
    expected = (repo.ride.estimated_fare * Decimal("0.18")).quantize(Decimal("1"), "ROUND_HALF_UP")
    assert repo.ride.platform_commission == expected


@pytest.mark.asyncio
async def test_only_the_passenger_or_an_admin_changes_the_destination() -> None:
    service, _, ride = make()

    with pytest.raises(ApiError) as other:
        await service.change_destination(
            ride.id, actor_user_id=uuid4(), actor_role="user", dropoff=NEW_DROPOFF, dropoff_address=None,
        )
    with pytest.raises(ApiError) as driver:
        await service.change_destination(
            ride.id, actor_user_id=ride.driver_id, actor_role="driver", dropoff=NEW_DROPOFF, dropoff_address=None,
        )
    admin = await service.change_destination(
        ride.id, actor_user_id=uuid4(), actor_role="admin", dropoff=NEW_DROPOFF, dropoff_address=None,
    )

    assert other.value.status_code == driver.value.status_code == 403
    assert admin["id"] == str(ride.id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status", [RideStatus.COMPLETED, RideStatus.CANCELLED_BY_PASSENGER, RideStatus.NO_DRIVER_FOUND],
)
async def test_destination_cannot_change_once_the_ride_is_over(status) -> None:
    service, repo, ride = make(status)

    with pytest.raises(ApiError) as error:
        await service.change_destination(
            ride.id, actor_user_id=ride.passenger_user_id, actor_role="user", dropoff=NEW_DROPOFF, dropoff_address=None,
        )

    assert error.value.status_code == 409
    assert error.value.code == "RIDE_NOT_ACTIVE"
    assert repo.ride.dropoff_location == OLD_DROPOFF


async def test_route_changes_the_destination_end_to_end(client, passenger, driver) -> None:
    from tests.test_ride_flow import matched_ride

    ride_id = await matched_ride(client, passenger, driver)
    before = (await client.get(f"/v1/rides/{ride_id}", headers=passenger)).json()

    response = await client.patch(
        f"/v1/rides/{ride_id}/destination",
        json={"dropoff": {"lat": 5.30, "lng": -3.99, "address": "Port-Bouet"}},
        headers=passenger,
    )

    assert response.status_code == 200, response.text
    assert response.json()["dropoff"] == {"lat": 5.30, "lng": -3.99, "address": "Port-Bouet"}
    seen_by_driver = (await client.get(f"/v1/rides/{ride_id}", headers=driver)).json()
    assert seen_by_driver["dropoff"]["address"] == "Port-Bouet"
    assert seen_by_driver["pickup"] == before["pickup"]

    refused = await client.patch(
        f"/v1/rides/{ride_id}/destination", json={"dropoff": {"lat": 5.30, "lng": -3.99}}, headers=driver,
    )
    assert refused.status_code == 403
