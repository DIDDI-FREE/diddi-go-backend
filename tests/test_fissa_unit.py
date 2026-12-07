"""FISSA entry point (ticket 281): checks that need no Postgres and no Redis."""

from __future__ import annotations

import hashlib
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import FastAPI

from app_base.core.deps import fissa_estimate_service
from app_base.core.errors import ApiError, api_error_handler
from app_base.core.redis import get_redis
from app_base.core.settings import settings
from app_base.modules.ride.application.fissa_estimate import (
    FissaEstimateService,
    SharedRouteEstimates,
    in_abidjan,
)
from app_base.modules.ride.presentation.fissa_router import router
from app_base.shared_kernel.types import GeoPoint

pytestmark = pytest.mark.unit

TOKEN = "unit-fissa-token-not-a-secret"
BEARER = {"Authorization": f"Bearer {TOKEN}"}
QUERY = {"from_lat": 5.3599, "from_lng": -4.0083, "to_lat": 5.3167, "to_lng": -4.0333, "category": "vtc"}
PICKUP = GeoPoint(lat=5.3599, lng=-4.0083)
DROPOFF = GeoPoint(lat=5.3167, lng=-4.0333)

FARES = {"standard": 3000, "comfort": 3450, "premium": 3900}


class FakePricing:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def estimate_pricing(self, pickup, dropoff, vehicle_category, comfort_level="standard") -> dict:
        self.calls.append(f"{vehicle_category}/{comfort_level}")
        return {"estimated_fare": FARES[comfort_level], "distance_km": 11.876, "duration_seconds": 983}


class FakeNearby:
    def __init__(self, *, free_for: set[str], fail: bool = False) -> None:
        self.free_for = free_for
        self.fail = fail

    async def search(self, *, comfort_level, **_kwargs) -> dict:
        if self.fail:
            raise RuntimeError("boom")
        if comfort_level.value in self.free_for:
            return {"drivers": [{"position": {"lat": 5.361, "lng": -4.009}}]}
        return {"drivers": []}


class FakeRouting:
    def __init__(self, seconds: int = 240, *, fail: bool = False) -> None:
        self.seconds = seconds
        self.fail = fail
        self.calls = 0

    async def estimate(self, origin, destination, profile):
        self.calls += 1
        if self.fail:
            raise RuntimeError("diddimap down")
        return SimpleNamespace(distance_km=1.0, duration_seconds=self.seconds)


def make_service(nearby=None, routing=None, pricing=None) -> FissaEstimateService:
    return FissaEstimateService(
        pricing=pricing or FakePricing(),
        nearby=nearby or FakeNearby(free_for={"standard", "comfort"}),
        routing=routing or FakeRouting(),
        ttl_seconds=900,
        nearby_radius_km=5.0,
    )


# --- service ----------------------------------------------------------------

async def test_three_ranges_in_order_with_whole_franc_prices() -> None:
    pricing = FakePricing()
    offers = await make_service(pricing=pricing).estimate(pickup=PICKUP, dropoff=DROPOFF, category="vtc")
    assert [o["name"] for o in offers] == ["DiddiGo Standard", "DiddiGo Confort", "DiddiGo Premium"]
    assert [o["price"] for o in offers] == [3000, 3450, 3900]
    assert pricing.calls == ["standard/standard", "standard/comfort", "standard/premium"]
    first = offers[0]
    assert first["price_kind"] == "estimate" and first["category"] == "vtc"
    assert first["duration_min"] == 17 and first["distance_km"] == 11.88 and first["ttl_seconds"] == 900
    assert all("price_with_toll" not in o for o in offers)


async def test_availability_and_eta_follow_the_nearest_vehicle() -> None:
    offers = await make_service(routing=FakeRouting(seconds=240)).estimate(
        pickup=PICKUP, dropoff=DROPOFF, category="vtc",
    )
    standard, comfort, premium = offers
    assert (standard["available"], standard["eta_seconds"]) == (True, 240)
    assert (comfort["available"], comfort["eta_seconds"]) == (True, 240)
    assert (premium["available"], premium["eta_seconds"]) == (False, None)


async def test_eta_route_asked_once_for_the_same_vehicle() -> None:
    routing = FakeRouting()
    await make_service(routing=routing).estimate(pickup=PICKUP, dropoff=DROPOFF, category="vtc")
    assert routing.calls == 1  # standard and comfort see the same nearest position


async def test_unknown_eta_is_null_but_the_range_stays_available() -> None:
    offers = await make_service(routing=FakeRouting(fail=True)).estimate(
        pickup=PICKUP, dropoff=DROPOFF, category="vtc",
    )
    assert offers[0]["available"] is True and offers[0]["eta_seconds"] is None


async def test_availability_failure_never_blocks_the_price() -> None:
    offers = await make_service(nearby=FakeNearby(free_for=set(), fail=True)).estimate(
        pickup=PICKUP, dropoff=DROPOFF, category="vtc",
    )
    assert [o["price"] for o in offers] == [3000, 3450, 3900]
    assert all(o["available"] is False and o["eta_seconds"] is None for o in offers)


async def test_outside_abidjan_or_not_vtc_gives_an_empty_list() -> None:
    service = make_service()
    paris = GeoPoint(lat=48.8566, lng=2.3522)
    assert await service.estimate(pickup=paris, dropoff=paris, category="vtc") == []
    assert await service.estimate(pickup=PICKUP, dropoff=paris, category="vtc") == []
    assert await service.estimate(pickup=PICKUP, dropoff=DROPOFF, category="delivery") == []


def test_abidjan_box_contains_known_places_and_not_neighbours() -> None:
    assert in_abidjan(GeoPoint(lat=5.3167, lng=-4.0333))  # Plateau
    assert in_abidjan(GeoPoint(lat=5.3599, lng=-4.0083))  # Yopougon
    assert not in_abidjan(GeoPoint(lat=6.8276, lng=-5.2893))  # Yamoussoukro
    assert not in_abidjan(GeoPoint(lat=5.2, lng=-3.7))  # Grand-Bassam side, east of the box


async def test_deep_link_carries_route_range_and_source() -> None:
    offers = await make_service().estimate(pickup=PICKUP, dropoff=DROPOFF, category="vtc")
    link = urlsplit(offers[2]["deep_link"])
    assert f"{link.scheme}://{link.netloc}{link.path}" == "diddifree://go/commande"
    query = parse_qs(link.query)
    assert query["gamme"] == ["premium"] and query["source"] == ["fissa"]
    assert float(query["from_lat"][0]) == 5.3599 and float(query["to_lng"][0]) == -4.0333
    assert parse_qs(urlsplit(offers[1]["deep_link"]).query)["gamme"] == ["confort"]


async def test_one_diddimap_call_serves_the_three_ranges() -> None:
    inner = FakeRouting()
    shared = SharedRouteEstimates(inner)
    for _ in range(3):
        await shared.estimate(PICKUP, DROPOFF, "palh_vtc")
    assert inner.calls == 1
    await shared.estimate(DROPOFF, PICKUP, "palh_vtc")
    assert inner.calls == 2


# --- route: token and rate limit ---------------------------------------------

class FakeRedis:
    def __init__(self, *, down: bool = False) -> None:
        self.counts: dict[str, int] = {}
        self.down = down

    def pipeline(self):
        redis = self

        class _Pipe:
            def __init__(self) -> None:
                self.key = ""

            def incr(self, key: str) -> None:
                self.key = key

            def expire(self, key: str, seconds: int) -> None:
                pass

            async def execute(self):
                if redis.down:
                    raise ConnectionError("redis down")
                redis.counts[self.key] = redis.counts.get(self.key, 0) + 1
                return [redis.counts[self.key], True]

        return _Pipe()


class StubService:
    def __init__(self) -> None:
        self.calls = 0

    async def estimate(self, *, pickup, dropoff, category) -> list[dict]:
        self.calls += 1
        return [{"name": "DiddiGo Standard", "price": 3000}]


@pytest.fixture
def stub() -> StubService:
    return StubService()


@pytest.fixture
def redis_fake() -> FakeRedis:
    return FakeRedis()


@pytest.fixture
async def http(monkeypatch, stub, redis_fake):
    monkeypatch.setattr(settings, "fissa_enabled", True)
    monkeypatch.setattr(settings, "fissa_token_sha256", hashlib.sha256(TOKEN.encode()).hexdigest())
    monkeypatch.setattr(settings, "fissa_rate_limit_rps", 3)
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(router, prefix="/v1")
    app.dependency_overrides[fissa_estimate_service] = lambda: stub
    app.dependency_overrides[get_redis] = lambda: redis_fake
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        yield client


async def test_right_token_is_served(http, stub) -> None:
    r = await http.get("/v1/estimate", params=QUERY, headers=BEARER)
    assert r.status_code == 200 and r.json() == [{"name": "DiddiGo Standard", "price": 3000}]
    assert stub.calls == 1


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer nope"}, {"Authorization": f"Basic {TOKEN}"}])
async def test_bad_or_missing_token_is_401_and_never_reaches_the_service(http, stub, headers) -> None:
    r = await http.get("/v1/estimate", params=QUERY, headers=headers)
    assert r.status_code == 401 and r.json()["error"]["code"] == "FISSA_UNAUTHORIZED"
    assert stub.calls == 0


async def test_switched_off_is_401_even_with_the_right_token(http, monkeypatch) -> None:
    monkeypatch.setattr(settings, "fissa_enabled", False)
    r = await http.get("/v1/estimate", params=QUERY, headers=BEARER)
    assert r.status_code == 401


async def test_no_hash_configured_is_401(http, monkeypatch) -> None:
    monkeypatch.setattr(settings, "fissa_token_sha256", "")
    r = await http.get("/v1/estimate", params=QUERY, headers=BEARER)
    assert r.status_code == 401


async def test_rotation_second_hash_is_accepted(http, monkeypatch) -> None:
    old = hashlib.sha256(b"old").hexdigest()
    new = hashlib.sha256(TOKEN.encode()).hexdigest()
    monkeypatch.setattr(settings, "fissa_token_sha256", f"{old}, {new}")
    assert (await http.get("/v1/estimate", params=QUERY, headers=BEARER)).status_code == 200
    assert (await http.get("/v1/estimate", params=QUERY, headers={"Authorization": "Bearer old"})).status_code == 200


async def test_over_the_limit_is_429_and_the_service_is_not_called(http, stub) -> None:
    codes = [(await http.get("/v1/estimate", params=QUERY, headers=BEARER)).status_code for _ in range(5)]
    assert codes == [200, 200, 200, 429, 429]
    assert stub.calls == 3
    limited = await http.get("/v1/estimate", params=QUERY, headers=BEARER)
    assert limited.json()["error"]["code"] == "FISSA_RATE_LIMITED"
    assert limited.json()["error"]["details"]["retry_after_seconds"] == 1


async def test_refused_tokens_do_not_use_up_the_counter(http, redis_fake) -> None:
    for _ in range(6):
        await http.get("/v1/estimate", params=QUERY, headers={"Authorization": "Bearer nope"})
    assert redis_fake.counts == {}


async def test_redis_down_lets_the_read_only_call_through(http, redis_fake) -> None:
    redis_fake.down = True
    r = await http.get("/v1/estimate", params=QUERY, headers=BEARER)
    assert r.status_code == 200


async def test_missing_coordinates_are_422(http) -> None:
    r = await http.get("/v1/estimate", params={"category": "vtc"}, headers=BEARER)
    assert r.status_code == 422


async def test_toll_flag_is_accepted(http) -> None:
    r = await http.get("/v1/estimate", params={**QUERY, "toll": "true"}, headers=BEARER)
    assert r.status_code == 200
