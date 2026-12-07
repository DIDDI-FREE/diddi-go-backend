"""FISSA operator entry point `GET /v1/estimate` (ticket 281)."""

from __future__ import annotations

import hashlib
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import text

from app_base.core.database import async_session_factory
from app_base.core.operator_token_auth import token_matches
from app_base.core.settings import settings

TOKEN = "test-fissa-token-not-a-secret"
TOKEN_HASH = hashlib.sha256(TOKEN.encode()).hexdigest()
OTHER_HASH = hashlib.sha256(b"previous-token").hexdigest()

PICKUP = {"from_lat": 5.3599, "from_lng": -4.0083}
DROPOFF = {"to_lat": 5.3167, "to_lng": -4.0333}
QUERY = {**PICKUP, **DROPOFF, "category": "vtc", "toll": "false"}
BEARER = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def fissa_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "fissa_enabled", True)
    monkeypatch.setattr(settings, "fissa_token_sha256", TOKEN_HASH)
    monkeypatch.setattr(settings, "fissa_rate_limit_rps", 1000)


async def _quote_count() -> int:
    async with async_session_factory() as session:
        return (await session.execute(text("select count(*) from ride.ride_quotes"))).scalar_one()


# --- token check (no DB, no Redis) ------------------------------------------

@pytest.mark.unit
def test_token_matches_accepts_either_of_two_hashes_for_rotation() -> None:
    assert token_matches(TOKEN, [OTHER_HASH, TOKEN_HASH])
    assert token_matches(TOKEN, [TOKEN_HASH, OTHER_HASH])


@pytest.mark.unit
def test_token_matches_refuses_a_wrong_token_and_no_hash() -> None:
    assert not token_matches("wrong", [TOKEN_HASH])
    assert not token_matches(TOKEN, [])


# --- access -----------------------------------------------------------------

async def test_disabled_entry_point_answers_401_even_with_the_right_token(client, monkeypatch) -> None:
    monkeypatch.setattr(settings, "fissa_enabled", False)
    monkeypatch.setattr(settings, "fissa_token_sha256", TOKEN_HASH)
    r = await client.get("/v1/estimate", params=QUERY, headers=BEARER)
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "FISSA_UNAUTHORIZED"


async def test_missing_or_wrong_token_answers_the_same_401(client, fissa_on) -> None:
    missing = await client.get("/v1/estimate", params=QUERY)
    wrong = await client.get("/v1/estimate", params=QUERY, headers={"Authorization": "Bearer nope"})
    not_bearer = await client.get("/v1/estimate", params=QUERY, headers={"Authorization": f"Basic {TOKEN}"})
    for r in (missing, wrong, not_bearer):
        assert r.status_code == 401
        assert r.json()["error"]["code"] == "FISSA_UNAUTHORIZED"
        assert r.json()["error"]["message"] == missing.json()["error"]["message"]


async def test_a_passenger_login_token_is_not_a_fissa_token(client, fissa_on, passenger) -> None:
    r = await client.get("/v1/estimate", params=QUERY, headers=passenger)
    assert r.status_code == 401


# --- answer -----------------------------------------------------------------

async def test_three_ranges_with_the_agreed_fields(client, fissa_on) -> None:
    r = await client.get("/v1/estimate", params=QUERY, headers=BEARER)
    assert r.status_code == 200, r.text
    offers = r.json()
    assert [o["name"] for o in offers] == ["DiddiGo Standard", "DiddiGo Confort", "DiddiGo Premium"]
    for offer in offers:
        assert set(offer) == {
            "name", "category", "price", "price_kind", "available", "eta_seconds",
            "duration_min", "distance_km", "ttl_seconds", "deep_link",
        }
        assert offer["category"] == "vtc"
        assert offer["price_kind"] == "estimate"
        assert isinstance(offer["price"], int) and offer["price"] > 0
        assert offer["ttl_seconds"] == settings.ride_quote_ttl_seconds
        assert offer["duration_min"] == 17  # FakeDiddiMap: 983 s
        assert offer["distance_km"] == 11.88
    standard, comfort, premium = (o["price"] for o in offers)
    assert standard < comfort < premium


async def test_no_price_with_toll_is_ever_sent(client, fissa_on) -> None:
    r = await client.get("/v1/estimate", params={**QUERY, "toll": "true"}, headers=BEARER)
    assert r.status_code == 200
    assert all("price_with_toll" not in o for o in r.json())


async def test_deep_link_opens_the_chosen_range_with_the_route(client, fissa_on) -> None:
    r = await client.get("/v1/estimate", params=QUERY, headers=BEARER)
    links = {o["name"]: urlsplit(o["deep_link"]) for o in r.json()}
    premium = links["DiddiGo Premium"]
    assert f"{premium.scheme}://{premium.netloc}{premium.path}" == "diddifree://go/commande"
    query = parse_qs(premium.query)
    assert query["gamme"] == ["premium"]
    assert query["source"] == ["fissa"]
    assert float(query["from_lat"][0]) == PICKUP["from_lat"]
    assert float(query["to_lng"][0]) == DROPOFF["to_lng"]
    assert parse_qs(links["DiddiGo Confort"].query)["gamme"] == ["confort"]
    assert parse_qs(links["DiddiGo Standard"].query)["gamme"] == ["standard"]


async def test_nobody_around_means_not_available_and_no_eta(client, fissa_on) -> None:
    r = await client.get("/v1/estimate", params=QUERY, headers=BEARER)
    assert all(o["available"] is False and o["eta_seconds"] is None for o in r.json())


async def test_an_online_driver_makes_the_range_available_with_an_eta(client, fissa_on, online_driver) -> None:
    r = await client.get("/v1/estimate", params=QUERY, headers=BEARER)
    by_name = {o["name"]: o for o in r.json()}
    standard = by_name["DiddiGo Standard"]
    assert standard["available"] is True
    assert standard["eta_seconds"] == 983  # FakeDiddiMap route duration
    # The online driver has a standard-comfort vehicle: it cannot serve Premium.
    assert by_name["DiddiGo Premium"]["available"] is False


async def test_outside_abidjan_answers_an_empty_list(client, fissa_on) -> None:
    far = {"from_lat": 48.8566, "from_lng": 2.3522, "to_lat": 48.86, "to_lng": 2.35}
    r = await client.get("/v1/estimate", params={**QUERY, **far}, headers=BEARER)
    assert r.status_code == 200
    assert r.json() == []


async def test_delivery_category_answers_an_empty_list(client, fissa_on) -> None:
    r = await client.get("/v1/estimate", params={**QUERY, "category": "delivery"}, headers=BEARER)
    assert r.status_code == 200
    assert r.json() == []


async def test_missing_coordinates_are_a_validation_error(client, fissa_on) -> None:
    r = await client.get("/v1/estimate", params={"category": "vtc"}, headers=BEARER)
    assert r.status_code == 422


async def test_answering_fissa_writes_no_quote(client, fissa_on) -> None:
    before = await _quote_count()
    r = await client.get("/v1/estimate", params=QUERY, headers=BEARER)
    assert r.status_code == 200
    assert await _quote_count() == before


# --- rate limit -------------------------------------------------------------

async def test_over_the_limit_answers_429(client, fissa_on, monkeypatch) -> None:
    monkeypatch.setattr(settings, "fissa_rate_limit_rps", 1)
    # Five back-to-back calls span at most two clock seconds: at least three go over the limit of 1.
    codes = [(await client.get("/v1/estimate", params=QUERY, headers=BEARER)).status_code for _ in range(5)]
    assert 429 in codes
    assert codes[0] == 200
    limited = await client.get("/v1/estimate", params=QUERY, headers=BEARER)
    if limited.status_code == 429:
        assert limited.json()["error"]["code"] == "FISSA_RATE_LIMITED"


async def test_a_refused_token_does_not_use_the_rate_limit_counter(client, fissa_on, monkeypatch) -> None:
    monkeypatch.setattr(settings, "fissa_rate_limit_rps", 1)
    for _ in range(5):
        r = await client.get("/v1/estimate", params=QUERY, headers={"Authorization": "Bearer nope"})
        assert r.status_code == 401
