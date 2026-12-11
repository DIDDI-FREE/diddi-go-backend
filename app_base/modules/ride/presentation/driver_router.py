"""Driver router — `/v1/drivers/*`.

Onboarding (profile + vehicle) and availability (go online / offline).
The nearby preview is available to active authenticated users. Management
operations require the relevant driver profile or role.

These endpoints are the prerequisite for matching — a ride can only be
assigned to a driver who has a verified profile, an active vehicle, and a
live position in the Redis pool.
"""

from __future__ import annotations

import logging
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response

from app_base.core.auth_deps import get_current_active_user, require_business_driver, require_role
from app_base.core.deps import (
    capability_projection_publisher,
    driver_online_eligibility_service,
    driver_service,
    get_driver_locations,
    get_offer_store,
    nearby_drivers_service,
    ride_repo,
)
from app_base.core.observability import log_event
from app_base.modules.auth.infra.models import UserModel
from app_base.modules.ride.application.capability_projection import DurableDriverCapabilityPublisher
from app_base.modules.ride.application.driver_online_eligibility import DriverOnlineEligibilityService
from app_base.modules.ride.application.driver_service import DriverService
from app_base.modules.ride.application.nearby_drivers import NearbyDriversService
from app_base.modules.ride.domain.entities import ComfortLevel, DriverProfile, RideStatus, VehicleCategory
from app_base.modules.ride.infra.driver_location import RedisDriverLocationService
from app_base.modules.ride.infra.offer_store import RedisOfferStore
from app_base.modules.ride.infra.repositories import SqlAlchemyRideRepository
from app_base.modules.ride.presentation.driver_schemas import (
    DriverKycApproveRequest,
    DriverKycRejectRequest,
    DriverKycResubmitRequest,
    DriverOffersResponse,
    DriverProfileCreateRequest,
    DriverProfilePhotoUpdateRequest,
    DriverProfileResponse,
    GoOnlineRequest,
    NearbyDriversResponse,
    VehicleCreateRequest,
    VehicleKyvResubmitRequest,
    VehicleUpdateRequest,
)
from app_base.modules.ride.presentation.offer_payload import offer_payload
from app_base.shared_kernel.types import GeoPoint

router = APIRouter(prefix="/drivers", tags=["driver"])
admin_vehicle_router = APIRouter(prefix="/admin/vehicles", tags=["admin-vehicles"])
logger = logging.getLogger("uvicorn.error")


@router.get("/nearby", response_model=NearbyDriversResponse)
async def nearby_drivers(
    response: Response,
    lat: float = Query(ge=-85.05112878, le=85.05112878),
    lng: float = Query(ge=-180, le=180),
    radius_km: float = Query(default=5.0, gt=0, le=10),
    limit: int = Query(default=20, ge=1, le=50),
    vehicle_category: VehicleCategory = Query(default=VehicleCategory.STANDARD),
    comfort_level: ComfortLevel = Query(default=ComfortLevel.STANDARD),
    current_user: UserModel = Depends(get_current_active_user),
    service: NearbyDriversService = Depends(nearby_drivers_service),
) -> dict:
    """Anonymous approximate markers; an availability preview, not a reservation.

    Nearest-first bounded sample of present, idle, eligible drivers in the
    caller's review cohort. Coordinates are rounded to three decimal places.
    """
    response.headers["Cache-Control"] = "no-store"
    return await service.search(
        origin=GeoPoint(lat=lat, lng=lng),
        radius_km=radius_km,
        limit=limit,
        vehicle_category=vehicle_category,
        comfort_level=comfort_level,
        is_review_account=bool(current_user.is_review_account),
    )


@router.post("/profile", status_code=201)
async def create_profile(
    payload: DriverProfileCreateRequest,
    service: DriverService = Depends(driver_service),
    current_user: UserModel = Depends(get_current_active_user),
) -> dict:
    return await service.create_profile(
        user_id=current_user.id,
        license_number=payload.license_number,
        legal_name=payload.legal_name,
        birth_date=payload.birth_date,
        residence_address=payload.residence_address,
        license_document_file_id=payload.license_document_file_id,
        license_back_document_file_id=payload.license_back_document_file_id,
        national_id_document_file_id=payload.national_id_document_file_id,
        national_id_back_document_file_id=payload.national_id_back_document_file_id,
        selfie_document_file_id=payload.selfie_document_file_id,
        profile_photo_file_id=payload.profile_photo_file_id,
        license_document_url=payload.license_document_url,
        license_back_document_url=payload.license_back_document_url,
        national_id_document_url=payload.national_id_document_url,
        national_id_back_document_url=payload.national_id_back_document_url,
        selfie_document_url=payload.selfie_document_url,
        license_expires_at=payload.license_expires_at,
        national_id_expires_at=payload.national_id_expires_at,
    )


@router.post("/kyc/resubmit")
async def resubmit_kyc(
    payload: DriverKycResubmitRequest,
    service: DriverService = Depends(driver_service),
    current_user: UserModel = Depends(get_current_active_user),
) -> dict:
    return await service.resubmit_kyc(
        user_id=current_user.id,
        license_number=payload.license_number,
        legal_name=payload.legal_name,
        birth_date=payload.birth_date,
        residence_address=payload.residence_address,
        license_document_file_id=payload.license_document_file_id,
        license_back_document_file_id=payload.license_back_document_file_id,
        national_id_document_file_id=payload.national_id_document_file_id,
        national_id_back_document_file_id=payload.national_id_back_document_file_id,
        selfie_document_file_id=payload.selfie_document_file_id,
        profile_photo_file_id=payload.profile_photo_file_id,
        license_document_url=payload.license_document_url,
        license_back_document_url=payload.license_back_document_url,
        national_id_document_url=payload.national_id_document_url,
        national_id_back_document_url=payload.national_id_back_document_url,
        selfie_document_url=payload.selfie_document_url,
        license_expires_at=payload.license_expires_at,
        national_id_expires_at=payload.national_id_expires_at,
    )


@router.post("/vehicle", status_code=201)
async def register_vehicle(
    payload: VehicleCreateRequest,
    service: DriverService = Depends(driver_service),
    current_user: UserModel = Depends(get_current_active_user),
) -> dict:
    return await service.register_vehicle(
        user_id=current_user.id,
        plate_number=payload.plate_number,
        make=payload.make,
        model=payload.model,
        color=payload.color,
        category=payload.category,
        comfort_level=payload.comfort_level,
        registration_document_file_id=payload.registration_document_file_id,
        insurance_document_file_id=payload.insurance_document_file_id,
        technical_inspection_document_file_id=payload.technical_inspection_document_file_id,
        transport_authorization_document_file_id=payload.transport_authorization_document_file_id,
        vehicle_photo_file_id=payload.vehicle_photo_file_id,
        vehicle_front_photo_file_id=payload.vehicle_front_photo_file_id,
        vehicle_back_photo_file_id=payload.vehicle_back_photo_file_id,
        vehicle_left_photo_file_id=payload.vehicle_left_photo_file_id,
        vehicle_right_photo_file_id=payload.vehicle_right_photo_file_id,
        vehicle_interior_photo_file_id=payload.vehicle_interior_photo_file_id,
        vehicle_plate_photo_file_id=payload.vehicle_plate_photo_file_id,
        registration_document_url=payload.registration_document_url,
        insurance_document_url=payload.insurance_document_url,
        technical_inspection_document_url=payload.technical_inspection_document_url,
        transport_authorization_document_url=payload.transport_authorization_document_url,
        vehicle_photo_url=payload.vehicle_photo_url,
        vehicle_front_photo_url=payload.vehicle_front_photo_url,
        vehicle_back_photo_url=payload.vehicle_back_photo_url,
        vehicle_left_photo_url=payload.vehicle_left_photo_url,
        vehicle_right_photo_url=payload.vehicle_right_photo_url,
        vehicle_interior_photo_url=payload.vehicle_interior_photo_url,
        vehicle_plate_photo_url=payload.vehicle_plate_photo_url,
    )


@router.patch("/me/profile-photo")
async def update_my_profile_photo(
    payload: DriverProfilePhotoUpdateRequest,
    service: DriverService = Depends(driver_service),
    current_user: UserModel = Depends(get_current_active_user),
) -> dict:
    """Self-service photo change. Does not touch KYC status."""
    return await service.update_my_profile_photo(
        user_id=current_user.id,
        profile_photo_file_id=payload.profile_photo_file_id,
    )


@router.put("/me/vehicle")
async def update_my_vehicle(
    payload: VehicleUpdateRequest,
    service: DriverService = Depends(driver_service),
    current_user: UserModel = Depends(get_current_active_user),
) -> dict:
    """Edit the driver's active vehicle after KYC (SCRUM-524 #1)."""
    return await service.update_vehicle(
        user_id=current_user.id,
        plate_number=payload.plate_number,
        make=payload.make,
        model=payload.model,
        color=payload.color,
        category=payload.category,
    )


@router.post("/vehicles/{vehicle_id}/kyv/resubmit")
async def resubmit_vehicle_kyv(
    vehicle_id: UUID,
    payload: VehicleKyvResubmitRequest,
    service: DriverService = Depends(driver_service),
    current_user: UserModel = Depends(get_current_active_user),
) -> dict:
    # No `require_business_driver` here (ticket 401): a driver whose KYC is rejected or waiting must be
    # able to resubmit a rejected vehicle. The service checks the profile exists and owns the vehicle;
    # going online still needs an active profile AND an active vehicle (`driver_online_eligibility`).
    return await service.resubmit_vehicle_kyv(
        vehicle_id,
        user_id=current_user.id,
        **payload.model_dump(exclude_unset=True),
    )


@router.get("/me/offers", response_model=DriverOffersResponse)
async def my_offers(
    offers: RedisOfferStore = Depends(get_offer_store),
    rides: SqlAlchemyRideRepository = Depends(ride_repo),
    current_user: UserModel = Depends(get_current_active_user),
    _driver_profile: DriverProfile | None = Depends(require_business_driver),
) -> dict:
    """The offers this driver can still answer (ticket 531), for the app to call after a reconnect:
    the WebSocket never replays a missed `ride.new_request`. An offer lives 15 s, so the list is
    usually empty. `expires_in_seconds` is what is left, not the full window."""
    data = []
    for ride_id, seconds_left in await offers.offers_for_driver(current_user.id):
        ride = await rides.find_by_id(ride_id)
        if ride is None or ride.status != RideStatus.REQUESTED or ride.driver_id is not None:
            continue
        data.append(offer_payload(ride, seconds_left))
    return {"data": data, "total_items": len(data)}


@router.get("/me", response_model=DriverProfileResponse)
async def get_my_profile(
    service: DriverService = Depends(driver_service),
    current_user: UserModel = Depends(get_current_active_user),
) -> DriverProfileResponse:
    return await service.get_profile(current_user.id)


@router.get("/kyc")
async def list_driver_kyc_queue(
    status: str = Query(default="pending_verification"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    service: DriverService = Depends(driver_service),
    _current_user: UserModel = Depends(require_role("admin")),
) -> dict:
    return await service.list_kyc_queue(status=status, page=page, page_size=page_size)


@router.get("/{driver_id}/kyc")
async def get_driver_kyc_detail(
    driver_id: UUID,
    service: DriverService = Depends(driver_service),
    _current_user: UserModel = Depends(require_role("admin")),
) -> dict:
    return await service.get_kyc_detail(driver_id)


@router.post("/{driver_id}/kyc/approve")
async def approve_driver_kyc(
    driver_id: UUID,
    payload: DriverKycApproveRequest,
    service: DriverService = Depends(driver_service),
    current_user: UserModel = Depends(require_role("admin")),
) -> dict:
    return await service.approve_kyc(
        driver_id,
        reviewed_by_user_id=current_user.id,
        notes=payload.notes,
        documents=[item.model_dump() for item in payload.documents],
    )


@router.post("/{driver_id}/kyc/reject")
async def reject_driver_kyc(
    driver_id: UUID,
    payload: DriverKycRejectRequest,
    service: DriverService = Depends(driver_service),
    current_user: UserModel = Depends(require_role("admin")),
) -> dict:
    return await service.reject_kyc(
        driver_id,
        reviewed_by_user_id=current_user.id,
        notes=payload.notes,
        documents=[item.model_dump() for item in payload.documents],
    )


@router.post("/vehicles/{vehicle_id}/kyv/approve")
async def approve_vehicle_kyv(
    vehicle_id: UUID,
    payload: DriverKycApproveRequest,
    service: DriverService = Depends(driver_service),
    current_user: UserModel = Depends(require_role("admin")),
) -> dict:
    return await service.approve_vehicle_kyv(
        vehicle_id,
        reviewed_by_user_id=current_user.id,
        notes=payload.notes,
        documents=[item.model_dump() for item in payload.documents],
    )


@router.post("/vehicles/{vehicle_id}/kyv/reject")
async def reject_vehicle_kyv(
    vehicle_id: UUID,
    payload: DriverKycRejectRequest,
    service: DriverService = Depends(driver_service),
    current_user: UserModel = Depends(require_role("admin")),
) -> dict:
    return await service.reject_vehicle_kyv(
        vehicle_id,
        reviewed_by_user_id=current_user.id,
        notes=payload.notes,
        documents=[item.model_dump() for item in payload.documents],
    )


@admin_vehicle_router.get("/kyv")
async def list_vehicle_kyv_queue(
    status: str = Query(default="pending_verification"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    service: DriverService = Depends(driver_service),
    _current_user: UserModel = Depends(require_role("admin")),
) -> dict:
    return await service.list_vehicle_kyv_queue(status=status, page=page, page_size=page_size)


@admin_vehicle_router.get("/{vehicle_id}/kyv")
async def get_vehicle_kyv_detail(
    vehicle_id: UUID,
    service: DriverService = Depends(driver_service),
    _current_user: UserModel = Depends(require_role("admin")),
) -> dict:
    return await service.get_vehicle_kyv_detail(vehicle_id)


@router.post("/online")
async def go_online(
    payload: GoOnlineRequest,
    service: DriverService = Depends(driver_service),
    eligibility: DriverOnlineEligibilityService = Depends(driver_online_eligibility_service),
    locations: RedisDriverLocationService = Depends(get_driver_locations),
    capabilities: DurableDriverCapabilityPublisher = Depends(capability_projection_publisher),
    current_user: UserModel = Depends(get_current_active_user),
    _driver_profile: DriverProfile | None = Depends(require_business_driver),
) -> dict:
    """Enter the matching pool. Rejected unless the driver is verified and
    has an active vehicle — matching must never offer a ride to a driver who
    cannot legally take it."""
    profile, vehicle = await service.resolve_driver(
        current_user.id,
        is_review_account=current_user.is_review_account,
    )
    await eligibility.ensure_can_go_online(profile.id)
    position = GeoPoint(lat=payload.lat, lng=payload.lng)
    await locations.update_position(current_user.id, position)
    await locations.set_available(current_user.id, available=True)
    logger.info(
        "driver_online user_id=%s driver_profile_id=%s vehicle_id=%s lat=%s lng=%s",
        current_user.id,
        profile.id,
        vehicle.id,
        position.lat,
        position.lng,
    )
    log_event(
        "driver.online",
        user_id=current_user.id,
        driver_id=profile.id,
        vehicle_id=vehicle.id,
        lat=position.lat,
        lng=position.lng,
        is_review_account=current_user.is_review_account,
    )
    await capabilities.publish_driver_status(
        current_user.id,
        operational_status="online",
        actions=["go_offline"],
    )
    return {
        "status": "online",
        "driver_id": str(profile.id),
        "vehicle_id": str(vehicle.id),
        "location": {"lat": position.lat, "lng": position.lng},
    }


@router.post("/offline")
async def go_offline(
    locations: RedisDriverLocationService = Depends(get_driver_locations),
    capabilities: DurableDriverCapabilityPublisher = Depends(capability_projection_publisher),
    current_user: UserModel = Depends(get_current_active_user),
    driver_profile: DriverProfile | None = Depends(require_business_driver),
) -> dict:
    await locations.go_offline(current_user.id)
    logger.info("driver_offline_requested user_id=%s", current_user.id)
    log_event(
        "driver.offline",
        user_id=current_user.id,
        driver_id=driver_profile.id if driver_profile else None,
    )
    await capabilities.publish_driver_status(
        current_user.id,
        operational_status="offline",
        actions=["go_online"],
    )
    return {"status": "offline"}
