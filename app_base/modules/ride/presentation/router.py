"""Ride router — `/v1/rides/*` endpoints per API contract §2.

All handlers are async (DB/Redis backed) and receive their service deps via
FastAPI `Depends`. Protected endpoints require `get_current_user`; driver-
only routes additionally gate on the local DiddiGo driver profile.

The matching engine is deferred (architecture doc §7 step 3), so today a
ride is driven forward explicitly rather than by automatic assignment:

  POST /rides                                     → status=requested
  PATCH /rides/{id}/status {"status": "matched"}  → driver-driven
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Query, Request

from app_base.core.auth_deps import get_current_user, require_business_driver
from app_base.core.database import async_session_factory
from app_base.core.deps import (
    get_map_provider,
    matching_service,
    push_notification_service,
    ride_service,
    scoring_service,
)
from app_base.core.errors import ApiError
from app_base.core.observability import log_event
from app_base.core.observability.context import get_request_id
from app_base.modules.auth.infra.models import UserModel
from app_base.modules.notification.application import PushNotificationService
from app_base.modules.notification.infra.fcm import build_push_gateway
from app_base.modules.notification.infra.repositories import SqlAlchemyUserDeviceRepository
from app_base.modules.partner.application.services import PartnerService
from app_base.modules.partner.infra.repositories import SqlAlchemyPartnerRepository
from app_base.modules.payment.infra.repositories import SqlAlchemyPaymentRepository
from app_base.modules.ride.application.matching_service import MatchingService
from app_base.modules.ride.application.place_search import drop_duplicate_places
from app_base.modules.ride.application.scoring_service import ScoringService
from app_base.modules.ride.application.services import RideService, iso_utc, ride_creation_payload
from app_base.modules.ride.domain.entities import DriverProfile, Ride, RideStatus
from app_base.modules.ride.infra.offer_store import OFFER_TTL_SECONDS, RedisOfferStore
from app_base.modules.ride.infra.repositories import (
    SqlAlchemyDriverProfileRepository,
    SqlAlchemyRideRepository,
    SqlAlchemyVehicleRepository,
)
from app_base.modules.ride.presentation.offer_payload import offer_payload
from app_base.modules.ride.presentation.schemas import (
    EarlyStopResponse,
    PlaceSearchResponseItem,
    PreRideArrivalResponse,
    PricingEstimateRequest,
    RideCancelRequest,
    RideCreateRequest,
    RideDestinationUpdateRequest,
    RideDetailResponse,
    RideEmergencyRequest,
    RideHistoryResponse,
    RideLocationSamplesRequest,
    RideLocationSamplesResponse,
    RidePricePreviewResponse,
    RideRatingRequest,
    RideRatingResponse,
    RideScoreResponse,
    RideStartRequest,
    RideStatusUpdateRequest,
    RideStopCreateRequest,
    RideStopResponse,
    RideSupplementCatalogResponse,
    RideSupplementCreateRequest,
    RideSupplementDecisionRequest,
    RideSupplementListResponse,
)
from app_base.modules.ride.presentation.websocket import manager
from app_base.shared_kernel.contracts.routing import MapProvider
from app_base.shared_kernel.types import GeoPoint

router = APIRouter(prefix="/rides", tags=["ride"])
places_router = APIRouter(prefix="/places", tags=["places"])


async def _send_offer_wave(
    ride: Ride,
    driver_user_ids: list[UUID],
    push_notifications: PushNotificationService,
) -> None:
    payload = offer_payload(ride)
    for driver_user_id in driver_user_ids:
        await manager.send_new_request(driver_user_id, payload)
        await push_notifications.send_ride_offer(driver_user_id=driver_user_id, payload=payload)


def _schedule_offer_wave_expiry(request: Request, ride_id: UUID) -> None:
    asyncio.create_task(_advance_offer_wave_after_timeout(request.app, ride_id))


async def _advance_offer_wave_after_timeout(app, ride_id: UUID) -> None:
    await asyncio.sleep(OFFER_TTL_SECONDS + 0.25)
    async with async_session_factory() as session:
        try:
            ride_repo = SqlAlchemyRideRepository(session)
            driver_repo = SqlAlchemyDriverProfileRepository(session)
            vehicle_repo = SqlAlchemyVehicleRepository(session)
            payment_repo = SqlAlchemyPaymentRepository(session)
            partner_repo = SqlAlchemyPartnerRepository(session)
            device_repo = SqlAlchemyUserDeviceRepository(session)
            partner_service = PartnerService(
                partner_repo=partner_repo,
                vehicle_repo=vehicle_repo,
                driver_repo=driver_repo,
            )
            matching = MatchingService(
                ride_repo=ride_repo,
                driver_repo=driver_repo,
                vehicle_repo=vehicle_repo,
                payment_repo=payment_repo,
                partner_service=partner_service,
                locations=app.state.driver_locations,
                offers=RedisOfferStore(redis=app.state.redis),
                diddirewards=getattr(app.state, "diddirewards", None),
            )
            push_notifications = PushNotificationService(devices=device_repo, gateway=build_push_gateway())
            dispatch = await matching.advance_expired_offer(ride_id)
            ride = await ride_repo.find_by_id(ride_id)
            await session.commit()
            if dispatch.new_wave and dispatch.driver_user_ids and ride is not None:
                await _send_offer_wave(ride, dispatch.driver_user_ids, push_notifications)
                asyncio.create_task(_advance_offer_wave_after_timeout(app, ride_id))
            elif dispatch.no_driver_found:
                await manager.broadcast_no_driver_found(ride_id)
        except Exception:
            await session.rollback()
            log_event("ride.matching.expiry_advance_failed", level="error", ride_id=ride_id)
            raise


@places_router.get("/search", response_model=list[PlaceSearchResponseItem])
async def search_places(
    q: str = Query(..., min_length=2, max_length=120),
    bias_lat: float | None = Query(default=None, ge=-90, le=90),
    bias_lng: float | None = Query(default=None, ge=-180, le=180),
    limit: int = Query(default=10, ge=1, le=20),
    diddimap: MapProvider = Depends(get_map_provider),
) -> list[PlaceSearchResponseItem]:
    """Search pickup/dropoff places through DiddiMap/AbidjanMaps.

    `bias_lat` + `bias_lng` are optional and help rank results around the
    user's current position. If only one is sent, the bias is ignored.
    """
    bias = GeoPoint(lat=bias_lat, lng=bias_lng) if bias_lat is not None and bias_lng is not None else None
    results = await diddimap.geocode(q, bias=bias, limit=limit)
    return [
        PlaceSearchResponseItem(label=item.label, lat=item.point.lat, lng=item.point.lng)
        for item in drop_duplicate_places(results)[:limit]
    ]


@router.post("/pricing/estimate")
async def estimate_pricing(
    payload: PricingEstimateRequest,
    service: RideService = Depends(ride_service),
    current_user: UserModel = Depends(get_current_user),
) -> dict:
    pickup = GeoPoint(lat=payload.pickup.lat, lng=payload.pickup.lng)
    dropoff = GeoPoint(lat=payload.dropoff.lat, lng=payload.dropoff.lng)
    return await service.create_quote(
        passenger_user_id=current_user.id,
        pickup=pickup,
        pickup_address=payload.pickup.address,
        dropoff=dropoff,
        dropoff_address=payload.dropoff.address,
        vehicle_category=payload.vehicle_category,
        comfort_level=payload.comfort_level,
        campaign_id=payload.campaign_id,
        request_id=get_request_id(),  # bound by the middleware from the app's X-Request-ID
        fissa_ref=payload.fissa_ref,
    )


@router.post("", status_code=201)
async def create_ride(
    request: Request,
    payload: RideCreateRequest,
    service: RideService = Depends(ride_service),
    matching: MatchingService = Depends(matching_service),
    push_notifications: PushNotificationService = Depends(push_notification_service),
    current_user: UserModel = Depends(get_current_user),
) -> dict:
    """Create a ride and immediately offer it to the nearest driver.

    The response always reports `status: "requested"` as the API contract
    §2 specifies — matching runs inline, but no driver has answered yet, so
    the passenger learns the outcome over the WebSocket rather than here.
    That holds even when no driver could be offered: the ride is already
    `no_driver_found` in the database and the `ride.no_driver_found` event is
    on its way, but the creation response keeps its contractual shape.
    """
    ride = await service.request_ride(
        passenger_user_id=current_user.id,
        is_review_account=current_user.is_review_account,
        quote_id=payload.quote_id,
        payment_method=payload.payment_method,
        scheduled_at=payload.scheduled_at,
    )
    response = ride_creation_payload(ride)

    dispatch = await matching.try_match(ride)
    if dispatch.new_wave and dispatch.driver_user_ids:
        await _send_offer_wave(ride, dispatch.driver_user_ids, push_notifications)
        _schedule_offer_wave_expiry(request, ride.id)
    elif dispatch.no_driver_found or ride.status is RideStatus.NO_DRIVER_FOUND:
        await manager.broadcast_no_driver_found(ride.id)

    return response


@router.post("/{ride_id}/accept")
async def accept_ride(
    ride_id: UUID,
    matching: MatchingService = Depends(matching_service),
    current_user: UserModel = Depends(get_current_user),
    _driver_profile: DriverProfile | None = Depends(require_business_driver),
) -> dict:
    """Driver accepts the ride they were offered (API contract §4).

    Only the driver currently holding the offer may accept, and only one
    accept can win — a second arrival gets `409 RIDE_ALREADY_MATCHED`.
    """
    ride = await matching.accept(ride_id, current_user.id)
    await manager.broadcast_status_changed(ride.id, ride.status.value)
    return {
        "ride_id": str(ride.id),
        "status": ride.status.value,
        "driver_id": str(ride.driver_id) if ride.driver_id else None,
        "vehicle_id": str(ride.vehicle_id) if ride.vehicle_id else None,
        "matched_at": iso_utc(ride.matched_at),
    }


@router.post("/{ride_id}/decline")
async def decline_ride(
    request: Request,
    ride_id: UUID,
    matching: MatchingService = Depends(matching_service),
    service: RideService = Depends(ride_service),
    push_notifications: PushNotificationService = Depends(push_notification_service),
    current_user: UserModel = Depends(get_current_user),
    _driver_profile: DriverProfile | None = Depends(require_business_driver),
) -> dict:
    """Driver declines; the offer moves to the next-nearest candidate."""
    dispatch = await matching.decline(ride_id, current_user.id)
    if dispatch.new_wave and dispatch.driver_user_ids:
        ride = await service.load_ride(ride_id)
        await _send_offer_wave(ride, dispatch.driver_user_ids, push_notifications)
        _schedule_offer_wave_expiry(request, ride_id)
    elif dispatch.no_driver_found:
        await manager.broadcast_no_driver_found(ride_id)
    return {
        "ride_id": str(ride_id),
        "reoffered": bool(dispatch.driver_user_ids),
        "offered_driver_count": len(dispatch.driver_user_ids),
        "new_wave": dispatch.new_wave,
    }


@router.get("/shared/{token}")
async def get_shared_ride(token: str, service: RideService = Depends(ride_service)) -> dict:
    return await service.get_shared_ride(token)


@router.get("/{ride_id}/score", response_model=RideScoreResponse)
async def get_ride_score(
    ride_id: UUID,
    service: ScoringService = Depends(scoring_service),
    current_user: UserModel = Depends(get_current_user),
) -> dict:
    return await service.get_ride_score(
        ride_id,
        actor_user_id=current_user.id,
        actor_role=current_user.role,
    )


@router.get("/active/current", response_model=RideDetailResponse)
async def get_active_ride(
    service: RideService = Depends(ride_service),
    current_user: UserModel = Depends(get_current_user),
    as_role: str | None = Query(default=None, pattern="^(passenger|driver)$"),
) -> dict:
    """Restore the passenger's or driver's current non-terminal ride."""
    return await service.get_active_ride(
        actor_user_id=current_user.id,
        actor_role=as_role or current_user.role,
    )


@router.get("/config/supplements", response_model=RideSupplementCatalogResponse)
async def get_supplement_catalog(service: RideService = Depends(ride_service)) -> dict:
    """Return the server-controlled supplement catalogue used by the ride flow."""
    return service.get_supplement_catalog()


@router.get("/{ride_id}", response_model=RideDetailResponse)
async def get_ride(
    ride_id: UUID,
    service: RideService = Depends(ride_service),
    current_user: UserModel = Depends(get_current_user),
) -> dict:
    return await service.get_ride(ride_id, actor_user_id=current_user.id, actor_role=current_user.role)


@router.get("", response_model=RideHistoryResponse)
async def list_rides(
    service: RideService = Depends(ride_service),
    current_user: UserModel = Depends(get_current_user),
    role: str | None = None,
    status: str | None = None,
    from_date: datetime | None = None,
    to_date: datetime | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
) -> dict:
    status_enum = RideStatus(status) if status else None
    return await service.list_rides(
        actor_user_id=current_user.id,
        actor_role=current_user.role,
        view_role=role,
        passenger_user_id=None,  # admin-only scope expansion not implemented
        driver_id=None,
        status=status_enum,
        from_date=from_date,
        to_date=to_date,
        page=page,
        page_size=page_size,
    )


@router.patch("/{ride_id}/status")
async def update_status(
    ride_id: UUID,
    payload: RideStatusUpdateRequest,
    service: RideService = Depends(ride_service),
    matching: MatchingService = Depends(matching_service),
    current_user: UserModel = Depends(get_current_user),
    _driver_profile: DriverProfile | None = Depends(require_business_driver),
) -> dict:
    if current_user.role != "admin" and _driver_profile is None:
        raise ApiError(403, "FORBIDDEN_ROLE", "Seul le chauffeur peut mettre à jour l'état.")
    try:
        new_status = RideStatus(payload.status)
    except ValueError as exc:
        raise ApiError(422, "INVALID_STATUS", f"Statut inconnu: {payload.status}") from exc
    result = await service.update_status(
        ride_id,
        new_status,
        actor_user_id=current_user.id,
        actor_role=current_user.role,
    )
    if new_status is RideStatus.COMPLETED:
        # Ride is over: the driver returns to the matching pool.
        await matching.release_driver(await service.load_ride(ride_id))
    await manager.broadcast_status_changed(ride_id, new_status.value)
    if new_status is RideStatus.COMPLETED and _driver_profile is not None:
        await manager.broadcast_wallet_changed(current_user.id, "ride_completed")
    return result


@router.post("/{ride_id}/waiting/start")
async def start_waiting(
    request: Request,
    ride_id: UUID,
    service: RideService = Depends(ride_service),
    current_user: UserModel = Depends(get_current_user),
    _driver_profile: DriverProfile | None = Depends(require_business_driver),
) -> dict:
    speed_kmh = await request.app.state.driver_locations.get_speed_kmh(current_user.id)
    result = await service.start_waiting(
        ride_id,
        actor_user_id=current_user.id,
        actor_role=current_user.role,
        speed_kmh=speed_kmh,
    )
    await manager.broadcast_status_changed(ride_id, RideStatus.WAITING.value)
    await manager.broadcast_waiting_changed(ride_id, result)
    return result


@router.post("/{ride_id}/early-stop/request", response_model=EarlyStopResponse)
async def request_early_stop(
    ride_id: UUID,
    service: RideService = Depends(ride_service),
    current_user: UserModel = Depends(get_current_user),
) -> dict:
    result = await service.request_early_stop(ride_id, passenger_user_id=current_user.id)
    await manager.broadcast_status_changed(ride_id, "early_stop_requested")
    return result


@router.post("/{ride_id}/early-stop/confirm", response_model=EarlyStopResponse)
async def confirm_early_stop(
    ride_id: UUID,
    service: RideService = Depends(ride_service),
    matching: MatchingService = Depends(matching_service),
    current_user: UserModel = Depends(get_current_user),
    _driver_profile: DriverProfile | None = Depends(require_business_driver),
) -> dict:
    if current_user.role != "admin" and _driver_profile is None:
        raise ApiError(403, "DRIVER_PROFILE_REQUIRED", "Un profil chauffeur est requis.")
    result = await service.confirm_early_stop(
        ride_id,
        actor_user_id=current_user.id,
        actor_role=current_user.role,
    )
    await matching.release_driver(await service.load_ride(ride_id))
    await manager.broadcast_status_changed(ride_id, RideStatus.COMPLETED.value)
    if _driver_profile is not None:
        await manager.broadcast_wallet_changed(current_user.id, "ride_completed")
    return result


@router.post("/{ride_id}/arrive", response_model=PreRideArrivalResponse)
async def mark_driver_arrived(
    request: Request,
    ride_id: UUID,
    service: RideService = Depends(ride_service),
    current_user: UserModel = Depends(get_current_user),
    _driver_profile: DriverProfile | None = Depends(require_business_driver),
) -> dict:
    position = await request.app.state.driver_locations.get_position(current_user.id)
    result = await service.mark_arrived(
        ride_id,
        actor_user_id=current_user.id,
        actor_role=current_user.role,
        driver_position=position,
    )
    await manager.broadcast_status_changed(ride_id, RideStatus.ARRIVED.value)
    return result


@router.post("/{ride_id}/start")
async def start_ride(
    ride_id: UUID,
    payload: RideStartRequest,
    service: RideService = Depends(ride_service),
    current_user: UserModel = Depends(get_current_user),
    _driver_profile: DriverProfile | None = Depends(require_business_driver),
) -> dict:
    result = await service.start_ride_with_code(
        ride_id,
        actor_user_id=current_user.id,
        actor_role=current_user.role,
        code=payload.code,
    )
    await manager.broadcast_status_changed(ride_id, RideStatus.IN_PROGRESS.value)
    return result


@router.post("/{ride_id}/no-show")
async def mark_passenger_no_show(
    ride_id: UUID,
    service: RideService = Depends(ride_service),
    matching: MatchingService = Depends(matching_service),
    push_notifications: PushNotificationService = Depends(push_notification_service),
    current_user: UserModel = Depends(get_current_user),
    _driver_profile: DriverProfile | None = Depends(require_business_driver),
) -> dict:
    result = await service.mark_passenger_no_show(
        ride_id,
        actor_user_id=current_user.id,
        actor_role=current_user.role,
    )
    await matching.release_driver(await service.load_ride(ride_id))
    await manager.broadcast_status_changed(ride_id, RideStatus.CANCELLED_BY_DRIVER.value)
    await _push_cancellation(push_notifications, service, ride_id, current_user.id)
    return result


@router.post("/{ride_id}/waiting/stop")
async def stop_waiting(
    ride_id: UUID,
    service: RideService = Depends(ride_service),
    current_user: UserModel = Depends(get_current_user),
    _driver_profile: DriverProfile | None = Depends(require_business_driver),
) -> dict:
    result = await service.stop_waiting(
        ride_id,
        actor_user_id=current_user.id,
        actor_role=current_user.role,
    )
    await manager.broadcast_status_changed(ride_id, RideStatus.IN_PROGRESS.value)
    await manager.broadcast_waiting_changed(ride_id, result)
    return result


async def _push_cancellation(
    push: PushNotificationService, service: RideService, ride_id: UUID, actor_user_id: UUID,
) -> None:
    """Tell the other side that a ride was cancelled, even if its app is in the background (ticket 509).

    The WebSocket event only reaches sockets that subscribed to the ride. Whoever cancelled is not
    pushed; a cancel by neither side (support) pushes both. Never fails the request.
    """
    try:
        user_ids, _route = await service.live_update_target(ride_id)
        passenger_id, driver_id = user_ids[0], (user_ids[1] if len(user_ids) > 1 else None)
        if actor_user_id == passenger_id:
            text, targets = "Le passager a annulé la course.", [driver_id]
        elif actor_user_id == driver_id:
            text, targets = "Le chauffeur a annulé la course.", [passenger_id]
        else:
            text, targets = "La course a été annulée par le support.", [passenger_id, driver_id]
        for target in targets:
            if target is not None:
                await push.send_ride_update(
                    user_id=target, ride_id=ride_id, event="ride.cancelled", title="Course annulée", body=text,
                )
    except Exception as exc:  # a push is a courtesy on top of the WebSocket event
        log_event("push.ride_update.failed", level="error", ride_id=ride_id, update="ride.cancelled",
                  reason="cancel_push_error", error_type=type(exc).__name__)


async def _push_driver_update(
    push: PushNotificationService, ride_id: UUID, user_ids: list[UUID], event: str, title: str, body: str,
) -> None:
    """Push the driver of a live ride (ticket 457). `live_update_target` lists the passenger first, then
    the driver, so the driver is the second id. The push never fails the request."""
    if len(user_ids) < 2:
        return
    await push.send_ride_update(user_id=user_ids[1], ride_id=ride_id, event=event, title=title, body=body)


@router.patch("/{ride_id}/destination")
async def change_ride_destination(
    ride_id: UUID,
    payload: RideDestinationUpdateRequest,
    service: RideService = Depends(ride_service),
    push_notifications: PushNotificationService = Depends(push_notification_service),
    current_user: UserModel = Depends(get_current_user),
) -> dict:
    """Passenger owner (or admin) changes the destination; the estimated fare is recomputed from the pickup.

    Answers the ride detail and tells the subscribers (`ride.destination_changed`). The discount of an
    offer keeps its amount (ticket 086, point A).
    """
    result = await service.change_destination(
        ride_id,
        actor_user_id=current_user.id,
        actor_role=current_user.role,
        dropoff=GeoPoint(lat=payload.dropoff.lat, lng=payload.dropoff.lng),
        dropoff_address=payload.dropoff.address,
    )
    user_ids, route = await service.live_update_target(ride_id)
    await manager.broadcast_destination_changed(ride_id, {"dropoff": result["dropoff"], **route}, user_ids=user_ids)
    await _push_driver_update(
        push_notifications, ride_id, user_ids, "ride.destination_changed", "Destination modifiée",
        "Le passager a modifié la destination.",
    )
    return result


@router.post("/{ride_id}/destination/quote", response_model=RidePricePreviewResponse)
async def preview_destination_price(
    ride_id: UUID,
    payload: RideDestinationUpdateRequest,
    service: RideService = Depends(ride_service),
    current_user: UserModel = Depends(get_current_user),
) -> dict:
    """The price with this destination, before the passenger confirms. Saves nothing, tells nobody."""
    return await service.preview_destination_price(
        ride_id, actor_user_id=current_user.id, actor_role=current_user.role,
        dropoff=GeoPoint(lat=payload.dropoff.lat, lng=payload.dropoff.lng),
    )


@router.post("/{ride_id}/stops/quote", response_model=RidePricePreviewResponse)
async def preview_stop_price(
    ride_id: UUID,
    payload: RideStopCreateRequest,
    service: RideService = Depends(ride_service),
    current_user: UserModel = Depends(get_current_user),
) -> dict:
    """The price with this stop, before the passenger confirms. Saves nothing, tells nobody."""
    return await service.preview_stop_price(
        ride_id, actor_user_id=current_user.id, actor_role=current_user.role,
        latitude=payload.latitude, longitude=payload.longitude,
    )


@router.post("/{ride_id}/stops", status_code=201, response_model=RideStopResponse)
async def add_ride_stop(
    ride_id: UUID,
    payload: RideStopCreateRequest,
    service: RideService = Depends(ride_service),
    push_notifications: PushNotificationService = Depends(push_notification_service),
    current_user: UserModel = Depends(get_current_user),
) -> dict:
    """Passenger owner (or admin) adds a stop; the route and the estimated fare are recomputed (ticket 328)."""
    result = await service.add_stop(
        ride_id,
        actor_user_id=current_user.id,
        actor_role=current_user.role,
        latitude=payload.latitude,
        longitude=payload.longitude,
        address=payload.address,
        note=payload.note,
    )
    user_ids, route = await service.live_update_target(ride_id)
    await manager.broadcast_stop_added(ride_id, result, user_ids=user_ids, route=route)
    await _push_driver_update(
        push_notifications, ride_id, user_ids, "ride.stop_added", "Arrêt ajouté",
        "Le passager a ajouté un arrêt.",
    )
    return result


@router.post("/{ride_id}/supplements", status_code=201)
async def add_ride_supplement(
    ride_id: UUID,
    payload: RideSupplementCreateRequest,
    service: RideService = Depends(ride_service),
    current_user: UserModel = Depends(get_current_user),
    _driver_profile: DriverProfile | None = Depends(require_business_driver),
) -> dict:
    """Driver adds a fare supplement mid-ride (SCRUM-524 #2). Toll and parking bear no commission (ticket 315)."""
    result = await service.add_supplement(
        ride_id,
        actor_user_id=current_user.id,
        actor_role=current_user.role,
        amount=payload.amount,
        supplement_type=payload.type or "",
        custom_label=payload.custom_label,
    )
    await manager.broadcast_supplement_changed(ride_id, result)
    return result


@router.get("/{ride_id}/supplements", response_model=RideSupplementListResponse)
async def list_ride_supplements(
    ride_id: UUID,
    service: RideService = Depends(ride_service),
    current_user: UserModel = Depends(get_current_user),
) -> dict:
    """List a ride's fare supplements (SCRUM-524 #2)."""
    return await service.list_supplements(
        ride_id,
        actor_user_id=current_user.id,
        actor_role=current_user.role,
    )


@router.post("/{ride_id}/supplements/{supplement_id}/decision")
async def decide_ride_supplement(
    ride_id: UUID,
    supplement_id: UUID,
    payload: RideSupplementDecisionRequest,
    service: RideService = Depends(ride_service),
    current_user: UserModel = Depends(get_current_user),
) -> dict:
    """Passenger accepts or disputes a driver supplement proposal."""
    result = await service.decide_supplement(
        ride_id,
        supplement_id,
        actor_user_id=current_user.id,
        actor_role=current_user.role,
        decision=payload.decision,
    )
    await manager.broadcast_supplement_changed(ride_id, result)
    return result


@router.post("/{ride_id}/cancel")
async def cancel_ride(
    ride_id: UUID,
    payload: RideCancelRequest,
    service: RideService = Depends(ride_service),
    matching: MatchingService = Depends(matching_service),
    push_notifications: PushNotificationService = Depends(push_notification_service),
    current_user: UserModel = Depends(get_current_user),
) -> dict:
    result = await service.cancel(
        ride_id,
        payload.reason,
        actor_user_id=current_user.id,
        actor_role=current_user.role,
    )
    # Frees an assigned driver and drops any outstanding offer, so a cancelled
    # ride never leaves a driver pinned or an offer dangling.
    await matching.release_driver(await service.load_ride(ride_id))
    await manager.broadcast_status_changed(ride_id, result["status"])
    await _push_cancellation(push_notifications, service, ride_id, current_user.id)
    return result


@router.post("/{ride_id}/rating", response_model=RideRatingResponse, status_code=201)
async def rate_ride(
    ride_id: UUID,
    payload: RideRatingRequest,
    service: RideService = Depends(ride_service),
    current_user: UserModel = Depends(get_current_user),
) -> dict:
    return await service.rate(
        ride_id,
        payload.rating,
        payload.comment,
        actor_user_id=current_user.id,
        actor_role=current_user.role,
    )


@router.post("/{ride_id}/location-samples", response_model=RideLocationSamplesResponse)
async def add_location_samples(
    ride_id: UUID,
    payload: RideLocationSamplesRequest,
    service: RideService = Depends(ride_service),
    current_user: UserModel = Depends(get_current_user),
    _driver_profile: DriverProfile | None = Depends(require_business_driver),
) -> dict:
    return await service.add_location_samples(
        ride_id,
        [sample.model_dump() for sample in payload.samples],
        actor_user_id=current_user.id,
        batch_id=payload.batch_id or uuid4(),
    )


@router.post("/{ride_id}/share-link")
async def create_share_link(
    ride_id: UUID,
    service: RideService = Depends(ride_service),
    current_user: UserModel = Depends(get_current_user),
) -> dict:
    return await service.create_share_link(
        ride_id,
        actor_user_id=current_user.id,
        actor_role=current_user.role,
    )


@router.post("/{ride_id}/emergency")
async def request_emergency(
    ride_id: UUID,
    payload: RideEmergencyRequest,
    service: RideService = Depends(ride_service),
    current_user: UserModel = Depends(get_current_user),
) -> dict:
    return await service.request_emergency(
        ride_id,
        actor_user_id=current_user.id,
        actor_role=current_user.role,
        note=payload.note,
    )
