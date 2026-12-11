"""DiddiMap/AbidjanMaps HTTP adapter.

DiddiMap is the single provider of geographic truth for DiddiGo: route
distance, duration, and place search. If DiddiMap is unavailable or returns an
unexpected payload, this adapter raises an ApiError. It must never fabricate a
silent fallback distance, duration, or geocode result.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal

import httpx

from app_base.core.error_codes import ErrorCode
from app_base.core.errors import ApiError
from app_base.core.observability import log_event
from app_base.shared_kernel.contracts.routing import GeoPoint, RouteTracePoint
from app_base.shared_kernel.types import GeoPoint as _GeoPoint

logger = logging.getLogger(__name__)

# Business profile kept for DiddiGo callers. AbidjanMaps staging currently
# supports "car", so we translate until it exposes a dedicated VTC profile.
DEFAULT_PROFILE = "palh_vtc"
DEFAULT_TIMEOUT_SECONDS = 3.0
# Ticket 398: an address is optional, so waiting for it must stay short.
REVERSE_GEOCODE_TIMEOUT_SECONDS = 1.5
ROUTE_READ_SCOPE = "diddimap:routes:read"
PLACES_READ_SCOPE = "diddimap:places:read"
TRACE_WRITE_SCOPE = "diddimap:map-traces:write"
TRACE_ANALYZE_SCOPE = "diddimap:map-traces:analyze"
# Scope names are the ones DiddiFreeID grants (ticket 396, 2026-12-10).
ROUTE_READ_SCOPE = "diddimap:routing:read"
# Ticket 395 (DiddiMap tickets 380 and 387): `traffic=true` needs this scope and `X-Client-ID`.
TRAFFIC_SCOPE = "diddimap:routing:read"
# After a refused or failed traffic call, stop asking for traffic this long (plain routes still work).
_TRAFFIC_BACKOFF_SECONDS = 60
PLACES_READ_SCOPE = "diddimap:geocoding:read"
TRACE_WRITE_SCOPE = "diddimap:traces:write"
# No separate analyze scope exists (ticket 396): the analyze call uses the traces write scope.
TRACE_ANALYZE_SCOPE = TRACE_WRITE_SCOPE


@dataclass(frozen=True)
class RouteEstimateResult:
    """`duration_seconds` is what callers price and rank with: the traffic time when DiddiMap gave
    one (`traffic_status == "ok"`), the normal time otherwise."""

    distance_km: float
    duration_seconds: int
    normal_duration_seconds: int | None = None
    traffic_status: str = "not_requested"  # not_requested | ok | unavailable

    @property
    def is_usable(self) -> bool:
        return self.distance_km > 0


@dataclass(frozen=True)
class GeocodeResultItem:
    label: str
    point: _GeoPoint


@dataclass(frozen=True)
class ReverseAddressResult:
    formatted: str
    precision: str


@dataclass(frozen=True)
class RouteTraceAnalysisResult:
    actual_distance_km: Decimal | None
    actual_duration_seconds: int | None
    usable_for_scoring: bool = True
    recommendation: str | None = None
    quality_label: str | None = None
    quality_score: Decimal | None = None
    points_count: int | None = None
    usable_points_count: int | None = None


class _TrafficRefusedError(Exception):
    """DiddiMap answered 401/403 to a traffic request (token missing, wrong scope or inactive)."""

    def __init__(self, status_code: int) -> None:
        super().__init__(f"traffic refused: {status_code}")
        self.status_code = status_code


@dataclass
class DiddiMapRoutingClient:
    base_url: str
    access_token: str | None = None
    service_client_id: str | None = None
    service_token: str | None = None
    service_client_secret: str | None = None
    service_audience: str = "diddimap"
    service_token_url: str | None = None
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    traffic_enabled: bool = False
    traffic_scope: str = TRAFFIC_SCOPE
    _traffic_suspended_until: float = field(default=0.0, init=False, repr=False)
    _client: httpx.AsyncClient | None = field(default=None, init=False, repr=False)
    _service_tokens: dict[str, tuple[str, float]] = field(default_factory=dict, init=False, repr=False)
    _token_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self.base_url.rstrip("/"),
                timeout=self.timeout_seconds,
            )
        return self._client

    @property
    def _s2s_configured(self) -> bool:
        return bool(
            self.service_client_id
            and self.service_client_secret
            and self.service_token_url
            and self.service_audience
        )

    async def _auth_headers(self, scope: str) -> dict[str, str]:
        headers: dict[str, str] = {}  # X-Request-ID is added by the httpx hook (P4)
        if self._s2s_configured:
            headers["Authorization"] = f"Bearer {await self._service_access_token(scope)}"
            headers["X-Client-ID"] = str(self.service_client_id)
            return headers
        if self.service_token:
            headers["Authorization"] = f"Bearer {self.service_token}"
            if self.service_client_id:
                headers["X-Client-ID"] = self.service_client_id
            return headers
        if self.access_token:
            headers["Authorization"] = f"Bearer {self.access_token}"
        return headers

    def _trace_path(self, path: str) -> str:
        if self._s2s_configured or self.service_token:
            return f"/api/v1/integrations/diddigo{path}"
        return f"/api/v1{path}"

    async def _service_access_token(self, scope: str) -> str:
        now = time.monotonic()
        cached = self._service_tokens.get(scope)
        if cached and now < cached[1]:
            return cached[0]

        async with self._token_lock:
            now = time.monotonic()
            cached = self._service_tokens.get(scope)
            if cached and now < cached[1]:
                return cached[0]
            try:
                response = await self._http().post(
                    str(self.service_token_url),
                    headers={"X-Client-ID": str(self.service_client_id)},
                    data={
                        "grant_type": "client_credentials",
                        "client_id": self.service_client_id,
                        "client_secret": self.service_client_secret,
                        "audience": self.service_audience,
                        "scope": scope,
                    },
                )
                response.raise_for_status()
                payload = response.json()
                token = payload["access_token"]
                if not isinstance(token, str) or not token:
                    raise ValueError("DiddiFreeID token response has no access_token")
                expires_in = max(int(payload.get("expires_in", 600)), 1)
            except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
                log_event(
                    "diddimap.service_token.failed",
                    level="error",
                    scope=scope,
                    error_type=type(exc).__name__,
                )
                raise ApiError(
                    502,
                    ErrorCode.DIDDIMAP_AUTHENTICATION_FAILED,
                    "Impossible d'authentifier DiddiGo aupres de DiddiMap.",
                ) from exc

            self._service_tokens[scope] = (
                token,
                time.monotonic() + max(expires_in - 30, 1),
            )
            log_event("diddimap.service_token.acquired", scope=scope, expires_in=expires_in)
            return token

    async def estimate(
        self,
        origin: GeoPoint,
        destination: GeoPoint,
        profile: str = DEFAULT_PROFILE,
    ) -> RouteEstimateResult:
        request_payload = {
            "profile": _abidjanmaps_profile(profile),
            "start": {"lat": origin.lat, "lng": origin.lng},
            "end": {"lat": destination.lat, "lng": destination.lng},
        }
        if self.traffic_enabled and time.monotonic() >= self._traffic_suspended_until:
            result = await self._estimate_with_traffic(request_payload)
            if result is not None:
                return result
        payload = await self._post_route(request_payload, await self._auth_headers(ROUTE_READ_SCOPE))
        return self._parse_route(payload)

    async def _estimate_with_traffic(self, request_payload: dict) -> RouteEstimateResult | None:
        """The route with its traffic time, or None when traffic cannot be had right now (token
        failed, refused): the caller then asks for the plain route. Never invents a time."""
        try:
            headers = await self._auth_headers(self.traffic_scope)
            payload = await self._post_route({**request_payload, "traffic": True}, headers)
        except _TrafficRefusedError as exc:
            self._suspend_traffic(f"refused_{exc.status_code}")
            return None
        except ApiError as exc:
            if exc.code != ErrorCode.DIDDIMAP_AUTHENTICATION_FAILED:
                raise
            self._suspend_traffic("token_failed")
            return None
        return self._with_traffic(self._parse_route(payload), payload)

    def _suspend_traffic(self, reason: str) -> None:
        self._traffic_suspended_until = time.monotonic() + _TRAFFIC_BACKOFF_SECONDS
        log_event(
            "diddimap.traffic.unavailable",
            level="warning",
            reason=reason,
            retry_after_seconds=_TRAFFIC_BACKOFF_SECONDS,
        )

    @staticmethod
    def _with_traffic(result: RouteEstimateResult, payload: object) -> RouteEstimateResult:
        data = payload if isinstance(payload, dict) else {}
        traffic_duration = data.get("traffic_duration_s")
        # Google time WITHOUT traffic, same route and same call (ticket 485). The jam ratio is
        # Google vs Google. Never the OSRM duration: OSRM is ~35% optimistic and made every
        # ratio look like a jam. No free-flow time means no usable traffic, not "no jam".
        free_flow = data.get("traffic_free_flow_duration_s")
        if data.get("traffic_status") == "ok" and isinstance(traffic_duration, int | float) and traffic_duration > 0:
            if isinstance(free_flow, int | float) and free_flow > 0:
                return replace(
                    result,
                    duration_seconds=int(traffic_duration),
                    normal_duration_seconds=int(free_flow),
                    traffic_status="ok",
                )
            log_event("diddimap.traffic.unavailable", level="warning", reason="free_flow_missing")
            return replace(result, traffic_status="unavailable")
        log_event(
            "diddimap.traffic.unavailable",
            level="warning",
            reason=str(data.get("traffic_status") or "missing"),
        )
        return replace(result, traffic_status="unavailable")

    async def _post_route(self, request_payload: dict, headers: dict[str, str]) -> object:
        started = time.perf_counter()
        try:
            response = await self._http().post("/api/v1/route", json=request_payload, headers=headers)
            if request_payload.get("traffic") and response.status_code in (401, 403):
                raise _TrafficRefusedError(response.status_code)
            response.raise_for_status()
            payload = response.json()
        except httpx.HTTPError as exc:
            logger.exception("DiddiMap route unavailable: %s", exc)
            log_event(
                "diddimap.request.failed",
                level="error",
                path="/api/v1/route",
                operation="route",
                duration_ms=_duration_ms(started),
                error=str(exc),
            )
            raise ApiError(503, "DIDDIMAP_UNAVAILABLE", "Service geographique indisponible.") from exc
        except ValueError as exc:
            logger.exception("DiddiMap route returned invalid JSON: %s", exc)
            log_event(
                "diddimap.request.failed",
                level="error",
                path="/api/v1/route",
                operation="route",
                duration_ms=_duration_ms(started),
                error="invalid_json",
            )
            raise ApiError(502, "DIDDIMAP_INVALID_RESPONSE", "Reponse geographique invalide.") from exc

        result = self._parse_route(payload)
        log_event(
            "diddimap.request.succeeded",
            path="/api/v1/route",
            operation="route",
            duration_ms=_duration_ms(started),
            distance_km=result.distance_km,
            duration_seconds=result.duration_seconds,
            traffic_requested=bool(request_payload.get("traffic")),
        )
        return payload

    async def geocode(
        self,
        query: str,
        bias: GeoPoint | None = None,
        limit: int | None = None,
    ) -> list[GeocodeResultItem]:
        params: dict[str, str] = {"q": query}
        if bias is not None:
            params["bias_lat"] = str(bias.lat)
            params["bias_lng"] = str(bias.lng)
        if limit is not None:
            params["limit"] = str(limit)
        started = time.perf_counter()
        try:
            response = await self._http().get(
                "/api/v1/geocoding/search",
                params=params,
                headers=await self._auth_headers(PLACES_READ_SCOPE),
            )
            response.raise_for_status()
            payload = response.json()
        except httpx.HTTPError as exc:
            logger.exception("DiddiMap geocoding unavailable: %s", exc)
            log_event(
                "diddimap.request.failed",
                level="error",
                path="/api/v1/geocoding/search",
                operation="geocode",
                duration_ms=_duration_ms(started),
                error=str(exc),
            )
            raise ApiError(503, "DIDDIMAP_UNAVAILABLE", "Service geographique indisponible.") from exc
        except ValueError as exc:
            logger.exception("DiddiMap geocoding returned invalid JSON: %s", exc)
            log_event(
                "diddimap.request.failed",
                level="error",
                path="/api/v1/geocoding/search",
                operation="geocode",
                duration_ms=_duration_ms(started),
                error="invalid_json",
            )
            raise ApiError(502, "DIDDIMAP_INVALID_RESPONSE", "Reponse geographique invalide.") from exc

        results = self._parse_geocode(payload)
        log_event(
            "diddimap.request.succeeded",
            path="/api/v1/geocoding/search",
            operation="geocode",
            duration_ms=_duration_ms(started),
            results_count=len(results),
        )
        return results

    async def start_trace(
        self,
        *,
        start: GeoPoint,
        end: GeoPoint,
        planned_distance_km: Decimal | None,
        planned_duration_seconds: int | None,
        profile: str = DEFAULT_PROFILE,
        source_ride_id: str | None = None,
    ) -> str:
        payload = {
            "source_service": "diddigo",
            "start": {"lng": start.lng, "lat": start.lat},
            "end": {"lng": end.lng, "lat": end.lat},
            "profile": _abidjanmaps_profile(profile),
            "source_ride_id": source_ride_id,
            "planned_distance_m": _km_to_meters(planned_distance_km),
            "planned_duration_s": planned_duration_seconds,
        }
        payload = {key: value for key, value in payload.items() if value is not None}
        response_payload = await self._post_json(
            self._trace_path("/map-traces/start"),
            payload,
            scope=TRACE_WRITE_SCOPE,
            unavailable_message="DiddiMap trace start unavailable",
        )
        trace_id = response_payload.get("id") if isinstance(response_payload, dict) else None
        if trace_id is None:
            logger.error("DiddiMap trace start returned unrecognised payload: %r", response_payload)
            raise ApiError(502, "DIDDIMAP_INVALID_RESPONSE", "Trace DiddiMap invalide.")
        return str(trace_id)

    async def append_trace_positions(self, trace_id: str, points: list[RouteTracePoint]) -> None:
        if not points:
            return
        payload = {
            "positions": [
                {
                    "lat": point.location.lat,
                    "lng": point.location.lng,
                    "accuracy_m": float(point.accuracy_m) if point.accuracy_m is not None else None,
                    "speed_mps": float(point.speed_kmh) / 3.6 if point.speed_kmh is not None else None,
                    "recorded_at": _iso(point.recorded_at),
                }
                for point in points
            ]
        }
        for position in payload["positions"]:
            for key in [key for key, value in position.items() if value is None]:
                del position[key]
        await self._post_json(
            self._trace_path(f"/map-traces/{trace_id}/positions"),
            payload,
            scope=TRACE_WRITE_SCOPE,
            unavailable_message="DiddiMap trace positions unavailable",
            tolerated_conflict_codes={"trace_already_finished", "trace_not_accepting_positions"},
        )

    async def finish_trace(self, trace_id: str, *, finished_at: datetime) -> None:
        await self._post_json(
            self._trace_path(f"/map-traces/{trace_id}/finish"),
            {"finished_at": _iso(finished_at)},
            scope=TRACE_WRITE_SCOPE,
            unavailable_message="DiddiMap trace finish unavailable",
            tolerated_conflict_codes={"trace_already_finished"},
        )

    async def analyze_trace(self, trace_id: str) -> RouteTraceAnalysisResult:
        payload = await self._post_json(
            self._trace_path(f"/map-traces/{trace_id}/analyze"),
            {},
            scope=TRACE_ANALYZE_SCOPE,
            unavailable_message="DiddiMap trace analyze unavailable",
        )
        if not isinstance(payload, dict):
            logger.error("DiddiMap trace analyze returned non-object payload: %r", payload)
            raise ApiError(502, "DIDDIMAP_INVALID_RESPONSE", "Analyse DiddiMap invalide.")
        recommendation = _optional_string(payload.get("recommendation"))
        quality_label = _optional_string(payload.get("quality_label"))
        quality_score = _optional_decimal(payload.get("quality_score"))
        points_count = _optional_int(payload.get("points_count"))
        usable_points_count = _optional_int(payload.get("usable_points_count"))
        try:
            actual_distance_m = Decimal(str(payload["actual_distance_m"]))
            actual_duration_seconds = int(payload["actual_duration_s"])
        except (KeyError, TypeError, ValueError) as exc:
            logger.exception("DiddiMap trace analyze sent invalid metrics: %r", payload)
            raise ApiError(502, "DIDDIMAP_INVALID_RESPONSE", "Metriques DiddiMap invalides.") from exc
        if recommendation == "ignore_for_scoring":
            return RouteTraceAnalysisResult(
                actual_distance_km=None,
                actual_duration_seconds=None,
                usable_for_scoring=False,
                recommendation=recommendation,
                quality_label=quality_label,
                quality_score=quality_score,
                points_count=points_count,
                usable_points_count=usable_points_count,
            )
        if actual_distance_m <= 0 or actual_duration_seconds <= 0:
            logger.error("DiddiMap trace analyze sent unusable metrics: %r", payload)
            raise ApiError(502, "DIDDIMAP_INVALID_RESPONSE", "Metriques DiddiMap inutilisables.")
        return RouteTraceAnalysisResult(
            actual_distance_km=actual_distance_m / Decimal(1000),
            actual_duration_seconds=actual_duration_seconds,
            recommendation=recommendation,
            quality_label=quality_label,
            quality_score=quality_score,
            points_count=points_count,
            usable_points_count=usable_points_count,
        )

    async def _post_json(
        self,
        path: str,
        payload: dict,
        *,
        scope: str,
        unavailable_message: str,
        tolerated_conflict_codes: set[str] | None = None,
    ) -> object:
        started = time.perf_counter()
        try:
            response = await self._http().post(
                path,
                json=payload,
                headers=await self._auth_headers(scope),
            )
            response.raise_for_status()
            result = response.json()
            log_event(
                "diddimap.request.succeeded",
                path=path,
                operation=_operation_from_path(path),
                duration_ms=_duration_ms(started),
            )
            return result
        except httpx.HTTPStatusError as exc:
            provider_code = _provider_error_code(exc.response)
            if exc.response.status_code == 409 and provider_code in (tolerated_conflict_codes or set()):
                log_event(
                    "diddimap.request.conflict_tolerated",
                    level="warning",
                    path=path,
                    operation=_operation_from_path(path),
                    duration_ms=_duration_ms(started),
                    provider_code=provider_code,
                )
                return {"provider_code": provider_code, "idempotent": True}
            if exc.response.status_code in {401, 403}:
                logger.error(
                    "%s: provider authentication rejected status=%s code=%s",
                    unavailable_message,
                    exc.response.status_code,
                    provider_code,
                )
                log_event(
                    "diddimap.authentication.failed",
                    level="error",
                    path=path,
                    operation=_operation_from_path(path),
                    duration_ms=_duration_ms(started),
                    provider_status_code=exc.response.status_code,
                    provider_code=provider_code,
                )
                raise ApiError(
                    502,
                    ErrorCode.DIDDIMAP_AUTHENTICATION_FAILED,
                    "Authentification du service geographique refusee.",
                    {
                        "provider_status_code": exc.response.status_code,
                        "provider_code": provider_code,
                    },
                ) from exc
            logger.warning("%s: status=%s code=%s", unavailable_message, exc.response.status_code, provider_code)
            log_event(
                "diddimap.request.rejected",
                level="warning",
                path=path,
                operation=_operation_from_path(path),
                duration_ms=_duration_ms(started),
                status_code=exc.response.status_code,
                provider_code=provider_code,
            )
            raise ApiError(
                exc.response.status_code,
                ErrorCode.DIDDIMAP_BUSINESS_ERROR,
                "DiddiMap a refuse l'operation.",
                {"provider_code": provider_code},
            ) from exc
        except httpx.RequestError as exc:
            logger.exception("%s: %s", unavailable_message, exc)
            log_event(
                "diddimap.request.failed",
                level="error",
                path=path,
                operation=_operation_from_path(path),
                duration_ms=_duration_ms(started),
                error=str(exc),
            )
            raise ApiError(503, "DIDDIMAP_UNAVAILABLE", "Service geographique indisponible.") from exc
        except ValueError as exc:
            logger.exception("DiddiMap returned invalid JSON for %s: %s", path, exc)
            log_event(
                "diddimap.request.failed",
                level="error",
                path=path,
                operation=_operation_from_path(path),
                duration_ms=_duration_ms(started),
                error="invalid_json",
            )
            raise ApiError(502, "DIDDIMAP_INVALID_RESPONSE", "Reponse geographique invalide.") from exc

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    @staticmethod
    def _parse_route(payload: object) -> RouteEstimateResult:
        if not isinstance(payload, dict):
            logger.error("DiddiMap route returned non-object payload: %r", payload)
            raise ApiError(502, "DIDDIMAP_INVALID_RESPONSE", "Format route DiddiMap non reconnu.")

        if "distance_km" in payload:
            try:
                return RouteEstimateResult(
                    distance_km=float(payload["distance_km"]),
                    duration_seconds=int(payload.get("duration_seconds", 0)),
                )
            except (TypeError, ValueError) as exc:
                logger.exception("DiddiMap route sent invalid distance/duration: %r", payload)
                raise ApiError(502, "DIDDIMAP_INVALID_RESPONSE", "Distance ou duree DiddiMap invalide.") from exc

        route = payload.get("route")
        if isinstance(route, dict):
            try:
                return RouteEstimateResult(
                    distance_km=float(route["distance_m"]) / 1000.0,
                    duration_seconds=int(float(route["duration_s"])),
                )
            except (KeyError, TypeError, ValueError) as exc:
                logger.exception("DiddiMap route sent invalid AbidjanMaps route: %r", route)
                raise ApiError(502, "DIDDIMAP_INVALID_RESPONSE", "Route DiddiMap invalide.") from exc

        routes = payload.get("routes")
        if isinstance(routes, list) and routes and isinstance(routes[0], dict):
            first = routes[0]
            try:
                return RouteEstimateResult(
                    distance_km=float(first["distance"]) / 1000.0,
                    duration_seconds=int(float(first["duration"])),
                )
            except (KeyError, TypeError, ValueError) as exc:
                logger.exception("DiddiMap route sent invalid OSRM route: %r", first)
                raise ApiError(502, "DIDDIMAP_INVALID_RESPONSE", "Route DiddiMap invalide.") from exc

        logger.error("DiddiMap route returned unrecognised payload: %r", payload)
        raise ApiError(502, "DIDDIMAP_INVALID_RESPONSE", "Format route DiddiMap non reconnu.")

    async def reverse_geocode(self, point: _GeoPoint) -> ReverseAddressResult | None:
        """The address of a point (DiddiMap ticket 389, public endpoint, no token), or None.

        An address is optional data: any failure (network, timeout, bad answer) is logged and
        answered with None, never raised, so it can never block a quote.
        """
        started = time.perf_counter()
        try:
            response = await self._http().get(
                "/api/v1/geocoding/reverse",
                params={"lat": str(point.lat), "lng": str(point.lng), "radius_m": "100", "limit": "1"},
                timeout=REVERSE_GEOCODE_TIMEOUT_SECONDS,
            )
            response.raise_for_status()
            address = response.json().get("address")
            formatted = str(address.get("formatted") or "").strip()
            precision = str(address.get("precision") or "none")
        except (httpx.HTTPError, ValueError, AttributeError, TypeError) as exc:
            log_event(
                "diddimap.reverse_geocode.failed",
                level="warning",
                duration_ms=_duration_ms(started),
                error_type=type(exc).__name__,
            )
            return None
        if not formatted:
            return None
        return ReverseAddressResult(formatted=formatted, precision=precision)

    @staticmethod
    def _parse_geocode(payload: object) -> list[GeocodeResultItem]:
        raw = payload.get("results") if isinstance(payload, dict) else payload
        if not isinstance(raw, list):
            logger.error("DiddiMap geocoding returned unrecognised payload: %r", payload)
            raise ApiError(502, "DIDDIMAP_INVALID_RESPONSE", "Format geocodage DiddiMap non reconnu.")

        results: list[GeocodeResultItem] = []
        for item in raw:
            if not isinstance(item, dict):
                logger.warning("Skipping malformed DiddiMap geocode item: %r", item)
                continue
            location = item.get("location") if isinstance(item.get("location"), dict) else item
            try:
                results.append(
                    GeocodeResultItem(
                        label=str(item.get("label") or item.get("name") or ""),
                        point=_GeoPoint(lat=float(location["lat"]), lng=float(location["lng"])),
                    )
                )
            except (KeyError, TypeError, ValueError):
                logger.warning("Skipping malformed DiddiMap geocode item: %r", item)
        return results


def _provider_error_code(response: httpx.Response) -> str | None:
    try:
        payload = response.json()
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    error = payload.get("error")
    if isinstance(error, dict) and isinstance(error.get("code"), str):
        return error["code"]
    detail = payload.get("detail")
    if isinstance(detail, dict) and isinstance(detail.get("code"), str):
        return detail["code"]
    code = payload.get("code")
    return code if isinstance(code, str) else None


def _optional_string(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _optional_decimal(value: object) -> Decimal | None:
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except (TypeError, ValueError):
        return None


def _optional_int(value: object) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _abidjanmaps_profile(profile: str) -> str:
    if profile == DEFAULT_PROFILE:
        return "car"
    return profile


def _km_to_meters(distance_km: Decimal | None) -> int | None:
    if distance_km is None:
        return None
    return int(round(float(distance_km * Decimal(1000))))


def _iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _duration_ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000, 2)


def _operation_from_path(path: str) -> str:
    if "map-traces" in path:
        return "trace"
    return path.strip("/").replace("/", ".")
