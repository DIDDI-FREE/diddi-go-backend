"""Tickets 399 and 401: a driver whose profile is not active yet can resubmit a rejected vehicle.

The vehicle resubmit route used to need an ACTIVE driver profile (`require_business_driver`), so a
driver with a rejected or waiting KYC got 403 DRIVER_NOT_VERIFIED and could not fix the vehicle. The
KYC resubmit has no such rule. Going online still needs an active profile AND an active vehicle.
"""

from __future__ import annotations

import uuid

from tests.conftest import ABIDJAN_PICKUP, full_driver_kyc_documents, full_vehicle_kyv_documents

VEHICLE_REJECTION = [{
    "document_type": "vehicle_plate",
    "decision": "rejected",
    "reason_code": "unreadable",
    "reason": "Plaque illisible.",
    "expected_correction": "Renvoyer une photo nette de la plaque.",
}]


async def _driver_with_rejected_vehicle(client, driver_headers, admin_headers) -> tuple[str, str]:
    """A driver whose profile is still pending (KYC not approved) and whose vehicle was rejected."""
    profile = await client.post(
        "/v1/drivers/profile",
        json={"license_number": f"CI-{uuid.uuid4().hex[:8].upper()}", **full_driver_kyc_documents()},
        headers=driver_headers,
    )
    assert profile.status_code == 201, profile.text
    vehicle = await client.post(
        "/v1/drivers/vehicle",
        json={
            "plate_number": f"CI-{uuid.uuid4().hex[:6].upper()}", "make": "Toyota", "model": "Yaris",
            "color": "gris", "category": "standard", **full_vehicle_kyv_documents(),
        },
        headers=driver_headers,
    )
    assert vehicle.status_code == 201, vehicle.text
    vehicle_id = vehicle.json()["id"]
    rejected = await client.post(
        f"/v1/drivers/vehicles/{vehicle_id}/kyv/reject",
        json={"notes": "plaque illisible", "documents": VEHICLE_REJECTION},
        headers=admin_headers,
    )
    assert rejected.status_code == 200, rejected.text
    return profile.json()["id"], vehicle_id


async def test_a_driver_with_a_pending_profile_can_resubmit_a_rejected_vehicle(
    client, driver_headers, admin_headers,
) -> None:
    _driver_id, vehicle_id = await _driver_with_rejected_vehicle(client, driver_headers, admin_headers)

    resubmitted = await client.post(
        f"/v1/drivers/vehicles/{vehicle_id}/kyv/resubmit",
        json={"vehicle_plate_photo_file_id": str(uuid.uuid4())},
        headers=driver_headers,
    )

    assert resubmitted.status_code == 200, resubmitted.text
    assert resubmitted.json()["verification_status"] == "pending_verification"


async def test_resubmitting_the_vehicle_does_not_let_the_driver_go_online(
    client, driver_headers, admin_headers,
) -> None:
    _driver_id, vehicle_id = await _driver_with_rejected_vehicle(client, driver_headers, admin_headers)
    await client.post(
        f"/v1/drivers/vehicles/{vehicle_id}/kyv/resubmit",
        json={"vehicle_plate_photo_file_id": str(uuid.uuid4())},
        headers=driver_headers,
    )

    online = await client.post("/v1/drivers/online", json=ABIDJAN_PICKUP, headers=driver_headers)

    assert online.status_code == 403
    assert online.json()["error"]["code"] == "DRIVER_NOT_VERIFIED"


async def test_the_not_verified_message_has_its_accent(client, driver_headers) -> None:
    """Ticket 399: the text was double-encoded ("validÃ©")."""
    await client.post(
        "/v1/drivers/profile", json={"license_number": "CI-999"}, headers=driver_headers,
    )
    online = await client.post("/v1/drivers/online", json=ABIDJAN_PICKUP, headers=driver_headers)
    assert online.status_code == 403
    assert online.json()["error"]["message"] == "Votre profil chauffeur n'est pas encore validé."


async def test_the_vehicle_must_belong_to_the_caller(
    client, driver_headers, passenger_headers, admin_headers,
) -> None:
    _driver_id, vehicle_id = await _driver_with_rejected_vehicle(client, driver_headers, admin_headers)
    other = await client.post(
        "/v1/drivers/profile",
        json={"license_number": f"CI-{uuid.uuid4().hex[:8].upper()}", **full_driver_kyc_documents()},
        headers=passenger_headers,
    )
    assert other.status_code == 201, other.text

    stolen = await client.post(
        f"/v1/drivers/vehicles/{vehicle_id}/kyv/resubmit",
        json={"vehicle_plate_photo_file_id": str(uuid.uuid4())},
        headers=passenger_headers,
    )

    assert stolen.status_code == 403
    assert stolen.json()["error"]["code"] == "RIDE_NOT_OWNED_BY_USER"


async def test_a_user_without_a_driver_profile_still_gets_404(client, passenger_headers) -> None:
    resubmitted = await client.post(
        f"/v1/drivers/vehicles/{uuid.uuid4()}/kyv/resubmit",
        json={"vehicle_plate_photo_file_id": str(uuid.uuid4())},
        headers=passenger_headers,
    )
    assert resubmitted.status_code == 404
    assert resubmitted.json()["error"]["code"] == "DRIVER_PROFILE_NOT_FOUND"
