"""FISSA search trace, link to quote and order, funnel and retention (ticket 282)."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

from app_base.core.database import async_session_factory
from app_base.core.settings import settings
from app_base.modules.ride.infra.fissa_trace import (
    SqlAlchemyFissaFunnelRepository,
    SqlAlchemyFissaSearchRecorder,
    purge_old_searches,
)
from tests.test_ride_flow import RIDE_BODY

TOKEN = "test-fissa-token-not-a-secret"
BEARER = {"Authorization": f"Bearer {TOKEN}"}
QUERY = {"from_lat": 5.35991, "from_lng": -4.00834, "to_lat": 5.3167, "to_lng": -4.0333, "category": "vtc"}


@pytest.fixture
def fissa_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "fissa_enabled", True)
    monkeypatch.setattr(settings, "fissa_token_sha256", hashlib.sha256(TOKEN.encode()).hexdigest())
    monkeypatch.setattr(settings, "fissa_rate_limit_rps", 1000)


@pytest.fixture(autouse=True)
async def empty_trace(database):
    async with async_session_factory() as session:
        await session.execute(text("TRUNCATE ride.fissa_searches, ride.fissa_daily_summary"))
        await session.commit()


async def _search(client) -> str:
    response = await client.get("/v1/estimate", params=QUERY, headers=BEARER)
    assert response.status_code == 200, response.text
    refs = {parse_qs(urlsplit(offer["deep_link"]).query)["fissa_ref"][0] for offer in response.json()}
    assert len(refs) == 1
    return refs.pop()


async def _scalar(sql: str, **params):
    async with async_session_factory() as session:
        return (await session.execute(text(sql), params)).scalar_one()


async def _today_counts() -> dict:
    today = datetime.now(UTC).date()
    async with async_session_factory() as session:
        days = await SqlAlchemyFissaFunnelRepository(session).daily_counts(first_day=today, last_day=today)
    return days[0] if days else {}


async def test_a_search_is_traced_with_rounded_positions(client, fissa_on) -> None:
    ref = await _search(client)

    async with async_session_factory() as session:
        row = (await session.execute(
            text("SELECT * FROM ride.fissa_searches WHERE id = :id"), {"id": UUID(ref)},
        )).mappings().one()
    assert (float(row["pickup_lat"]), float(row["pickup_lng"])) == (5.36, -4.008)
    assert row["offers_count"] == 3
    assert [offer["gamme"] for offer in row["offers"]] == ["standard", "confort", "premium"]
    assert all(offer["price"] > 0 and offer["available"] is False for offer in row["offers"])


async def test_a_refused_call_is_not_traced(client, fissa_on) -> None:
    response = await client.get("/v1/estimate", params=QUERY, headers={"Authorization": "Bearer nope"})

    assert response.status_code == 401
    assert await _scalar("SELECT count(*) FROM ride.fissa_searches") == 0


async def test_fissa_is_answered_when_the_trace_cannot_be_written(client, fissa_on, monkeypatch) -> None:
    async def broken(self, search):
        raise RuntimeError("database down")

    monkeypatch.setattr(SqlAlchemyFissaSearchRecorder, "record", broken)

    response = await client.get("/v1/estimate", params=QUERY, headers=BEARER)

    assert response.status_code == 200
    assert len(response.json()) == 3


async def test_search_quote_and_order_are_linked_and_counted_once(client, fissa_on, passenger, driver) -> None:
    ref = await _search(client)
    await _search(client)  # a second search that goes no further
    quotes = []
    for _ in range(2):
        response = await client.post(
            "/v1/rides/pricing/estimate", json={**RIDE_BODY, "fissa_ref": ref}, headers=passenger,
        )
        assert response.status_code == 200, response.text
        quotes.append(response.json()["quote_id"])

    ride = await client.post(
        "/v1/rides", json={"quote_id": quotes[1], "payment_method": "cash"}, headers=passenger,
    )
    assert ride.status_code == 201, ride.text

    counts = await _today_counts()
    assert (counts["searches"], counts["quoted"], counts["ordered"], counts["completed"]) == (2, 1, 1, 0)


@pytest.mark.parametrize("ref", ["not-a-uuid", str(uuid4()), 42, None])
async def test_an_unknown_or_malformed_ref_never_fails_a_quote(client, passenger, ref) -> None:
    response = await client.post(
        "/v1/rides/pricing/estimate", json={**RIDE_BODY, "fissa_ref": ref}, headers=passenger,
    )

    assert response.status_code == 200, response.text
    stored = await _scalar(
        "SELECT fissa_search_id FROM ride.ride_quotes WHERE id = :id", id=UUID(response.json()["quote_id"]),
    )
    assert stored is None


async def test_retention_keeps_the_daily_counts_and_deletes_old_searches(client, fissa_on) -> None:
    old_ref, recent_ref = await _search(client), await _search(client)
    old_day = datetime.now(UTC) - timedelta(days=100)
    async with async_session_factory() as session:
        await session.execute(
            text("UPDATE ride.fissa_searches SET created_at = :at WHERE id = :id"),
            {"at": old_day, "id": UUID(old_ref)},
        )
        await session.commit()

    assert await purge_old_searches(retention_days=90) == 1
    assert await purge_old_searches(retention_days=90) == 0  # running again counts nothing twice

    assert await _scalar("SELECT id FROM ride.fissa_searches") == UUID(recent_ref)
    async with async_session_factory() as session:
        days = await SqlAlchemyFissaFunnelRepository(session).daily_counts(
            first_day=old_day.date(), last_day=datetime.now(UTC).date(),
        )
    assert [(day["day"], day["searches"]) for day in days] == [(old_day.date(), 1), (datetime.now(UTC).date(), 1)]


async def test_funnel_routes_need_the_backoffice_token(client) -> None:
    today = datetime.now(UTC).date().isoformat()
    for path in ("funnel", "searches"):
        response = await client.get(f"/internal/v1/fissa/{path}", params={"from": today, "to": today})
        assert response.status_code == 401, response.text


async def test_funnel_routes_answer_the_backoffice(client, fissa_on) -> None:
    from app_base.main import app
    from app_base.modules.ride.presentation.fissa_internal_router import require_fissa_read

    ref = await _search(client)
    today = datetime.now(UTC).date().isoformat()
    period = {"from": today, "to": today}
    app.dependency_overrides[require_fissa_read] = lambda: {}
    try:
        funnel = await client.get("/internal/v1/fissa/funnel", params=period)
        searches = await client.get("/internal/v1/fissa/searches", params=period)
        backwards = await client.get("/internal/v1/fissa/funnel", params={"from": today, "to": "2026-01-01"})
    finally:
        app.dependency_overrides.pop(require_fissa_read, None)

    assert funnel.status_code == 200, funnel.text
    assert funnel.json()["totals"]["searches"] == 1
    assert funnel.json()["days"][0]["day"] == today
    assert searches.status_code == 200, searches.text
    assert searches.json()["data"][0]["search_id"] == ref
    assert searches.json()["data"][0]["quoted"] is False
    assert backwards.status_code == 422
