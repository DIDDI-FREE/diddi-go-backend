"""WebSocket endpoint — one multiplexed socket per app session.

API contract §4: clients connect once to `/v1/ws?token=<access_token>` and
everything is dispatched on `event.type`, rather than opening a socket per
channel. The server never replays missed events — after a reconnect the
client re-reads `GET /rides/{id}` to resynchronise.

Events, server → passenger:
    ride.status_changed    {ride_id, status, at}
    ride.driver_location   {ride_id, location, heading, at}
    ride.no_driver_found   {ride_id}

Events, server → driver:
    ride.new_request       {ride_id, pickup, dropoff_address, vehicle_category,
                            comfort_level, payment_method, expires_in_seconds}

Events, client → server:
    driver.location_push   {location: {lat, lng}, heading, speed_kmh, ride_id}
    ride.subscribe         {ride_id}   — passenger follows one ride

Dispatching a `ride.new_request` to drivers belongs to the matching engine,
which is deferred (architecture doc §7 step 3). `ConnectionManager` already
exposes the send methods that engine will call.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect
from redis.exceptions import RedisError

from app_base.core.database import async_session_factory
from app_base.core.errors import ApiError
from app_base.core.identity import (
    decode_identity_access_token,
    identity_mode_enabled,
    user_id_from_identity_payload,
)
from app_base.core.observability import log_event
from app_base.core.security import decode_token, user_id_from_token
from app_base.core.settings import settings
from app_base.modules.ride.application.services import RideService
from app_base.modules.ride.domain.entities import DriverStatus, RideStatus
from app_base.modules.ride.infra.repositories import (
    SqlAlchemyDriverProfileRepository,
    SqlAlchemyRideRepository,
)
from app_base.shared_kernel.types import GeoPoint

# Uvicorn wires this logger to the Docker console.
logger = logging.getLogger("uvicorn.error")

router = APIRouter(tags=["ride-ws"])

# Close codes (RFC 6455 application range).
WS_UNAUTHORIZED = 4401
WS_TRY_AGAIN_LATER = 1013


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


class ConnectionManager:
    """Tracks live sockets so the server can address a specific passenger,
    driver, or everyone watching one ride.

    Kept in process memory: correct for the single-process deployment the
    architecture doc specifies today. When a second app instance appears,
    this becomes a Redis pub/sub fan-out — the call sites stay identical.
    """

    def __init__(self) -> None:
        self._by_user: dict[UUID, set[WebSocket]] = defaultdict(set)
        self._by_ride: dict[UUID, set[WebSocket]] = defaultdict(set)
        self._sockets: dict[WebSocket, UUID] = {}

    async def connect(self, websocket: WebSocket, user_id: UUID) -> None:
        await websocket.accept()
        self._by_user[user_id].add(websocket)
        self._sockets[websocket] = user_id

    def disconnect(self, websocket: WebSocket) -> None:
        user_id = self._sockets.pop(websocket, None)
        if user_id is not None:
            self._by_user[user_id].discard(websocket)
            if not self._by_user[user_id]:
                del self._by_user[user_id]
        for ride_id, sockets in list(self._by_ride.items()):
            sockets.discard(websocket)
            if not sockets:
                del self._by_ride[ride_id]

    def subscribe_to_ride(self, websocket: WebSocket, ride_id: UUID) -> None:
        self._by_ride[ride_id].add(websocket)

    async def send_to_user(self, user_id: UUID, payload: dict[str, Any]) -> None:
        sockets = self._by_user.get(user_id, set())
        logger.info(
            "ws_send_to_user user_id=%s socket_count=%s event=%s",
            user_id,
            len(sockets),
            payload.get("event"),
        )
        log_event("ws.send_to_user", user_id=user_id, socket_count=len(sockets), ws_event=payload.get("event"))
        await self._fan_out(sockets, payload)

    async def send_to_ride(self, ride_id: UUID, payload: dict[str, Any]) -> None:
        sockets = self._by_ride.get(ride_id, set())
        logger.info(
            "ws_send_to_ride ride_id=%s socket_count=%s event=%s",
            ride_id,
            len(sockets),
            payload.get("event"),
        )
        log_event("ws.send_to_ride", ride_id=ride_id, socket_count=len(sockets), ws_event=payload.get("event"))
        await self._fan_out(sockets, payload)

    async def send_to_ride_and_users(
        self, ride_id: UUID, user_ids: Iterable[UUID], payload: dict[str, Any],
    ) -> None:
        """Everyone subscribed to the ride, plus every socket of the given users, once each.

        For events the participants must not miss even if their app never sent `ride.subscribe`
        (or reconnected since). The user ids come from the ride row, not from the caller.
        """
        sockets = set(self._by_ride.get(ride_id, set()))
        for user_id in user_ids:
            sockets |= self._by_user.get(user_id, set())
        log_event("ws.send_to_ride", ride_id=ride_id, socket_count=len(sockets), ws_event=payload.get("event"))
        await self._fan_out(sockets, payload)

    async def _fan_out(self, sockets: set[WebSocket], payload: dict[str, Any]) -> None:
        for websocket in list(sockets):
            try:
                await websocket.send_json(payload)
            except (WebSocketDisconnect, RuntimeError):
                # The peer vanished mid-send; drop it and keep serving the rest.
                self.disconnect(websocket)

    # -- typed helpers used by the service layer ----------------------------

    async def broadcast_status_changed(self, ride_id: UUID, status: str) -> None:
        await self.send_to_ride(
            ride_id,
            {"event": "ride.status_changed", "ride_id": str(ride_id), "status": status, "at": _now_iso()},
        )

    async def broadcast_driver_location(
        self, ride_id: UUID, location: GeoPoint, heading: int | None = None,
    ) -> None:
        await self.send_to_ride(
            ride_id,
            {
                "event": "ride.driver_location",
                "ride_id": str(ride_id),
                "location": {"lat": location.lat, "lng": location.lng},
                "heading": heading,
                "at": _now_iso(),
            },
        )

    async def broadcast_no_driver_found(self, ride_id: UUID) -> None:
        await self.send_to_ride(
            ride_id, {"event": "ride.no_driver_found", "ride_id": str(ride_id)},
        )

    async def send_new_request(self, driver_user_id: UUID, payload: dict[str, Any]) -> None:
        """Used by the matching engine (deferred) to offer a ride to a driver."""
        logger.info(
            "ws_send_new_request driver_user_id=%s ride_id=%s socket_count=%s",
            driver_user_id,
            payload.get("ride_id"),
            len(self._by_user.get(driver_user_id, set())),
        )
        log_event(
            "ws.ride_offer.sent",
            driver_user_id=driver_user_id,
            ride_id=payload.get("ride_id"),
            socket_count=len(self._by_user.get(driver_user_id, set())),
        )
        await self.send_to_user(driver_user_id, {"event": "ride.new_request", **payload})

    async def broadcast_waiting_changed(self, ride_id: UUID, payload: dict[str, Any]) -> None:
        await self.send_to_ride(
            ride_id,
            {"event": "ride.waiting_changed", **payload, "at": _now_iso()},
        )

    async def broadcast_supplement_changed(self, ride_id: UUID, payload: dict[str, Any]) -> None:
        await self.send_to_ride(
            ride_id,
            {"event": "ride.supplement_changed", "supplement": payload, "at": _now_iso()},
        )

    async def broadcast_destination_changed(
        self, ride_id: UUID, payload: dict[str, Any], *, user_ids: Iterable[UUID] = (),
    ) -> None:
        """New destination of the ride (ticket 316). No money here: the app re-reads the ride for the price."""
        await self.send_to_ride_and_users(
            ride_id,
            user_ids,
            {"event": "ride.destination_changed", "ride_id": str(ride_id), **payload, "at": _now_iso()},
        )

    async def broadcast_stop_added(
        self,
        ride_id: UUID,
        payload: dict[str, Any],
        *,
        user_ids: Iterable[UUID] = (),
        route: dict[str, Any] | None = None,
    ) -> None:
        """A stop was added (tickets 328). `route` has the new distance and duration, never money."""
        await self.send_to_ride_and_users(
            ride_id,
            user_ids,
            {"event": "ride.stop_added", "ride_id": str(ride_id), "stop": payload, **(route or {}), "at": _now_iso()},
        )

    async def broadcast_wallet_changed(self, user_id: UUID, reason: str) -> None:
        """The driver's wallet moved (ticket 340). No amount here: the app re-reads `GET /v1/drivers/me/wallet`."""
        await self.send_to_user(user_id, {"event": "wallet.changed", "reason": reason, "at": _now_iso()})


manager = ConnectionManager()


@router.get("/ws", status_code=426)
def websocket_upgrade_required() -> dict[str, Any]:
    """Helpful diagnostic when a proxy/client sends plain HTTP to the socket.

    A proper WebSocket request reaches `websocket_endpoint`; a normal GET would
    otherwise be a confusing 404 because HTTP and WebSocket routes are distinct
    ASGI scopes.
    """
    return {
        "code": "WEBSOCKET_UPGRADE_REQUIRED",
        "message": "Use ws:// or wss:// with an Upgrade: websocket handshake.",
        "path": "/v1/ws?token=<access_token>",
    }


@router.websocket("/ws")
async def websocket_endpoint(
    websocket: WebSocket,
    token: str | None = Query(default=None),
) -> None:
    """Single multiplexed socket. The access token arrives as a query
    parameter because browsers cannot set headers on a WebSocket handshake."""
    if not token:
        await websocket.close(code=WS_UNAUTHORIZED, reason="Missing token")
        return
    try:
        user_id, role = _decode_ws_access_token(token)
    except ApiError as exc:
        logger.warning(
            "ws_auth_failed client_ip=%s code=%s path=%s",
            _ws_client_ip(websocket),
            exc.code,
            websocket.url.path,
        )
        log_event("ws.auth_failed", level="warning", client_ip=_ws_client_ip(websocket), error_code=exc.code)
        await websocket.close(code=WS_UNAUTHORIZED, reason=exc.code)
        return

    connection_id = str(uuid4())
    await manager.connect(websocket, user_id)
    logger.info(
        "ws_connected connection_id=%s user_id=%s role=%s client_ip=%s path=%s",
        connection_id,
        user_id,
        role,
        _ws_client_ip(websocket),
        websocket.url.path,
    )
    log_event(
        "ws.connected",
        connection_id=connection_id,
        user_id=user_id,
        role=role,
        client_ip=_ws_client_ip(websocket),
        path=websocket.url.path,
    )

    # The driver location service lives on app.state (mounted by the lifespan).
    locations = getattr(websocket.app.state, "driver_locations", None)

    try:
        while True:
            message = await websocket.receive_json()
            await _handle_message(websocket, message, user_id=user_id, role=role, locations=locations)
    except WebSocketDisconnect:
        logger.info("ws_disconnected connection_id=%s user_id=%s role=%s", connection_id, user_id, role)
        log_event("ws.disconnected", connection_id=connection_id, user_id=user_id, role=role)
    except RedisError as exc:
        logger.warning(
            "ws_cache_unavailable connection_id=%s user_id=%s role=%s error=%s",
            connection_id,
            user_id,
            role,
            type(exc).__name__,
        )
        log_event(
            "ws.cache_unavailable",
            level="error",
            connection_id=connection_id,
            user_id=user_id,
            role=role,
            error_type=type(exc).__name__,
        )
        await websocket.send_json({"event": "error", "code": "CACHE_UNAVAILABLE", "retryable": True})
        await websocket.close(code=WS_TRY_AGAIN_LATER, reason="CACHE_UNAVAILABLE")
    except Exception:
        logger.exception("ws_failed connection_id=%s user_id=%s role=%s", connection_id, user_id, role)
        log_event("ws.failed", level="error", connection_id=connection_id, user_id=user_id, role=role)
    finally:
        if role == "driver" and locations is not None:
            try:
                await locations.go_offline(user_id)
            except RedisError:
                log_event(
                    "ws.offline_cleanup.skipped",
                    level="warning",
                    connection_id=connection_id,
                    user_id=user_id,
                    reason="cache_unavailable",
                )
        manager.disconnect(websocket)


def _decode_ws_access_token(token: str) -> tuple[UUID, str]:
    if identity_mode_enabled():
        payload = decode_identity_access_token(token)
        return user_id_from_identity_payload(payload), _normalise_role(payload.get("role"))

    payload = decode_token(token, expected_typ="access")
    return user_id_from_token(payload), _normalise_role(payload.get("role"))


def _normalise_role(role: object) -> str:
    return "passenger" if role in {None, "user"} else str(role)


async def _handle_message(
    websocket: WebSocket,
    message: Any,
    *,
    user_id: UUID,
    role: str,
    locations: Any,
) -> None:
    if not isinstance(message, dict):
        await websocket.send_json({"event": "error", "code": "MALFORMED_MESSAGE"})
        return

    event = message.get("event")

    if event == "ping":
        # This is a transport-health signal only. It neither persists state
        # nor proves that missed business events can be replayed.
        await websocket.send_json({"event": "pong", "at": _now_iso()})
        return

    if event == "driver.location_push":
        if role not in {"admin", "driver"} and not await _has_active_driver_profile(user_id):
            await websocket.send_json({"event": "error", "code": "FORBIDDEN_ROLE"})
            return
        location = _parse_location(message.get("location"))
        if location is None:
            await websocket.send_json({"event": "error", "code": "INVALID_LOCATION"})
            return
        if locations is not None:
            speed_kmh = _parse_speed(message.get("speed_kmh"))
            await locations.update_position(user_id, location, speed_kmh=speed_kmh)
            if speed_kmh is not None and speed_kmh > settings.waiting_stationary_speed_threshold_kmh:
                await _stop_waiting_if_vehicle_moves(user_id, speed_kmh)
        ride_id = message.get("ride_id")
        if ride_id:
            try:
                parsed_ride_id = UUID(str(ride_id))
            except ValueError:
                await websocket.send_json({"event": "error", "code": "INVALID_RIDE_ID"})
                return
            if not await _can_access_ride(
                parsed_ride_id, user_id=user_id, role=role, assigned_driver_required=True,
            ):
                await websocket.send_json({"event": "error", "code": "RIDE_NOT_OWNED_BY_USER"})
                log_event(
                    "ws.ride_location.denied",
                    level="warning",
                    user_id=user_id,
                    role=role,
                    ride_id=parsed_ride_id,
                )
                return
            await manager.broadcast_driver_location(
                parsed_ride_id, location, message.get("heading"),
            )
        await websocket.send_json({"event": "ack", "received_event": event})
        logger.info("ws_driver_location_push user_id=%s ride_id=%s", user_id, ride_id)
        log_event("ws.driver_location.received", user_id=user_id, ride_id=ride_id, role=role)
        return

    if event == "ride.subscribe":
        try:
            ride_id = UUID(str(message.get("ride_id")))
        except (TypeError, ValueError):
            await websocket.send_json({"event": "error", "code": "INVALID_RIDE_ID"})
            return
        if not await _can_access_ride(ride_id, user_id=user_id, role=role):
            await websocket.send_json({"event": "error", "code": "RIDE_NOT_OWNED_BY_USER"})
            log_event(
                "ws.ride_subscribe.denied",
                level="warning",
                user_id=user_id,
                role=role,
                ride_id=ride_id,
            )
            return
        manager.subscribe_to_ride(websocket, ride_id)
        await websocket.send_json(
            {"event": "ack", "received_event": event, "ride_id": str(ride_id)},
        )
        logger.info("ws_ride_subscribe user_id=%s role=%s ride_id=%s", user_id, role, ride_id)
        log_event("ws.ride_subscribed", user_id=user_id, role=role, ride_id=ride_id)
        return

    # Unknown events are acknowledged and ignored rather than fatal — the
    # contract lets the API add event types without breaking older clients.
    await websocket.send_json({"event": "ignored", "received_event": event})


def _parse_location(raw: Any) -> GeoPoint | None:
    if not isinstance(raw, dict):
        return None
    try:
        return GeoPoint(lat=float(raw["lat"]), lng=float(raw["lng"]))
    except (KeyError, TypeError, ValueError):
        return None


def _parse_speed(raw: Any) -> float | None:
    if raw is None:
        return None
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return None


async def _stop_waiting_if_vehicle_moves(user_id: UUID, speed_kmh: float) -> None:
    async with async_session_factory() as session:
        ride_repo = SqlAlchemyRideRepository(session)
        ride = await ride_repo.find_active_by_driver_user_id(user_id)
        if ride is None or ride.status is not RideStatus.WAITING:
            return
        service = RideService(
            ride_repo=ride_repo,
            routing=None,  # type: ignore[arg-type]
            pricing_rules=None,  # type: ignore[arg-type]
            driver_repo=SqlAlchemyDriverProfileRepository(session),
        )
        payload = await service.stop_waiting(
            ride.id,
            actor_user_id=user_id,
            actor_role="driver",
            reason="vehicle_moved",
        )
        await session.commit()
    await manager.broadcast_status_changed(ride.id, RideStatus.IN_PROGRESS.value)
    await manager.broadcast_waiting_changed(ride.id, payload)
    log_event("ride.waiting.auto_stopped", ride_id=ride.id, user_id=user_id, speed_kmh=speed_kmh)


def _ws_client_ip(websocket: WebSocket) -> str | None:
    forwarded_for = websocket.headers.get("x-forwarded-for")
    if forwarded_for:
        return forwarded_for.split(",", 1)[0].strip()
    real_ip = websocket.headers.get("x-real-ip")
    if real_ip:
        return real_ip
    return websocket.client.host if websocket.client else None


async def _has_active_driver_profile(user_id: UUID) -> bool:
    async with async_session_factory() as session:
        profile = await SqlAlchemyDriverProfileRepository(session).find_by_user_id(user_id)
    return profile is not None and profile.status is DriverStatus.ACTIVE


async def _can_access_ride(
    ride_id: UUID,
    *,
    user_id: UUID,
    role: str,
    assigned_driver_required: bool = False,
) -> bool:
    async with async_session_factory() as session:
        ride = await SqlAlchemyRideRepository(session).find_by_id(ride_id)
        if ride is None:
            return False
        if role == "admin":
            return True
        driver = await SqlAlchemyDriverProfileRepository(session).find_by_user_id(user_id)
    is_assigned_driver = driver is not None and ride.driver_id == driver.id
    if assigned_driver_required:
        return is_assigned_driver
    return ride.passenger_user_id == user_id or is_assigned_driver
