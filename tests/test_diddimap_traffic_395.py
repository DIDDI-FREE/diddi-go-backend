"""DiddiMap traffic time for the ETA and the price (ticket 395; DiddiMap tickets 380, 387)."""

from __future__ import annotations

import json
from decimal import Decimal
from urllib.parse import parse_qs
from uuid import uuid4

import httpx
import pytest

from app_base.core.errors import ApiError
from app_base.modules.ride.application.services import RideService
from app_base.modules.ride.domain.entities import PricingRule, VehicleCategory
from app_base.modules.ride.infra.routing_client import DiddiMapRoutingClient, RouteEstimateResult
from app_base.shared_kernel.types import GeoPoint

pytestmark = pytest.mark.unit

ORIGIN = GeoPoint(lat=5.3599, lng=-4.0083)
DESTINATION = GeoPoint(lat=5.3167, lng=-4.0333)
ROUTE = {"status": "ok", "route": {"distance_m": 10000, "duration_s": 600}}


class Calls:
    """Records what DiddiGo sent, and answers the token endpoint and the route endpoint."""

    def __init__(self, route_answers, *, token_fails_for: str | None = None) -> None:
        self.route_answers = list(route_answers)
        self.token_fails_for = token_fails_for
        self.routes: list[httpx.Request] = []
        self.scopes: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "identity.test":
            scope = parse_qs(request.content.decode())["scope"][0]
            self.scopes.append(scope)
            if scope == self.token_fails_for:
                return httpx.Response(403, json={"error": {"code": "SCOPE_NOT_GRANTED"}})
            return httpx.Response(200, json={"access_token": f"token-for-{scope}", "expires_in": 600})
        self.routes.append(request)
        return self.route_answers.pop(0) if len(self.route_answers) > 1 else self.route_answers[0]

    def body(self, index: int) -> dict:
        return json.loads(self.routes[index].content)


def build(calls: Calls, *, traffic: bool = True, traffic_scope: str | None = None) -> DiddiMapRoutingClient:
    client = DiddiMapRoutingClient(
        base_url="http://diddimap.test",
        service_client_id="diddigo-staging",
        service_client_secret="client-secret",
        service_audience="diddimap",
        service_token_url="http://identity.test/identity/v1/auth/service/token",
        traffic_enabled=traffic,
        **({"traffic_scope": traffic_scope} if traffic_scope else {}),
    )
    client._client = httpx.AsyncClient(
        transport=httpx.MockTransport(calls.handler), base_url="http://diddimap.test",
    )
    return client


def ok(traffic_duration=1500, status="ok", free_flow=1000) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            **ROUTE,
            "traffic_duration_s": traffic_duration,
            "traffic_free_flow_duration_s": free_flow,
            "traffic_status": status,
        },
    )


async def test_traffic_is_not_asked_while_the_switch_is_off() -> None:
    calls = Calls([httpx.Response(200, json=ROUTE)])

    result = await build(calls, traffic=False).estimate(ORIGIN, DESTINATION)

    assert "traffic" not in calls.body(0)
    assert calls.scopes == ["diddimap:routing:read"]
    assert (result.duration_seconds, result.traffic_status) == (600, "not_requested")


async def test_the_traffic_time_becomes_the_duration_and_the_scope_and_client_id_are_sent() -> None:
    calls = Calls([ok(1500)])

    result = await build(calls).estimate(ORIGIN, DESTINATION)

    assert calls.body(0)["traffic"] is True
    assert calls.scopes == ["diddimap:routing:read"]
    assert calls.routes[0].headers["Authorization"] == "Bearer token-for-diddimap:routing:read"
    assert calls.routes[0].headers["X-Client-ID"] == "diddigo-staging"
    assert (result.duration_seconds, result.normal_duration_seconds, result.traffic_status) == (1500, 1000, "ok")
    assert result.distance_km == 10.0


@pytest.mark.parametrize(
    "answer",
    [
        ok(None, "unavailable"),
        ok(1500, "unavailable"),
        ok(None, "ok"),  # says ok but gives no time: not trusted
        ok(1500, "ok", free_flow=None),  # no Google free-flow time: no fallback on OSRM (ticket 485)
        ok(1500, "ok", free_flow=0),
        httpx.Response(200, json=ROUTE),  # an old DiddiMap without the fields
    ],
)
async def test_without_a_usable_traffic_time_the_normal_time_is_used_and_it_is_logged(answer, caplog) -> None:
    calls = Calls([answer])

    with caplog.at_level("WARNING", logger="diddigo"):
        result = await build(calls).estimate(ORIGIN, DESTINATION)

    assert (result.duration_seconds, result.traffic_status) == (600, "unavailable")
    assert "diddimap.traffic.unavailable" in caplog.text


async def test_a_refused_traffic_call_falls_back_to_the_plain_route_then_stops_asking_for_a_while() -> None:
    calls = Calls([httpx.Response(403, json={"error": {"code": "service_scope_invalid"}}),
                   httpx.Response(200, json=ROUTE)])
    client = build(calls)

    first = await client.estimate(ORIGIN, DESTINATION)
    second = await client.estimate(ORIGIN, DESTINATION)

    assert (first.duration_seconds, second.duration_seconds) == (600, 600)
    assert [bool(calls.body(i).get("traffic")) for i in range(3)] == [True, False, False]
    # the plain route used its own scope, and the refused traffic call is not repeated in the next minute
    assert calls.scopes.count("diddimap:routing:read") == 1


async def test_a_token_refused_for_the_traffic_scope_falls_back_to_the_plain_route() -> None:
    # Only possible when the traffic scope is configured apart from the plain route scope.
    calls = Calls([httpx.Response(200, json=ROUTE)], token_fails_for="diddimap:routing:traffic")

    result = await build(calls, traffic_scope="diddimap:routing:traffic").estimate(ORIGIN, DESTINATION)

    assert result.duration_seconds == 600
    assert [bool(calls.body(i).get("traffic")) for i in range(len(calls.routes))] == [False]
    assert calls.scopes == ["diddimap:routing:traffic", "diddimap:routing:read"]


async def test_when_the_routing_token_is_refused_there_is_no_route_at_all() -> None:
    # Same scope for plain and traffic routes: no token, no route. Explicit error, never an invented time.
    calls = Calls([httpx.Response(200, json=ROUTE)], token_fails_for="diddimap:routing:read")

    with pytest.raises(ApiError) as exc_info:
        await build(calls).estimate(ORIGIN, DESTINATION)

    assert exc_info.value.code == "DIDDIMAP_AUTHENTICATION_FAILED"
    assert calls.routes == []


async def test_a_server_error_is_not_hidden_by_the_fallback() -> None:
    calls = Calls([httpx.Response(500, json={"error": "boom"})])

    with pytest.raises(ApiError) as exc_info:
        await build(calls).estimate(ORIGIN, DESTINATION)

    assert exc_info.value.code == "DIDDIMAP_UNAVAILABLE"


# ---- the price follows the traffic time ----------------------------------------------------------


class _Routing:
    def __init__(self, result: RouteEstimateResult) -> None:
        self.result = result

    async def estimate(self, origin, destination, profile="palh_vtc"):
        return self.result


class _Rules:
    async def find_active(self, city, vehicle_category):
        return PricingRule(
            id=uuid4(), city=city, vehicle_category=VehicleCategory.STANDARD, base_fare=Decimal("250"),
            price_per_km=Decimal("240"), price_per_min=Decimal("10"), min_fare=Decimal("0"),
        )


async def _fare(result: RouteEstimateResult) -> dict:
    service = RideService(ride_repo=None, routing=_Routing(result), pricing_rules=_Rules())
    return await service.estimate_pricing(ORIGIN, DESTINATION, "standard")


async def test_the_duration_part_of_the_price_uses_the_traffic_time() -> None:
    normal = await _fare(RouteEstimateResult(distance_km=10.0, duration_seconds=600))
    traffic = await _fare(
        RouteEstimateResult(distance_km=10.0, duration_seconds=1500, normal_duration_seconds=600, traffic_status="ok")
    )

    assert normal["duration_seconds"] == 600 and traffic["duration_seconds"] == 1500
    assert traffic["duration_fare"] - normal["duration_fare"] == 150  # 15 extra minutes x 10 XOF
    assert traffic["estimated_fare"] > normal["estimated_fare"]
