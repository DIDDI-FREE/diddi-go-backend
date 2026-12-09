"""Ticket 343: a rejected KYC or vehicle cannot be approved until the driver resubmitted it."""

from uuid import UUID, uuid4

import pytest

from app_base.core.errors import ApiError
from app_base.modules.ride.application.driver_service import DriverService
from tests.test_driver_kyc import FakeDriverRepo, FakeVehicleRepo, full_kyc_documents

REJECTION = [{
    "document_type": "license_front",
    "decision": "rejected",
    "reason_code": "unreadable",
    "reason": "Photo illisible.",
    "expected_correction": "Renvoyer une photo nette.",
}]
VEHICLE_REJECTION = [{
    "document_type": "vehicle_front",
    "decision": "rejected",
    "reason_code": "mismatch",
    "reason": "La photo ne correspond pas.",
    "expected_correction": "Renvoyer la photo de face.",
}]


async def _service_with_vehicle():
    service = DriverService(driver_repo=FakeDriverRepo(), vehicle_repo=FakeVehicleRepo())
    user_id, admin_id = uuid4(), uuid4()
    profile = await service.create_profile(user_id=user_id, license_number="CI-123456", **full_kyc_documents())
    await service.approve_kyc(UUID(profile["id"]), reviewed_by_user_id=admin_id)
    vehicle = await service.register_vehicle(
        user_id=user_id, plate_number="CE-123-AA", make="Toyota", model="Yaris", color="gris",
        category="standard",
        registration_document_file_id=uuid4(), insurance_document_file_id=uuid4(),
        technical_inspection_document_file_id=uuid4(),
        vehicle_front_photo_file_id=uuid4(), vehicle_back_photo_file_id=uuid4(),
        vehicle_left_photo_file_id=uuid4(), vehicle_right_photo_file_id=uuid4(),
        vehicle_interior_photo_file_id=uuid4(), vehicle_plate_photo_file_id=uuid4(),
    )
    return service, user_id, admin_id, UUID(vehicle["id"])


@pytest.mark.asyncio
async def test_rejected_kyc_is_not_approved_without_resubmission() -> None:
    service = DriverService(driver_repo=FakeDriverRepo(), vehicle_repo=FakeVehicleRepo())
    user_id, admin_id = uuid4(), uuid4()
    created = await service.create_profile(user_id=user_id, license_number="CI-123456", **full_kyc_documents())
    driver_id = UUID(created["id"])
    await service.reject_kyc(driver_id, reviewed_by_user_id=admin_id, documents=REJECTION)

    with pytest.raises(ApiError) as exc_info:
        await service.approve_kyc(driver_id, reviewed_by_user_id=admin_id)

    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "KYC_REJECTED_NOT_RESUBMITTED"
    profile = await service.driver_repo.find_by_id(driver_id)
    assert profile.kyc_status.value == "rejected"
    assert profile.kyc_document_reviews["license_front"]["status"] == "rejected"


@pytest.mark.asyncio
async def test_rejected_kyc_is_approved_after_resubmission() -> None:
    service = DriverService(driver_repo=FakeDriverRepo(), vehicle_repo=FakeVehicleRepo())
    user_id, admin_id = uuid4(), uuid4()
    created = await service.create_profile(user_id=user_id, license_number="CI-123456", **full_kyc_documents())
    driver_id = UUID(created["id"])
    await service.reject_kyc(driver_id, reviewed_by_user_id=admin_id, documents=REJECTION)
    await service.resubmit_kyc(user_id=user_id, license_document_file_id=uuid4())

    approved = await service.approve_kyc(driver_id, reviewed_by_user_id=admin_id)

    assert approved["kyc"]["status"] == "approved"


@pytest.mark.asyncio
async def test_rejected_vehicle_is_not_approved_without_resubmission() -> None:
    service, _user_id, admin_id, vehicle_id = await _service_with_vehicle()
    rejected = await service.reject_vehicle_kyv(vehicle_id, reviewed_by_user_id=admin_id, documents=VEHICLE_REJECTION)
    assert rejected["verification_status"] == "rejected"

    with pytest.raises(ApiError) as exc_info:
        await service.approve_vehicle_kyv(vehicle_id, reviewed_by_user_id=admin_id)

    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "VEHICLE_REJECTED_NOT_RESUBMITTED"
    vehicle = await service.vehicle_repo.find_by_id(vehicle_id)
    assert vehicle.verification_status.value == "rejected"
    assert vehicle.document_reviews["vehicle_front"]["status"] == "rejected"


@pytest.mark.asyncio
async def test_rejected_vehicle_is_approved_after_resubmission() -> None:
    service, user_id, admin_id, vehicle_id = await _service_with_vehicle()
    await service.reject_vehicle_kyv(vehicle_id, reviewed_by_user_id=admin_id, documents=VEHICLE_REJECTION)
    await service.resubmit_vehicle_kyv(vehicle_id, user_id=user_id, vehicle_front_photo_file_id=uuid4())

    approved = await service.approve_vehicle_kyv(vehicle_id, reviewed_by_user_id=admin_id)

    assert approved["verification_status"] == "active"
