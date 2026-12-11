"""Ticket 531: a driver gets back the offers he can still answer, after a reconnect."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import httpx
from fastapi import FastAPI

from app_base.core.auth_deps import get_current_active_user, require_business_driver
from app_base.core.deps import get_offer_store, ride_repo
from app_base.core.redis import create_redis_pool
from app_base.core.settings import settings
from app_base.modules.ride.domain.entities import Ride, RideStatus
from app_base.modules.ride.infra.offer_store import OFFER_KEY_PREFIX, TRIED_KEY_PREFIX, RedisOfferStore
from app_base.modules.ride.presentation import driver_router
from app_base.shared_kernel.types import GeoPoint

DRIVER, OTHER_DRIVER = uuid4(), uuid4()


async def _store():
    redis = create_redis_pool(settings.redis_url)
    return redis, RedisOfferStore(redis=redis)


def _ride(status: RideStatus = RideStatus.REQUESTED, driver_id=None) -> Ride:
    return Ride(
        id=uuid4(), passenger_user_id=uuid4(), status=status, driver_id=driver_id,
        pickup_location=GeoPoint(lat=5.35, lng=-4.0), dropoff_location=GeoPoint(lat=5.36, lng=-3.99),
        pickup_address="Plateau", dropoff_address="Cocody", requested_at=datetime.now(UTC),
    )


async def test_the_store_returns_only_the_offers_of_this_driver_with_the_time_left() -> None:
    redis, store = await _store()
    mine, others = uuid4(), uuid4()
    try:
        await store.open_offers(mine, [DRIVER, OTHER_DRIVER])
        await store.open_offers(others, [OTHER_DRIVER])  # tried-set of `mine` also exists: must be ignored

        found = await store.offers_for_driver(DRIVER)

        assert [ride_id for ride_id, _ in found] == [mine]
        assert 1 <= found[0][1] <= 15
    finally:
        await redis.aclose()


async def test_a_declined_or_closed_offer_is_not_returned() -> None:
    redis, store = await _store()
    declined, closed = uuid4(), uuid4()
    try:
        await store.open_offers(declined, [DRIVER, OTHER_DRIVER])
        await store.open_offers(closed, [DRIVER])
        await store.decline_offer(declined, DRIVER)
        await store.close_offer(closed)

        assert await store.offers_for_driver(DRIVER) == []
    finally:
        await redis.aclose()


async def test_an_expired_offer_is_gone() -> None:
    redis, store = await _store()
    ride_id = uuid4()
    try:
        await store.open_offers(ride_id, [DRIVER])
        await redis.pexpire(f"{OFFER_KEY_PREFIX}{ride_id}", 1)
        await redis.delete(f"{OFFER_KEY_PREFIX}{ride_id}")  # what the TTL does

        assert await store.offers_for_driver(DRIVER) == []
        assert await redis.exists(f"{TRIED_KEY_PREFIX}{ride_id}")  # the tried-set stays, and is not an offer
    finally:
        await redis.aclose()


class FakeRides:
    def __init__(self, *rides: Ride) -> None:
        self.rides = {ride.id: ride for ride in rides}

    async def find_by_id(self, ride_id):
        return self.rides.get(ride_id)


async def _get(rides: FakeRides, store: RedisOfferStore):
    app = FastAPI()
    app.include_router(driver_router.router)
    app.dependency_overrides[get_offer_store] = lambda: store
    app.dependency_overrides[ride_repo] = lambda: rides
    app.dependency_overrides[get_current_active_user] = lambda: SimpleNamespace(id=DRIVER)
    app.dependency_overrides[require_business_driver] = lambda: SimpleNamespace(id=uuid4())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.get("/drivers/me/offers")


async def test_the_route_returns_the_same_content_as_the_new_request_event() -> None:
    redis, store = await _store()
    ride = _ride()
    try:
        await store.open_offers(ride.id, [DRIVER])

        response = await _get(FakeRides(ride), store)

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["total_items"] == 1
        offer = body["data"][0]
        assert offer["ride_id"] == str(ride.id)
        assert offer["pickup"] == {"lat": 5.35, "lng": -4.0, "address": "Plateau"}
        assert (offer["dropoff_address"], offer["vehicle_category"], offer["payment_method"]) == (
            "Cocody", "standard", "cash",
        )
        assert 1 <= offer["expires_in_seconds"] <= 15
    finally:
        await redis.aclose()


async def test_the_route_skips_a_ride_that_is_no_longer_waiting_for_a_driver() -> None:
    redis, store = await _store()
    taken, cancelled = _ride(RideStatus.MATCHED, driver_id=uuid4()), _ride(RideStatus.CANCELLED_BY_PASSENGER)
    try:
        for ride in (taken, cancelled):
            await store.open_offers(ride.id, [DRIVER])

        response = await _get(FakeRides(taken, cancelled), store)

        assert response.json() == {"data": [], "total_items": 0}
    finally:
        await redis.aclose()


async def test_the_route_answers_an_empty_list_when_there_is_no_offer() -> None:
    redis, store = await _store()
    try:
        response = await _get(FakeRides(), store)

        assert response.json() == {"data": [], "total_items": 0}
    finally:
        await redis.aclose()
