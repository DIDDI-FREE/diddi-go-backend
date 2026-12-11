"""Adjustable surge multiplier: env override and admin endpoint (ticket 393)."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import delete, select, text

from app_base.core.auth_deps import require_s2s_admin_actor
from app_base.core.database import async_session_factory
from app_base.core.lifespan import _check_surge_override
from app_base.core.settings import Settings, settings
from app_base.main import app
from app_base.modules.ride.application.services import RideService
from app_base.modules.ride.domain.entities import PricingRule, VehicleCategory
from app_base.modules.ride.domain.surge import (
    SOURCE_DEFAULT,
    SOURCE_OVERRIDE,
    SOURCE_RULE,
    SURGE_CAP,
    effective_surge,
    validate_surge,
)
from app_base.modules.ride.infra import models as orm
from app_base.modules.ride.presentation import pricing_admin_router as router_module
from app_base.shared_kernel.types import GeoPoint
from tests.test_pricing_service import FakeRouting
from tests.test_ride_flow import create_quote

PICKUP = GeoPoint(lat=5.3599, lng=-4.0083)
DROPOFF = GeoPoint(lat=5.3167, lng=-4.0333)
D = Decimal


# ---- policy -------------------------------------------------------------------------------------


@pytest.mark.unit
def test_override_wins_over_the_rule_and_the_default() -> None:
    assert effective_surge(D("1.30"), D("1.00")) == (D("1.00"), SOURCE_OVERRIDE)
    assert effective_surge(D("1.30"), None) == (D("1.30"), SOURCE_RULE)
    assert effective_surge(None, None) == (D("1.00"), SOURCE_DEFAULT)


@pytest.mark.unit
def test_what_is_read_is_clamped_at_the_cap_and_never_raised() -> None:
    assert effective_surge(D("2.50"), None)[0] == SURGE_CAP
    assert effective_surge(None, D("9"))[0] == SURGE_CAP


@pytest.mark.unit
@pytest.mark.parametrize("value", ["0.99", "1.61", "NaN", "-1"])
def test_writes_outside_the_range_are_refused(value: str) -> None:
    with pytest.raises(ValueError):
        validate_surge(D(value))


@pytest.mark.unit
@pytest.mark.parametrize("value", ["1.00", "1.2", "1.60"])
def test_writes_inside_the_range_are_accepted(value: str) -> None:
    assert validate_surge(D(value)) == D(value).quantize(D("0.01"))


@pytest.mark.unit
def test_env_var_empty_means_unset_and_a_number_is_read(monkeypatch) -> None:
    monkeypatch.setenv("SURGE_MULTIPLIER_OVERRIDE", "")
    assert Settings().surge_multiplier_override is None
    monkeypatch.setenv("SURGE_MULTIPLIER_OVERRIDE", "1.25")
    assert Settings().surge_multiplier_override == D("1.25")


@pytest.mark.unit
@pytest.mark.parametrize("value", ["1.70", "0.50"])
def test_the_app_refuses_to_start_with_an_out_of_range_override(monkeypatch, value: str) -> None:
    monkeypatch.setattr(settings, "surge_multiplier_override", D(value))
    with pytest.raises(RuntimeError, match="SURGE_MULTIPLIER_OVERRIDE"):
        _check_surge_override()


@pytest.mark.unit
def test_a_valid_override_or_none_starts_fine(monkeypatch) -> None:
    for value in (None, D("1.00"), D("1.60")):
        monkeypatch.setattr(settings, "surge_multiplier_override", value)
        _check_surge_override()


# ---- pricing ------------------------------------------------------------------------------------


class _Rules:
    def __init__(self, surge: str | None) -> None:
        self.rule = (
            PricingRule(
                id=uuid4(),
                city="Abidjan",
                vehicle_category=VehicleCategory.STANDARD,
                base_fare=D("250"),
                price_per_km=D("240"),
                price_per_min=D("0"),
                min_fare=D("0"),
                surge_multiplier=D(surge),
            )
            if surge is not None
            else None
        )

    async def find_active(self, city, vehicle_category):
        return self.rule


async def _fare(surge: str | None, override: str | None) -> dict:
    service = RideService(
        ride_repo=None,
        routing=FakeRouting(),
        pricing_rules=_Rules(surge),
        surge_override=D(override) if override is not None else None,
    )
    return await service.estimate_pricing(PICKUP, DROPOFF, "standard")


@pytest.mark.unit
async def test_the_stored_rule_is_used_when_there_is_no_override() -> None:
    base = await _fare(None, None)
    surged = await _fare("1.30", None)
    assert surged["surge_multiplier"] == 1.3
    assert surged["estimated_fare"] > base["estimated_fare"]


@pytest.mark.unit
async def test_the_override_beats_the_stored_rule_and_can_switch_surge_off() -> None:
    assert (await _fare("1.30", "1.50"))["surge_multiplier"] == 1.5
    off = await _fare("1.30", "1.00")
    assert off["surge_multiplier"] == 1.0
    assert off["estimated_fare"] == (await _fare(None, None))["estimated_fare"]


@pytest.mark.unit
async def test_an_override_above_the_cap_never_prices_above_the_cap() -> None:
    result = await _fare(None, "5")
    assert result["surge_multiplier"] == 1.6
    assert result["surge_cap"] == 1.6


# ---- endpoint -----------------------------------------------------------------------------------


@pytest.fixture
async def pricing_rule():
    """One active rule in a city of its own, removed afterwards."""
    rule_id, city = uuid4(), f"Ville{uuid4().hex[:8]}"
    async with async_session_factory() as session:
        session.add(
            orm.PricingRuleModel(
                id=rule_id,
                city=city,
                vehicle_category="standard",
                base_fare=D("250"),
                price_per_km=D("240"),
                price_per_min=D("0"),
                min_fare=D("0"),
                surge_multiplier=D("1.10"),
                active_from=datetime.now(UTC) - timedelta(days=1),
            )
        )
        await session.commit()
    yield SimpleNamespace(id=rule_id, city=city)
    async with async_session_factory() as session:
        await session.execute(delete(orm.PricingRuleModel).where(orm.PricingRuleModel.id == rule_id))
        await session.commit()


@pytest.fixture
def backoffice():
    """Stand in for the Backoffice service token and operator: the token layer has its own tests."""
    actor = SimpleNamespace(id=uuid4())
    app.dependency_overrides[router_module.require_pricing_read] = lambda: {"sub": "service:backoffice"}
    app.dependency_overrides[router_module.require_pricing_write] = lambda: {"sub": "service:backoffice"}
    app.dependency_overrides[require_s2s_admin_actor] = lambda: actor
    yield actor
    for dependency in (
        router_module.require_pricing_read,
        router_module.require_pricing_write,
        require_s2s_admin_actor,
    ):
        app.dependency_overrides.pop(dependency, None)


@pytest.fixture
async def abidjan_rule():
    """The rule the estimate reads (city is fixed to Abidjan in `_price_route`), removed afterwards."""
    rule_id = uuid4()
    async with async_session_factory() as session:
        session.add(
            orm.PricingRuleModel(
                id=rule_id,
                city="Abidjan",
                vehicle_category="standard",
                base_fare=D("250"),
                price_per_km=D("240"),
                price_per_min=D("0"),
                min_fare=D("0"),
                surge_multiplier=D("1.30"),
                active_from=datetime.now(UTC) - timedelta(minutes=1),
            )
        )
        await session.commit()
    yield SimpleNamespace(id=rule_id)
    async with async_session_factory() as session:
        await session.execute(delete(orm.PricingRuleModel).where(orm.PricingRuleModel.id == rule_id))
        await session.commit()


def _write_headers() -> dict[str, str]:
    return {"X-Request-ID": f"req-{uuid4().hex[:12]}", "Idempotency-Key": uuid4().hex, "X-Client-ID": "backoffice-test"}


def _row(body: dict, city: str) -> dict:
    return next(rule for rule in body["rules"] if rule["city"] == city)


async def test_get_lists_the_rules_with_the_value_that_applies(client, backoffice, pricing_rule) -> None:
    r = await client.get("/internal/v1/admin/pricing/surge")

    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["floor"], body["cap"], body["env_override"]) == (1.0, 1.6, None)
    row = _row(body, pricing_rule.city)
    assert (row["stored_multiplier"], row["effective_multiplier"], row["source"]) == (1.1, 1.1, "rule")


async def test_put_changes_the_rule_and_writes_an_audit_row(client, backoffice, pricing_rule) -> None:
    r = await client.put(
        "/internal/v1/admin/pricing/surge",
        json={"city": pricing_rule.city, "vehicle_category": "standard", "surge_multiplier": "1.45",
              "reason": "Forte pluie, peu de chauffeurs"},
        headers=_write_headers(),
    )

    assert r.status_code == 200, r.text
    assert (r.json()["stored_multiplier"], r.json()["effective_multiplier"]) == (1.45, 1.45)
    after = await client.get("/internal/v1/admin/pricing/surge")
    assert _row(after.json(), pricing_rule.city)["stored_multiplier"] == 1.45
    async with async_session_factory() as session:
        rows = (await session.execute(
            text("select action, reason, actor_user_id, context from audit.backoffice_events "
                 "where target_id = :id"), {"id": pricing_rule.id},
        )).all()
    assert len(rows) == 1
    action, reason, actor_id, context = rows[0]
    assert (action, reason, actor_id) == ("pricing.surge.update", "Forte pluie, peu de chauffeurs", backoffice.id)
    assert (context["previous"], context["new"]) == ("1.10", "1.45")


@pytest.mark.parametrize("value", ["0.99", "1.61", "abc"])
async def test_put_refuses_a_value_outside_the_range(client, backoffice, pricing_rule, value) -> None:
    r = await client.put(
        "/internal/v1/admin/pricing/surge",
        json={"city": pricing_rule.city, "vehicle_category": "standard", "surge_multiplier": value, "reason": "test"},
        headers=_write_headers(),
    )
    assert r.status_code == 422, r.text
    async with async_session_factory() as session:
        stored = (await session.execute(
            select(orm.PricingRuleModel.surge_multiplier).where(orm.PricingRuleModel.id == pricing_rule.id)
        )).scalar_one()
    assert stored == D("1.10")


async def test_put_on_an_unknown_city_is_a_404(client, backoffice) -> None:
    r = await client.put(
        "/internal/v1/admin/pricing/surge",
        json={"city": "Nulle-Part", "vehicle_category": "standard", "surge_multiplier": "1.20", "reason": "test"},
        headers=_write_headers(),
    )
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "PRICING_RULE_NOT_FOUND"


@pytest.fixture
async def no_abidjan_rule():
    """No rule for Abidjan / van, as on a fresh staging; what the PUT creates is removed."""
    async with async_session_factory() as session:
        await session.execute(delete(orm.PricingRuleModel).where(
            orm.PricingRuleModel.city == "Abidjan", orm.PricingRuleModel.vehicle_category == "van"))
        await session.commit()
    yield
    async with async_session_factory() as session:
        await session.execute(delete(orm.PricingRuleModel).where(
            orm.PricingRuleModel.city == "Abidjan", orm.PricingRuleModel.vehicle_category == "van"))
        await session.commit()


async def test_put_creates_the_rule_for_abidjan_when_there_is_none_483(client, backoffice, no_abidjan_rule) -> None:
    r = await client.put(
        "/internal/v1/admin/pricing/surge",
        json={"city": "Abidjan", "vehicle_category": "van", "surge_multiplier": "1.25", "reason": "diddi-tests"},
        headers=_write_headers(),
    )

    assert r.status_code == 200, r.text
    assert (r.json()["stored_multiplier"], r.json()["effective_multiplier"], r.json()["source"]) == (1.25, 1.25, "rule")
    overview = (await client.get("/internal/v1/admin/pricing/surge")).json()
    row = next(x for x in overview["rules"] if x["city"] == "Abidjan" and x["vehicle_category"] == "van")
    assert row["stored_multiplier"] == 1.25
    async with async_session_factory() as session:
        context = (await session.execute(
            text("select context from audit.backoffice_events where target_id = :id"), {"id": row["rule_id"]},
        )).scalar_one()
    assert (context["previous"], context["new"]) == ("1.00", "1.25")


async def test_put_sets_the_fixed_mode_and_an_omitted_mode_keeps_it_502(client, backoffice, pricing_rule) -> None:
    url = "/internal/v1/admin/pricing/surge"
    base = {"city": pricing_rule.city, "vehicle_category": "standard", "reason": "diddi-tests"}

    first = await client.put(url, json={**base, "surge_multiplier": "1.00", "mode": "fixed"}, headers=_write_headers())
    assert first.status_code == 200, first.text
    assert (first.json()["mode"], first.json()["stored_multiplier"]) == ("fixed", 1.0)

    kept = await client.put(url, json={**base, "surge_multiplier": "1.10"}, headers=_write_headers())  # no mode
    assert (kept.json()["mode"], kept.json()["stored_multiplier"]) == ("fixed", 1.1)

    overview = (await client.get(url)).json()
    assert _row(overview, pricing_rule.city)["mode"] == "fixed"

    back = await client.put(url, json={**base, "surge_multiplier": "1.10", "mode": "floor"}, headers=_write_headers())
    assert back.json()["mode"] == "floor"
    async with async_session_factory() as session:
        contexts = (await session.execute(
            text("select context from audit.backoffice_events where target_id = :id order by created_at"),
            {"id": pricing_rule.id},
        )).scalars().all()
    assert [(c["previous_mode"], c["new_mode"]) for c in contexts] == [
        ("floor", "fixed"), ("fixed", "fixed"), ("fixed", "floor"),
    ]


async def test_put_refuses_an_unknown_mode_502(client, backoffice, pricing_rule) -> None:
    r = await client.put(
        "/internal/v1/admin/pricing/surge",
        json={"city": pricing_rule.city, "vehicle_category": "standard", "surge_multiplier": "1.2",
              "reason": "test", "mode": "magic"},
        headers=_write_headers(),
    )

    assert r.status_code == 422, r.text


async def test_get_says_how_the_multiplier_is_built_483(client, backoffice) -> None:
    body = (await client.get("/internal/v1/admin/pricing/surge")).json()

    assert "HIGHEST" in body["how_applied"]
    assert "never lower" in body["how_applied"]


async def test_put_needs_a_reason_and_the_request_headers(client, backoffice, pricing_rule) -> None:
    body = {"city": pricing_rule.city, "vehicle_category": "standard", "surge_multiplier": "1.20"}
    url = "/internal/v1/admin/pricing/surge"
    assert (await client.put(url, json=body, headers=_write_headers())).status_code == 422  # no reason
    body["reason"] = "ok merci"
    assert (await client.put(url, json=body)).status_code == 422  # no X-Request-ID / Idempotency-Key


async def test_the_env_override_is_reported_and_wins_over_the_stored_value(
    client, backoffice, pricing_rule, monkeypatch,
) -> None:
    monkeypatch.setattr(settings, "surge_multiplier_override", D("1.00"))

    overview = (await client.get("/internal/v1/admin/pricing/surge")).json()
    row = _row(overview, pricing_rule.city)
    assert overview["env_override"] == 1.0
    assert (row["stored_multiplier"], row["effective_multiplier"], row["source"]) == (1.1, 1.0, "env_override")

    r = await client.put(
        "/internal/v1/admin/pricing/surge",
        json={"city": pricing_rule.city, "vehicle_category": "standard", "surge_multiplier": "1.50", "reason": "test"},
        headers=_write_headers(),
    )
    assert (r.json()["stored_multiplier"], r.json()["effective_multiplier"], r.json()["source"]) == (
        1.5, 1.0, "env_override",
    )  # stored for later, but the override still applies


async def test_the_routes_refuse_a_caller_without_a_service_token(client) -> None:
    assert (await client.get("/internal/v1/admin/pricing/surge")).status_code in (401, 403)
    assert (await client.put("/internal/v1/admin/pricing/surge", json={})).status_code in (401, 403, 422)


async def test_a_quote_keeps_its_multiplier_when_the_surge_changes_afterwards(
    client, backoffice, passenger, abidjan_rule,
) -> None:
    quote = await create_quote(client, passenger)
    assert quote["surge_multiplier"] == 1.3

    r = await client.put(
        "/internal/v1/admin/pricing/surge",
        json={"city": "Abidjan", "vehicle_category": "standard", "surge_multiplier": "1.60", "reason": "test"},
        headers=_write_headers(),
    )
    assert r.status_code == 200, r.text

    ordered = await client.post(
        "/v1/rides",
        json={"quote_id": quote["quote_id"], "payment_method": "cash", "scheduled_at": None},
        headers=passenger,
    )
    assert ordered.status_code == 201, ordered.text
    detail = (await client.get(f"/v1/rides/{ordered.json()['ride_id']}", headers=passenger)).json()
    assert detail["estimated_fare"] == quote["estimated_fare"]  # the price shown is the price charged
    assert (await create_quote(client, passenger))["surge_multiplier"] == 1.6  # a new quote uses the new value
