"""Fill missing pickup and dropoff addresses with DiddiMap's reverse geocoding (ticket 398)."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import text

from app_base.core.database import async_session_factory, engine
from app_base.main import app
from app_base.modules.ride.application.services import RideService
from app_base.modules.ride.infra.routing_client import DiddiMapRoutingClient
from app_base.shared_kernel.types import GeoPoint
from app_base.tools import backfill_missing_addresses as backfill

POINT = GeoPoint(lat=5.3599, lng=-4.0083)


def precise(text_: str = "12 Rue des Jardins, Cocody", precision: str = "address"):
    return SimpleNamespace(formatted=text_, precision=precision)


# ---- the DiddiMap client ------------------------------------------------------------------------


def client_with(handler) -> DiddiMapRoutingClient:
    client = DiddiMapRoutingClient(base_url="http://diddimap.test")
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://diddimap.test")
    return client


@pytest.mark.unit
async def test_reverse_geocode_reads_the_formatted_address_and_its_precision() -> None:
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = request.url
        seen["auth"] = request.headers.get("Authorization")
        return httpx.Response(200, json={"address": {"formatted": "12 Rue des Jardins", "precision": "address"}})

    result = await client_with(handler).reverse_geocode(POINT)

    assert (result.formatted, result.precision) == ("12 Rue des Jardins", "address")
    assert seen["url"].path == "/api/v1/geocoding/reverse"
    assert seen["url"].params["lat"] == "5.3599" and seen["url"].params["limit"] == "1"
    assert seen["auth"] is None  # public endpoint: no token


@pytest.mark.unit
@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(500, json={"error": "boom"}),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json={"address": None}),
        httpx.Response(200, json={"address": {"formatted": "  ", "precision": "address"}}),
        httpx.Response(200, json=["unexpected"]),
    ],
)
async def test_reverse_geocode_never_raises_and_answers_none_when_it_cannot(answer) -> None:
    assert await client_with(lambda request: answer).reverse_geocode(POINT) is None


@pytest.mark.unit
async def test_reverse_geocode_answers_none_when_diddimap_is_unreachable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("too slow")

    assert await client_with(handler).reverse_geocode(POINT) is None


# ---- the quote ----------------------------------------------------------------------------------


class _Routing:
    def __init__(self, answer) -> None:
        self.answer = answer
        self.calls = 0

    async def reverse_geocode(self, point):
        self.calls += 1
        return self.answer


def service(answer, *, enabled: bool = True) -> tuple[RideService, _Routing]:
    routing = _Routing(answer)
    return RideService(ride_repo=None, routing=routing, pricing_rules=None, reverse_geocoding=enabled), routing


@pytest.mark.unit
async def test_the_address_the_app_sent_is_kept_and_nothing_is_looked_up() -> None:
    svc, routing = service(precise())
    assert await svc._address_or_lookup(POINT, "  Chez moi  ") == "Chez moi"
    assert routing.calls == 0


@pytest.mark.unit
@pytest.mark.parametrize("sent", [None, "", "   "])
async def test_a_missing_address_is_filled_from_diddimap_when_precise(sent) -> None:
    svc, routing = service(precise("12 Rue des Jardins, Cocody"))
    assert await svc._address_or_lookup(POINT, sent) == "12 Rue des Jardins, Cocody"
    assert routing.calls == 1


@pytest.mark.unit
@pytest.mark.parametrize("precision", ["address", "street", "landmark"])
async def test_precise_enough_levels_are_kept(precision) -> None:
    svc, _ = service(precise("Rue X", precision))
    assert await svc._address_or_lookup(POINT, None) == "Rue X"


@pytest.mark.unit
@pytest.mark.parametrize("answer", [None, precise("Cocody", "zone"), precise("?", "none")])
async def test_an_unknown_or_too_vague_address_stays_empty(answer) -> None:
    svc, _ = service(answer)
    assert await svc._address_or_lookup(POINT, None) is None


@pytest.mark.unit
async def test_with_the_switch_off_nothing_is_looked_up() -> None:
    svc, routing = service(precise(), enabled=False)
    assert await svc._address_or_lookup(POINT, None) is None
    assert routing.calls == 0


async def _order_and_read(client, passenger, body: dict) -> dict:
    quote = await client.post("/v1/rides/pricing/estimate", json=body, headers=passenger)
    assert quote.status_code == 200, quote.text
    ordered = await client.post(
        "/v1/rides",
        json={"quote_id": quote.json()["quote_id"], "payment_method": "cash", "scheduled_at": None},
        headers=passenger,
    )
    assert ordered.status_code == 201, ordered.text
    return (await client.get(f"/v1/rides/{ordered.json()['ride_id']}", headers=passenger)).json()


async def test_a_quote_without_addresses_gets_them_from_diddimap(client, passenger, monkeypatch) -> None:
    async def reverse(point):
        return precise(f"Adresse trouvee {point.lat}")

    monkeypatch.setattr(app.state.diddimap, "reverse_geocode", reverse, raising=False)
    body = {
        "pickup": {"lat": 5.3599, "lng": -4.0083},
        "dropoff": {"lat": 5.3167, "lng": -4.0333},
        "vehicle_category": "standard",
    }

    detail = await _order_and_read(client, passenger, body)

    assert detail["pickup"]["address"] == "Adresse trouvee 5.3599"
    assert detail["dropoff"]["address"] == "Adresse trouvee 5.3167"


async def test_a_quote_never_fails_because_the_lookup_found_nothing(client, passenger) -> None:
    body = {
        "pickup": {"lat": 5.3599, "lng": -4.0083},
        "dropoff": {"lat": 5.3167, "lng": -4.0333},
        "vehicle_category": "standard",
    }

    detail = await _order_and_read(client, passenger, body)  # the test provider knows no address

    assert not detail["pickup"]["address"] and not detail["dropoff"]["address"]


# ---- the back-fill ------------------------------------------------------------------------------


class _FakeDiddiMap:
    """Precise answer for the pickup point (lat 5.0), a vague one for the dropoff (lat 5.1)."""

    async def reverse_geocode(self, point):
        return precise("Rue du Test", "street") if point.lat < 5.05 else precise("Cocody", "zone")

    async def close(self) -> None:
        return None


async def _insert_ride(session, passenger_id, *, pickup_address, dropoff_address) -> str:
    ride_id = uuid4()
    await session.execute(
        text(
            "INSERT INTO ride.rides (id, passenger_user_id, status, comfort_level, pickup_location, pickup_address, "
            "dropoff_location, dropoff_address, requested_at, currency, surge_multiplier, surge_cap, "
            "commission_rate, payment_method) VALUES (:id, :passenger_id, 'completed', 'standard', "
            "ST_GeomFromText('POINT(-4 5.0)', 4326)::geography, :pickup, "
            "ST_GeomFromText('POINT(-4.1 5.1)', 4326)::geography, :dropoff, :at, 'XOF', 1, 1.6, 0.08, 'cash')"
        ),
        {"id": ride_id, "passenger_id": passenger_id, "pickup": pickup_address, "dropoff": dropoff_address,
         "at": datetime(2001, 9, 19, 12, tzinfo=UTC)},
    )
    return str(ride_id)


async def _addresses(ride_id: str) -> tuple[str | None, str | None]:
    async with async_session_factory() as session:
        row = (await session.execute(
            text("select pickup_address, dropoff_address from ride.rides where id = :id"), {"id": ride_id},
        )).one()
    return row[0], row[1]


@pytest.fixture
async def rides(database):
    passenger_id = uuid4()
    async with async_session_factory() as session:
        await session.execute(
            text("INSERT INTO auth.users (id, phone, role, status) VALUES (:id, :phone, 'passenger', 'active')"),
            {"id": passenger_id, "phone": "+2250700000398"},
        )
        ids = {
            "both_missing": await _insert_ride(session, passenger_id, pickup_address=None, dropoff_address=""),
            "pickup_missing": await _insert_ride(session, passenger_id, pickup_address="  ", dropoff_address="Deja la"),
            "complete": await _insert_ride(session, passenger_id, pickup_address="Origine", dropoff_address="Arrivee"),
        }
        await session.commit()
    yield ids
    async with async_session_factory() as session:
        await session.execute(text("delete from ride.rides where passenger_user_id = :id"), {"id": passenger_id})
        await session.execute(text("delete from auth.users where id = :id"), {"id": passenger_id})
        await session.commit()
    await engine.dispose()  # the pool must not outlive this test's event loop


async def test_the_backfill_dry_run_counts_and_writes_nothing(rides) -> None:
    report = await backfill.run(apply=False, limit=1000, client=_FakeDiddiMap())

    assert report["apply"] is False
    assert report["candidates"] >= 2
    assert report["pickup_filled"] >= 2  # would fill the two empty pickups
    assert await _addresses(rides["both_missing"]) == (None, "")
    assert await _addresses(rides["pickup_missing"]) == ("  ", "Deja la")


async def test_the_backfill_fills_only_empty_precise_addresses_and_never_overwrites(rides, monkeypatch) -> None:
    monkeypatch.setattr(backfill, "PAUSE_SECONDS", 0)

    report = await backfill.run(apply=True, limit=1000, client=_FakeDiddiMap())

    assert {rides["both_missing"], rides["pickup_missing"]} <= set(report["rides_changed"])
    assert rides["complete"] not in report["rides_changed"]
    assert await _addresses(rides["both_missing"]) == ("Rue du Test", "")  # dropoff answer too vague: left empty
    assert await _addresses(rides["pickup_missing"]) == ("Rue du Test", "Deja la")  # existing dropoff kept
    assert await _addresses(rides["complete"]) == ("Origine", "Arrivee")

    again = await backfill.run(apply=True, limit=1000, client=_FakeDiddiMap())
    assert rides["both_missing"] not in again["rides_changed"]  # nothing new the second time
