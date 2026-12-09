"""Driver onboarding use cases.

A `driver` user in `auth.users` is not yet a driver who can take rides: they
need a `ride.driver_profiles` row (licence, KYC status) and at least one
active `ride.vehicles` row. This service owns that onboarding path.

KYC note: `license_verified_at` is left NULL and `status` starts at
`pending_verification`. Only an admin KYC review may activate the driver.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from uuid import UUID

from app_base.core.error_codes import ErrorCode
from app_base.core.errors import ApiError
from app_base.core.observability import log_event
from app_base.modules.ride.application.driver_access_sync import DriverAccessStatusPublisher
from app_base.modules.ride.domain.entities import (
    ComfortLevel,
    DriverProfile,
    DriverStatus,
    KycStatus,
    Vehicle,
    VehicleCategory,
    VehicleVerificationStatus,
)
from app_base.modules.ride.domain.interfaces import (
    DriverProfileRepository,
    VehicleRepository,
)
from app_base.shared_kernel.contracts.capabilities import CapabilityStatusPublisher

from .driver_online_eligibility import DriverOnlineEligibilityService

KYC_DOCUMENT_TYPES = {
    "license_front",
    "license_back",
    "national_id_front",
    "national_id_back",
    "selfie",
}
VEHICLE_DOCUMENT_TYPES = {
    "registration",
    "insurance",
    "technical_inspection",
    "transport_authorization",
    "vehicle_front",
    "vehicle_back",
    "vehicle_left",
    "vehicle_right",
    "vehicle_interior",
    "vehicle_plate",
}
REQUIRED_VEHICLE_DOCUMENT_TYPES = VEHICLE_DOCUMENT_TYPES - {"transport_authorization"}


@dataclass
class DriverService:
    driver_repo: DriverProfileRepository
    vehicle_repo: VehicleRepository
    capability_publisher: CapabilityStatusPublisher | None = None
    # Ticket 084: tells DiddiFreeID when the driver becomes enabled, suspended or rejected.
    access_publisher: DriverAccessStatusPublisher | None = None
    online_eligibility: DriverOnlineEligibilityService | None = None

    async def create_profile(
        self,
        *,
        user_id: UUID,
        license_number: str,
        legal_name: str | None = None,
        birth_date: date | None = None,
        residence_address: str | None = None,
        license_document_file_id: UUID | None = None,
        license_back_document_file_id: UUID | None = None,
        national_id_document_file_id: UUID | None = None,
        national_id_back_document_file_id: UUID | None = None,
        selfie_document_file_id: UUID | None = None,
        profile_photo_file_id: UUID | None = None,
        license_document_url: str | None = None,
        license_back_document_url: str | None = None,
        national_id_document_url: str | None = None,
        national_id_back_document_url: str | None = None,
        selfie_document_url: str | None = None,
        license_expires_at: datetime | None = None,
        national_id_expires_at: datetime | None = None,
    ) -> dict:
        if not license_number or not license_number.strip():
            raise ApiError(
                422, "INVALID_LICENSE_NUMBER", "Le numéro de permis est obligatoire.",
                {"field": "license_number"},
            )

        existing = await self.driver_repo.find_by_user_id(user_id)
        if existing is not None:
            raise ApiError(
                409, "DRIVER_PROFILE_ALREADY_EXISTS", "Ce compte a déjà un profil chauffeur.",
            )

        now = datetime.now(UTC)
        profile = DriverProfile(
            id=DriverProfile.new_id(),
            user_id=user_id,
            license_number=license_number.strip(),
            status=DriverStatus.PENDING_VERIFICATION,
            license_verified_at=None,
            legal_name=_blank_to_none(legal_name),
            birth_date=birth_date,
            residence_address=_blank_to_none(residence_address),
            license_document_file_id=license_document_file_id,
            license_back_document_file_id=license_back_document_file_id,
            national_id_document_file_id=national_id_document_file_id,
            national_id_back_document_file_id=national_id_back_document_file_id,
            selfie_document_file_id=selfie_document_file_id,
            profile_photo_file_id=profile_photo_file_id,
            license_document_url=_blank_to_none(license_document_url),
            license_back_document_url=_blank_to_none(license_back_document_url),
            national_id_document_url=_blank_to_none(national_id_document_url),
            national_id_back_document_url=_blank_to_none(national_id_back_document_url),
            selfie_document_url=_blank_to_none(selfie_document_url),
            license_expires_at=license_expires_at,
            national_id_expires_at=national_id_expires_at,
            kyc_submitted_at=now,
            created_at=now,
            updated_at=now,
        )
        await self.driver_repo.save(profile)
        log_event("driver.kyc.submitted", driver_id=profile.id, user_id=user_id, status=profile.status.value)
        await self._publish_profile_status(profile)
        return _profile_payload(profile)

    async def resubmit_kyc(
        self,
        *,
        user_id: UUID,
        license_number: str | None = None,
        legal_name: str | None = None,
        birth_date: date | None = None,
        residence_address: str | None = None,
        license_document_file_id: UUID | None = None,
        license_back_document_file_id: UUID | None = None,
        national_id_document_file_id: UUID | None = None,
        national_id_back_document_file_id: UUID | None = None,
        selfie_document_file_id: UUID | None = None,
        profile_photo_file_id: UUID | None = None,
        license_document_url: str | None = None,
        license_back_document_url: str | None = None,
        national_id_document_url: str | None = None,
        national_id_back_document_url: str | None = None,
        selfie_document_url: str | None = None,
        license_expires_at: datetime | None = None,
        national_id_expires_at: datetime | None = None,
    ) -> dict:
        profile = await self._require_profile(user_id)
        if license_number is not None:
            if not license_number.strip():
                raise ApiError(
                    422,
                    ErrorCode.INVALID_LICENSE_NUMBER,
                    "Le numero de permis est obligatoire.",
                    {"field": "license_number"},
                )
            profile.license_number = license_number.strip()

        _update_optional_kyc_fields(
            profile,
            legal_name=legal_name,
            birth_date=birth_date,
            residence_address=residence_address,
            license_document_file_id=license_document_file_id,
            license_back_document_file_id=license_back_document_file_id,
            national_id_document_file_id=national_id_document_file_id,
            national_id_back_document_file_id=national_id_back_document_file_id,
            selfie_document_file_id=selfie_document_file_id,
            profile_photo_file_id=profile_photo_file_id,
            license_document_url=license_document_url,
            license_back_document_url=license_back_document_url,
            national_id_document_url=national_id_document_url,
            national_id_back_document_url=national_id_back_document_url,
            selfie_document_url=selfie_document_url,
            license_expires_at=license_expires_at,
            national_id_expires_at=national_id_expires_at,
        )
        now = datetime.now(UTC)
        profile.status = DriverStatus.PENDING_VERIFICATION
        profile.kyc_status = KycStatus.PENDING_VERIFICATION
        _mark_resubmitted_documents_pending(
            profile.kyc_document_reviews,
            profile.kyc_review_history,
            _submitted_kyc_document_types(
                license_document_file_id=license_document_file_id,
                license_back_document_file_id=license_back_document_file_id,
                national_id_document_file_id=national_id_document_file_id,
                national_id_back_document_file_id=national_id_back_document_file_id,
                selfie_document_file_id=selfie_document_file_id,
                license_document_url=license_document_url,
                license_back_document_url=license_back_document_url,
                national_id_document_url=national_id_document_url,
                national_id_back_document_url=national_id_back_document_url,
                selfie_document_url=selfie_document_url,
            ),
            now=now,
        )
        profile.license_verified_at = None
        profile.kyc_submitted_at = now
        profile.kyc_reviewed_at = None
        profile.kyc_review_notes = None
        profile.updated_at = now
        await self.driver_repo.save(profile)
        log_event("driver.kyc.resubmitted", driver_id=profile.id, user_id=user_id, status=profile.status.value)
        await self._publish_profile_status(profile)
        await self._publish_access_status(profile, reason="kyc_resubmitted")
        return _profile_payload(profile)

    async def approve_kyc(
        self,
        driver_id: UUID,
        *,
        reviewed_by_user_id: UUID,
        notes: str | None = None,
        documents: list[dict] | None = None,
    ) -> dict:
        profile = await self.driver_repo.find_by_id(driver_id)
        if profile is None:
            raise ApiError(404, "DRIVER_PROFILE_NOT_FOUND", "Aucun profil chauffeur pour cet identifiant.")
        if profile.kyc_status is KycStatus.REJECTED:
            # Ticket 343: a rejected dossier is approved only after the driver resubmitted it
            # (which puts it back to pending_verification), never by a stale or double click.
            raise ApiError(
                409,
                "KYC_REJECTED_NOT_RESUBMITTED",
                "Le KYC est rejeté : le chauffeur doit renvoyer son dossier avant approbation.",
            )
        _ensure_kyc_documents_complete(profile)
        now = datetime.now(UTC)
        decisions = documents or [
            {"document_type": document_type, "decision": "approved"}
            for document_type in KYC_DOCUMENT_TYPES
        ]
        _apply_document_decisions(
            profile.kyc_document_reviews,
            profile.kyc_review_history,
            decisions,
            allowed_types=KYC_DOCUMENT_TYPES,
            reviewed_by_user_id=reviewed_by_user_id,
            reviewed_at=now,
        )
        _ensure_all_documents_approved(profile.kyc_document_reviews, KYC_DOCUMENT_TYPES, "KYC")
        profile.status = DriverStatus.ACTIVE
        profile.kyc_status = KycStatus.APPROVED
        profile.license_verified_at = now
        profile.kyc_reviewed_at = now
        profile.kyc_review_notes = _review_note(notes, reviewed_by_user_id)
        profile.updated_at = now
        await self.driver_repo.save(profile)
        log_event(
            "driver.kyc.approved",
            driver_id=profile.id,
            user_id=profile.user_id,
            reviewed_by_user_id=reviewed_by_user_id,
        )
        await self._publish_profile_status(profile)
        await self._publish_access_status(profile, reason="kyc_approved")
        return _profile_payload(profile)

    async def reject_kyc(
        self,
        driver_id: UUID,
        *,
        reviewed_by_user_id: UUID,
        notes: str | None = None,
        documents: list[dict] | None = None,
    ) -> dict:
        profile = await self.driver_repo.find_by_id(driver_id)
        if profile is None:
            raise ApiError(404, "DRIVER_PROFILE_NOT_FOUND", "Aucun profil chauffeur pour cet identifiant.")
        now = datetime.now(UTC)
        _apply_rejection_decisions(
            profile.kyc_document_reviews,
            profile.kyc_review_history,
            documents,
            allowed_types=KYC_DOCUMENT_TYPES,
            reviewed_by_user_id=reviewed_by_user_id,
            reviewed_at=now,
        )
        profile.status = DriverStatus.PENDING_VERIFICATION
        profile.kyc_status = KycStatus.REJECTED
        profile.license_verified_at = None
        profile.kyc_reviewed_at = now
        profile.kyc_review_notes = _review_note(notes, reviewed_by_user_id)
        profile.updated_at = now
        await self.driver_repo.save(profile)
        log_event(
            "driver.kyc.rejected",
            level="warning",
            driver_id=profile.id,
            user_id=profile.user_id,
            reviewed_by_user_id=reviewed_by_user_id,
        )
        await self._publish_profile_status(profile)
        await self._publish_access_status(profile, reason="kyc_rejected")
        return _profile_payload(profile)

    async def update_my_profile_photo(self, *, user_id: UUID, profile_photo_file_id: UUID) -> dict:
        """Driver self-service photo change. Unlike resubmit_kyc, this never
        touches KYC status -- an active driver stays active."""
        profile = await self._require_profile(user_id)
        profile.profile_photo_file_id = profile_photo_file_id
        profile.updated_at = datetime.now(UTC)
        await self.driver_repo.save(profile)
        log_event("driver.profile_photo.updated", driver_id=profile.id, user_id=user_id)
        return _profile_payload(profile)

    async def update_profile_photo(self, driver_id: UUID, *, profile_photo_file_id: UUID) -> dict:
        """Admin/backoffice photo change for an existing driver, by driver_id."""
        profile = await self.driver_repo.find_by_id(driver_id)
        if profile is None:
            raise ApiError(404, "DRIVER_PROFILE_NOT_FOUND", "Aucun profil chauffeur pour cet identifiant.")
        profile.profile_photo_file_id = profile_photo_file_id
        profile.updated_at = datetime.now(UTC)
        await self.driver_repo.save(profile)
        log_event("driver.profile_photo.updated", driver_id=profile.id, user_id=profile.user_id, actor="backoffice")
        return _profile_payload(profile)

    async def register_vehicle(
        self,
        *,
        user_id: UUID,
        plate_number: str,
        make: str | None,
        model: str | None,
        color: str | None,
        category: str,
        comfort_level: str = "standard",
        registration_document_file_id: UUID | None = None,
        insurance_document_file_id: UUID | None = None,
        technical_inspection_document_file_id: UUID | None = None,
        transport_authorization_document_file_id: UUID | None = None,
        vehicle_photo_file_id: UUID | None = None,
        vehicle_front_photo_file_id: UUID | None = None,
        vehicle_back_photo_file_id: UUID | None = None,
        vehicle_left_photo_file_id: UUID | None = None,
        vehicle_right_photo_file_id: UUID | None = None,
        vehicle_interior_photo_file_id: UUID | None = None,
        vehicle_plate_photo_file_id: UUID | None = None,
        registration_document_url: str | None = None,
        insurance_document_url: str | None = None,
        technical_inspection_document_url: str | None = None,
        transport_authorization_document_url: str | None = None,
        vehicle_photo_url: str | None = None,
        vehicle_front_photo_url: str | None = None,
        vehicle_back_photo_url: str | None = None,
        vehicle_left_photo_url: str | None = None,
        vehicle_right_photo_url: str | None = None,
        vehicle_interior_photo_url: str | None = None,
        vehicle_plate_photo_url: str | None = None,
    ) -> dict:
        if category not in {c.value for c in VehicleCategory}:
            raise ApiError(
                422, "INVALID_VEHICLE_CATEGORY", "Catégorie de véhicule invalide.",
                {"field": "category"},
            )
        if comfort_level not in {c.value for c in ComfortLevel}:
            raise ApiError(
                422, "INVALID_COMFORT_LEVEL", "Niveau de confort invalide.",
                {"field": "comfort_level"},
            )
        profile = await self._require_profile(user_id)

        vehicle = Vehicle(
            id=Vehicle.new_id(),
            driver_id=profile.id,
            plate_number=plate_number.strip().upper(),
            make=make,
            model=model,
            color=color,
            registration_document_file_id=registration_document_file_id,
            insurance_document_file_id=insurance_document_file_id,
            technical_inspection_document_file_id=technical_inspection_document_file_id,
            transport_authorization_document_file_id=transport_authorization_document_file_id,
            vehicle_photo_file_id=vehicle_photo_file_id,
            vehicle_front_photo_file_id=vehicle_front_photo_file_id,
            vehicle_back_photo_file_id=vehicle_back_photo_file_id,
            vehicle_left_photo_file_id=vehicle_left_photo_file_id,
            vehicle_right_photo_file_id=vehicle_right_photo_file_id,
            vehicle_interior_photo_file_id=vehicle_interior_photo_file_id,
            vehicle_plate_photo_file_id=vehicle_plate_photo_file_id,
            registration_document_url=_blank_to_none(registration_document_url),
            insurance_document_url=_blank_to_none(insurance_document_url),
            technical_inspection_document_url=_blank_to_none(technical_inspection_document_url),
            transport_authorization_document_url=_blank_to_none(transport_authorization_document_url),
            vehicle_photo_url=_blank_to_none(vehicle_photo_url),
            vehicle_front_photo_url=_blank_to_none(vehicle_front_photo_url),
            vehicle_back_photo_url=_blank_to_none(vehicle_back_photo_url),
            vehicle_left_photo_url=_blank_to_none(vehicle_left_photo_url),
            vehicle_right_photo_url=_blank_to_none(vehicle_right_photo_url),
            vehicle_interior_photo_url=_blank_to_none(vehicle_interior_photo_url),
            vehicle_plate_photo_url=_blank_to_none(vehicle_plate_photo_url),
            verification_status=VehicleVerificationStatus.PENDING_VERIFICATION,
            category=VehicleCategory(category),
            comfort_level=ComfortLevel(comfort_level),
            active=True,
            created_at=datetime.now(UTC),
        )
        try:
            await self.vehicle_repo.save(vehicle)
        except Exception as exc:  # unique violation on plate_number
            if "plate_number" in str(exc):
                raise ApiError(
                    409, "PLATE_ALREADY_REGISTERED", "Cette plaque est déjà enregistrée.",
                ) from exc
            raise
        log_event(
            "driver.vehicle.registered",
            driver_id=profile.id,
            user_id=user_id,
            vehicle_id=vehicle.id,
            category=vehicle.category.value,
            comfort_level=vehicle.comfort_level.value,
            verification_status=vehicle.verification_status.value,
        )
        await self._publish_profile_status(profile)
        return _vehicle_payload(vehicle)

    async def update_vehicle(
        self,
        *,
        user_id: UUID,
        plate_number: str,
        make: str | None,
        model: str | None,
        color: str | None,
        category: str,
    ) -> dict:
        """Edit the driver's active vehicle descriptive fields after KYC
        (SCRUM-524 #1). Documents/KYV are unaffected -- they use the
        kyv/resubmit flow. Verification status is preserved."""
        if category not in {c.value for c in VehicleCategory}:
            raise ApiError(
                422, "INVALID_VEHICLE_CATEGORY", "Catégorie de véhicule invalide.",
                {"field": "category"},
            )
        profile = await self._require_profile(user_id)
        vehicle = await self.vehicle_repo.find_active_for_driver(profile.id)
        if vehicle is None:
            raise ApiError(
                404, "VEHICLE_NOT_FOUND", "Aucun véhicule actif à modifier.",
            )
        vehicle.plate_number = plate_number.strip().upper()
        vehicle.make = make
        vehicle.model = model
        vehicle.color = color
        vehicle.category = VehicleCategory(category)
        try:
            await self.vehicle_repo.save(vehicle)
        except Exception as exc:  # unique violation on plate_number
            if "plate_number" in str(exc):
                raise ApiError(
                    409, "PLATE_ALREADY_REGISTERED", "Cette plaque est déjà enregistrée.",
                ) from exc
            raise
        log_event(
            "driver.vehicle.updated",
            driver_id=profile.id,
            user_id=user_id,
            vehicle_id=vehicle.id,
            category=vehicle.category.value,
        )
        return _vehicle_payload(vehicle)

    async def resubmit_vehicle_kyv(
        self,
        vehicle_id: UUID,
        *,
        user_id: UUID,
        registration_document_file_id: UUID | None = None,
        insurance_document_file_id: UUID | None = None,
        technical_inspection_document_file_id: UUID | None = None,
        transport_authorization_document_file_id: UUID | None = None,
        vehicle_photo_file_id: UUID | None = None,
        vehicle_front_photo_file_id: UUID | None = None,
        vehicle_back_photo_file_id: UUID | None = None,
        vehicle_left_photo_file_id: UUID | None = None,
        vehicle_right_photo_file_id: UUID | None = None,
        vehicle_interior_photo_file_id: UUID | None = None,
        vehicle_plate_photo_file_id: UUID | None = None,
        registration_document_url: str | None = None,
        insurance_document_url: str | None = None,
        technical_inspection_document_url: str | None = None,
        transport_authorization_document_url: str | None = None,
        vehicle_photo_url: str | None = None,
        vehicle_front_photo_url: str | None = None,
        vehicle_back_photo_url: str | None = None,
        vehicle_left_photo_url: str | None = None,
        vehicle_right_photo_url: str | None = None,
        vehicle_interior_photo_url: str | None = None,
        vehicle_plate_photo_url: str | None = None,
    ) -> dict:
        profile = await self._require_profile(user_id)
        vehicle = await self._require_vehicle(vehicle_id)
        if vehicle.driver_id != profile.id:
            raise ApiError(403, ErrorCode.RIDE_NOT_OWNED_BY_USER, "Ce vehicule n'appartient pas a ce chauffeur.")
        _update_vehicle_kyv_fields(
            vehicle,
            registration_document_file_id=registration_document_file_id,
            insurance_document_file_id=insurance_document_file_id,
            technical_inspection_document_file_id=technical_inspection_document_file_id,
            transport_authorization_document_file_id=transport_authorization_document_file_id,
            vehicle_photo_file_id=vehicle_photo_file_id,
            vehicle_front_photo_file_id=vehicle_front_photo_file_id,
            vehicle_back_photo_file_id=vehicle_back_photo_file_id,
            vehicle_left_photo_file_id=vehicle_left_photo_file_id,
            vehicle_right_photo_file_id=vehicle_right_photo_file_id,
            vehicle_interior_photo_file_id=vehicle_interior_photo_file_id,
            vehicle_plate_photo_file_id=vehicle_plate_photo_file_id,
            registration_document_url=registration_document_url,
            insurance_document_url=insurance_document_url,
            technical_inspection_document_url=technical_inspection_document_url,
            transport_authorization_document_url=transport_authorization_document_url,
            vehicle_photo_url=vehicle_photo_url,
            vehicle_front_photo_url=vehicle_front_photo_url,
            vehicle_back_photo_url=vehicle_back_photo_url,
            vehicle_left_photo_url=vehicle_left_photo_url,
            vehicle_right_photo_url=vehicle_right_photo_url,
            vehicle_interior_photo_url=vehicle_interior_photo_url,
            vehicle_plate_photo_url=vehicle_plate_photo_url,
        )
        vehicle.verification_status = VehicleVerificationStatus.PENDING_VERIFICATION
        _mark_resubmitted_documents_pending(
            vehicle.document_reviews,
            vehicle.review_history,
            _submitted_vehicle_document_types(**{
                key: value for key, value in locals().copy().items()
                if key.endswith("_file_id") or key.endswith("_url")
            }),
            now=datetime.now(UTC),
        )
        vehicle.verified_at = None
        vehicle.reviewed_at = None
        vehicle.review_notes = None
        await self.vehicle_repo.save(vehicle)
        log_event("driver.vehicle.kyv.resubmitted", driver_id=profile.id, user_id=user_id, vehicle_id=vehicle.id)
        await self._publish_profile_status(profile)
        return _vehicle_payload(vehicle)

    async def approve_vehicle_kyv(
        self,
        vehicle_id: UUID,
        *,
        reviewed_by_user_id: UUID,
        notes: str | None = None,
        documents: list[dict] | None = None,
    ) -> dict:
        vehicle = await self._require_vehicle(vehicle_id)
        if vehicle.verification_status is VehicleVerificationStatus.REJECTED:
            # Ticket 343: same rule as the KYC, and the rejection reasons are not overwritten.
            raise ApiError(
                409,
                "VEHICLE_REJECTED_NOT_RESUBMITTED",
                "Le véhicule est rejeté : le chauffeur doit le renvoyer avant approbation.",
            )
        _ensure_vehicle_kyv_documents_complete(vehicle)
        now = datetime.now(UTC)
        decisions = documents or [
            {"document_type": document_type, "decision": "approved"}
            for document_type in REQUIRED_VEHICLE_DOCUMENT_TYPES
        ]
        _apply_document_decisions(
            vehicle.document_reviews,
            vehicle.review_history,
            decisions,
            allowed_types=VEHICLE_DOCUMENT_TYPES,
            reviewed_by_user_id=reviewed_by_user_id,
            reviewed_at=now,
        )
        _ensure_all_documents_approved(
            vehicle.document_reviews, REQUIRED_VEHICLE_DOCUMENT_TYPES, "KYV",
        )
        vehicle.verification_status = VehicleVerificationStatus.ACTIVE
        vehicle.verified_at = now
        vehicle.reviewed_at = now
        vehicle.review_notes = _review_note(notes, reviewed_by_user_id)
        vehicle.active = True
        await self.vehicle_repo.save(vehicle)
        log_event("driver.vehicle.kyv.approved", vehicle_id=vehicle.id, driver_id=vehicle.driver_id)
        await self._publish_status_for_driver_id(vehicle.driver_id)
        return _vehicle_payload(vehicle)

    async def reject_vehicle_kyv(
        self,
        vehicle_id: UUID,
        *,
        reviewed_by_user_id: UUID,
        notes: str | None = None,
        documents: list[dict] | None = None,
    ) -> dict:
        vehicle = await self._require_vehicle(vehicle_id)
        now = datetime.now(UTC)
        _apply_rejection_decisions(
            vehicle.document_reviews,
            vehicle.review_history,
            documents,
            allowed_types=VEHICLE_DOCUMENT_TYPES,
            reviewed_by_user_id=reviewed_by_user_id,
            reviewed_at=now,
        )
        rejected_required_documents = any(
            vehicle.document_reviews.get(document_type, {}).get("status") == "rejected"
            for document_type in REQUIRED_VEHICLE_DOCUMENT_TYPES
        )
        # Transport authorization is intentionally optional. Its rejection is
        # retained for audit but must not make an otherwise approved vehicle
        # ineligible for matching.
        if rejected_required_documents:
            vehicle.verification_status = VehicleVerificationStatus.REJECTED
            vehicle.verified_at = None
        elif vehicle.verification_status is not VehicleVerificationStatus.ACTIVE:
            vehicle.verification_status = VehicleVerificationStatus.PENDING_VERIFICATION
        vehicle.reviewed_at = now
        vehicle.review_notes = _review_note(notes, reviewed_by_user_id)
        # Keep the vehicle record visible/editable during correction. Matching
        # rejects it only when a required document invalidates its KYV status.
        vehicle.active = True
        await self.vehicle_repo.save(vehicle)
        log_event(
            "driver.vehicle.kyv.rejected" if rejected_required_documents else "driver.vehicle.kyv.document_rejected",
            level="warning",
            vehicle_id=vehicle.id,
            driver_id=vehicle.driver_id,
            verification_status=vehicle.verification_status.value,
        )
        await self._publish_status_for_driver_id(vehicle.driver_id)
        return _vehicle_payload(vehicle)

    async def _publish_status_for_driver_id(self, driver_id: UUID) -> None:
        profile = await self.driver_repo.find_by_id(driver_id)
        if profile is not None:
            await self._publish_profile_status(profile)

    async def _publish_access_status(self, profile: DriverProfile, *, reason: str) -> None:
        if self.access_publisher is not None:
            await self.access_publisher.publish(profile, reason=reason)

    async def _publish_profile_status(self, profile: DriverProfile) -> None:
        if self.capability_publisher is None:
            return
        vehicle = await self.vehicle_repo.find_active_for_driver(profile.id)
        status, actions = _operational_status(profile, vehicle)
        await self.capability_publisher.publish_driver_status(
            profile.user_id,
            operational_status=status,
            actions=actions,
        )

    async def get_profile(self, user_id: UUID) -> dict:
        profile = await self._require_profile(user_id)
        vehicle = await self.vehicle_repo.find_active_for_driver(profile.id)
        payload = _profile_payload(profile)
        payload["vehicle"] = _vehicle_payload(vehicle) if vehicle else None
        return payload

    async def get_capabilities(self, user_id: UUID, *, identity_role: str, identity_status: str) -> dict:
        profile = await self.driver_repo.find_by_user_id(user_id)
        driver_capability = _driver_capability_payload(profile, vehicle=None)
        if profile is not None:
            vehicle = await self.vehicle_repo.find_active_for_driver(profile.id)
            driver_capability = _driver_capability_payload(profile, vehicle=vehicle)
            if self.online_eligibility is not None:
                operational = await self.online_eligibility.evaluate(profile.id)
                driver_capability["blocking_reasons"].extend(operational["blocking_reasons"])
                driver_capability["blocking_reasons"] = list(dict.fromkeys(driver_capability["blocking_reasons"]))
                driver_capability["can_go_online"] = not driver_capability["blocking_reasons"]
                driver_capability["online_requirements"] = {
                    "partner": operational["partner"],
                    "wallet": operational["wallet"],
                }

        return {
            "user_id": str(user_id),
            "identity": {
                "role": identity_role,
                "status": identity_status,
            },
            "service": "diddigo",
            "consumer": {
                "type": "passenger",
                "enabled": identity_status == "active",
                "status": "active" if identity_status == "active" else "blocked",
                "blocking_reasons": [] if identity_status == "active" else ["identity_not_active"],
            },
            "professional_profiles": [driver_capability],
            "capabilities": [
                {
                    "service": "diddigo",
                    "type": "passenger",
                    "status": "active" if identity_status == "active" else "blocked",
                    "enabled": identity_status == "active",
                    "blocking_reasons": [] if identity_status == "active" else ["identity_not_active"],
                },
                {
                    "service": "diddigo",
                    "type": "driver",
                    "status": driver_capability["status"],
                    "enabled": driver_capability["can_go_online"],
                    "blocking_reasons": driver_capability["blocking_reasons"],
                },
            ],
        }

    async def get_kyc_detail(self, driver_id: UUID) -> dict:
        profile = await self.driver_repo.find_by_id(driver_id)
        if profile is None:
            raise ApiError(404, ErrorCode.DRIVER_PROFILE_NOT_FOUND, "Aucun profil chauffeur pour cet identifiant.")
        vehicle = await self.vehicle_repo.find_active_for_driver(profile.id)
        payload = _profile_payload(profile)
        payload["vehicle"] = _vehicle_payload(vehicle) if vehicle else None
        return payload

    async def list_kyc_queue(
        self,
        *,
        status: str = "pending_verification",
        page: int = 1,
        page_size: int = 20,
    ) -> dict:
        allowed = {item.value for item in KycStatus}
        if status != "all" and status not in allowed:
            raise ApiError(
                422,
                ErrorCode.DRIVER_KYC_STATUS_INVALID,
                "Statut KYC chauffeur invalide.",
                {"field": "status", "allowed": sorted([*allowed, "all"])},
            )
        statuses = sorted(allowed) if status == "all" else [status]
        profiles, total = await self.driver_repo.list_by_kyc_status(
            statuses, page=page, page_size=page_size,
        )
        return {
            "data": [_profile_payload(profile) for profile in profiles],
            "pagination": {"page": page, "page_size": page_size, "total": total},
        }

    async def list_vehicle_kyv_queue(
        self,
        *,
        status: str = "pending_verification",
        page: int = 1,
        page_size: int = 20,
    ) -> dict:
        if status == "all":
            statuses = [
                VehicleVerificationStatus.PENDING_VERIFICATION,
                VehicleVerificationStatus.ACTIVE,
                VehicleVerificationStatus.SUSPENDED,
                VehicleVerificationStatus.REJECTED,
            ]
        else:
            try:
                statuses = [VehicleVerificationStatus(status)]
            except ValueError as exc:
                raise ApiError(
                    422,
                    ErrorCode.INVALID_VEHICLE_STATUS,
                    "Statut KYV vehicule invalide.",
                    {
                        "field": "status",
                        "allowed": ["pending_verification", "active", "suspended", "rejected", "all"],
                    },
                ) from exc
        vehicles, total = await self.vehicle_repo.list_by_verification_status(
            [item.value for item in statuses],
            page=page,
            page_size=page_size,
        )
        return {
            "data": [_vehicle_payload(vehicle) for vehicle in vehicles],
            "pagination": {"page": page, "page_size": page_size, "total": total},
        }

    async def get_vehicle_kyv_detail(self, vehicle_id: UUID) -> dict:
        vehicle = await self._require_vehicle(vehicle_id)
        return _vehicle_payload(vehicle)

    async def resolve_driver(
        self,
        user_id: UUID,
        *,
        is_review_account: bool | None = None,
    ) -> tuple[DriverProfile, Vehicle]:
        """Profile + active vehicle for a driver about to go online or take a
        ride. Raises if either is missing — matching must never hand a ride to
        a driver with no vehicle on file."""
        profile = await self._require_profile(user_id)
        if is_review_account is not None and profile.is_review_account != is_review_account:
            profile.is_review_account = is_review_account
            await self.driver_repo.save(profile)
        if profile.status != DriverStatus.ACTIVE:
            log_event(
                "driver.online.blocked",
                level="warning",
                driver_id=profile.id,
                user_id=user_id,
                reason="driver_not_verified",
                status=profile.status.value,
            )
            raise ApiError(
                403,
                "DRIVER_NOT_VERIFIED",
                "Votre profil chauffeur n'est pas encore validé.",
                {"status": profile.status.value},
            )
        vehicle = await self.vehicle_repo.find_active_for_driver(profile.id)
        if vehicle is None:
            log_event(
                "driver.online.blocked",
                level="warning",
                driver_id=profile.id,
                user_id=user_id,
                reason="no_active_vehicle",
            )
            raise ApiError(
                409, "NO_ACTIVE_VEHICLE", "Aucun véhicule actif n'est associé à ce chauffeur.",
            )
        if vehicle.verification_status != VehicleVerificationStatus.ACTIVE:
            log_event(
                "driver.online.blocked",
                level="warning",
                driver_id=profile.id,
                user_id=user_id,
                reason="vehicle_not_verified",
                vehicle_id=vehicle.id,
                vehicle_status=vehicle.verification_status.value,
            )
            raise ApiError(
                403,
                ErrorCode.VEHICLE_NOT_VERIFIED,
                "Votre vehicule n'est pas encore valide.",
                {"vehicle_id": str(vehicle.id), "status": vehicle.verification_status.value},
            )
        return profile, vehicle

    async def _require_profile(self, user_id: UUID) -> DriverProfile:
        profile = await self.driver_repo.find_by_user_id(user_id)
        if profile is None:
            raise ApiError(
                404, "DRIVER_PROFILE_NOT_FOUND", "Aucun profil chauffeur pour ce compte.",
            )
        return profile

    async def _require_vehicle(self, vehicle_id: UUID) -> Vehicle:
        vehicle = await self.vehicle_repo.find_by_id(vehicle_id)
        if vehicle is None:
            raise ApiError(404, ErrorCode.VEHICLE_NOT_FOUND, "Vehicule introuvable.")
        return vehicle


def _profile_payload(profile: DriverProfile) -> dict:
    return {
        "id": str(profile.id),
        "user_id": str(profile.user_id),
        "license_number": profile.license_number,
        "status": profile.status.value,
        "rating_avg": float(profile.rating_avg),
        "rating_count": profile.rating_count,
        "rating_status": "new" if profile.rating_count == 0 else "rated",
        "profile_photo_file_id": str(profile.profile_photo_file_id) if profile.profile_photo_file_id else None,
        "kyc": {
            "status": profile.kyc_status.value,
            "legal_name": profile.legal_name,
            "birth_date": profile.birth_date.isoformat() if profile.birth_date else None,
            "residence_address": profile.residence_address,
            "license_document_file_id": str(profile.license_document_file_id)
            if profile.license_document_file_id
            else None,
            "license_back_document_file_id": str(profile.license_back_document_file_id)
            if profile.license_back_document_file_id
            else None,
            "national_id_document_file_id": str(profile.national_id_document_file_id)
            if profile.national_id_document_file_id
            else None,
            "national_id_back_document_file_id": str(profile.national_id_back_document_file_id)
            if profile.national_id_back_document_file_id
            else None,
            "selfie_document_file_id": str(profile.selfie_document_file_id)
            if profile.selfie_document_file_id
            else None,
            "license_document_url": profile.license_document_url,
            "license_back_document_url": profile.license_back_document_url,
            "national_id_document_url": profile.national_id_document_url,
            "national_id_back_document_url": profile.national_id_back_document_url,
            "selfie_document_url": profile.selfie_document_url,
            "submitted_at": profile.kyc_submitted_at.isoformat() if profile.kyc_submitted_at else None,
            "reviewed_at": profile.kyc_reviewed_at.isoformat() if profile.kyc_reviewed_at else None,
            "review_notes": profile.kyc_review_notes,
            "document_reviews": list(profile.kyc_document_reviews.values()),
            "license_expires_at": profile.license_expires_at.isoformat()
            if profile.license_expires_at
            else None,
            "national_id_expires_at": profile.national_id_expires_at.isoformat()
            if profile.national_id_expires_at
            else None,
            "documents_expiry_status": _documents_expiry_status(profile),
        },
    }


def _update_optional_kyc_fields(
    profile: DriverProfile,
    *,
    legal_name: str | None,
    birth_date: date | None,
    residence_address: str | None,
    license_document_file_id: UUID | None,
    license_back_document_file_id: UUID | None,
    national_id_document_file_id: UUID | None,
    national_id_back_document_file_id: UUID | None,
    selfie_document_file_id: UUID | None,
    profile_photo_file_id: UUID | None,
    license_document_url: str | None,
    license_back_document_url: str | None,
    national_id_document_url: str | None,
    national_id_back_document_url: str | None,
    selfie_document_url: str | None,
    license_expires_at: datetime | None = None,
    national_id_expires_at: datetime | None = None,
) -> None:
    if legal_name is not None:
        profile.legal_name = _blank_to_none(legal_name)
    if birth_date is not None:
        profile.birth_date = birth_date
    if residence_address is not None:
        profile.residence_address = _blank_to_none(residence_address)
    if license_document_file_id is not None:
        profile.license_document_file_id = license_document_file_id
    if license_back_document_file_id is not None:
        profile.license_back_document_file_id = license_back_document_file_id
    if national_id_document_file_id is not None:
        profile.national_id_document_file_id = national_id_document_file_id
    if national_id_back_document_file_id is not None:
        profile.national_id_back_document_file_id = national_id_back_document_file_id
    if selfie_document_file_id is not None:
        profile.selfie_document_file_id = selfie_document_file_id
    if profile_photo_file_id is not None:
        profile.profile_photo_file_id = profile_photo_file_id
    if license_document_url is not None:
        profile.license_document_url = _blank_to_none(license_document_url)
    if license_back_document_url is not None:
        profile.license_back_document_url = _blank_to_none(license_back_document_url)
    if national_id_document_url is not None:
        profile.national_id_document_url = _blank_to_none(national_id_document_url)
    if national_id_back_document_url is not None:
        profile.national_id_back_document_url = _blank_to_none(national_id_back_document_url)
    if selfie_document_url is not None:
        profile.selfie_document_url = _blank_to_none(selfie_document_url)
    if license_expires_at is not None:
        profile.license_expires_at = license_expires_at
    if national_id_expires_at is not None:
        profile.national_id_expires_at = national_id_expires_at


def _documents_expiry_status(profile: DriverProfile) -> str:
    """SCRUM-524 #3: valid / expiring_soon / expired from the soonest known
    document expiry. 'valid' when no expiry dates are recorded yet."""
    dates = [
        d for d in (profile.license_expires_at, profile.national_id_expires_at) if d is not None
    ]
    if not dates:
        return "valid"
    now = datetime.now(UTC)
    soonest = min(d if d.tzinfo else d.replace(tzinfo=UTC) for d in dates)
    if soonest <= now:
        return "expired"
    if soonest <= now + timedelta(days=30):
        return "expiring_soon"
    return "valid"


def _ensure_kyc_documents_complete(profile: DriverProfile) -> None:
    missing = [
        key
        for key, present in {
            "license_document": bool(profile.license_document_file_id or profile.license_document_url),
            "license_back_document": bool(profile.license_back_document_file_id or profile.license_back_document_url),
            "national_id_document": bool(profile.national_id_document_file_id or profile.national_id_document_url),
            "national_id_back_document": bool(
                profile.national_id_back_document_file_id or profile.national_id_back_document_url
            ),
            "selfie_document": bool(profile.selfie_document_file_id or profile.selfie_document_url),
        }.items()
        if not present
    ]
    if missing:
        raise ApiError(
            422,
            ErrorCode.INVALID_KYC_DOCUMENTS,
            "Le dossier KYC chauffeur est incomplet.",
            {"missing_documents": missing},
        )


def _vehicle_payload(vehicle: Vehicle) -> dict:
    return {
        "id": str(vehicle.id),
        "driver_id": str(vehicle.driver_id),
        "plate_number": vehicle.plate_number,
        "make": vehicle.make,
        "model": vehicle.model,
        "color": vehicle.color,
        "category": vehicle.category.value,
        "comfort_level": vehicle.comfort_level.value,
        "registration_document_file_id": str(vehicle.registration_document_file_id)
        if vehicle.registration_document_file_id
        else None,
        "insurance_document_file_id": str(vehicle.insurance_document_file_id)
        if vehicle.insurance_document_file_id
        else None,
        "technical_inspection_document_file_id": str(vehicle.technical_inspection_document_file_id)
        if vehicle.technical_inspection_document_file_id
        else None,
        "transport_authorization_document_file_id": str(vehicle.transport_authorization_document_file_id)
        if vehicle.transport_authorization_document_file_id
        else None,
        "vehicle_photo_file_id": str(vehicle.vehicle_photo_file_id) if vehicle.vehicle_photo_file_id else None,
        "vehicle_front_photo_file_id": str(vehicle.vehicle_front_photo_file_id)
        if vehicle.vehicle_front_photo_file_id
        else None,
        "vehicle_back_photo_file_id": str(vehicle.vehicle_back_photo_file_id)
        if vehicle.vehicle_back_photo_file_id
        else None,
        "vehicle_left_photo_file_id": str(vehicle.vehicle_left_photo_file_id)
        if vehicle.vehicle_left_photo_file_id
        else None,
        "vehicle_right_photo_file_id": str(vehicle.vehicle_right_photo_file_id)
        if vehicle.vehicle_right_photo_file_id
        else None,
        "vehicle_interior_photo_file_id": str(vehicle.vehicle_interior_photo_file_id)
        if vehicle.vehicle_interior_photo_file_id
        else None,
        "vehicle_plate_photo_file_id": str(vehicle.vehicle_plate_photo_file_id)
        if vehicle.vehicle_plate_photo_file_id
        else None,
        "registration_document_url": vehicle.registration_document_url,
        "insurance_document_url": vehicle.insurance_document_url,
        "technical_inspection_document_url": vehicle.technical_inspection_document_url,
        "transport_authorization_document_url": vehicle.transport_authorization_document_url,
        "vehicle_photo_url": vehicle.vehicle_photo_url,
        "vehicle_front_photo_url": vehicle.vehicle_front_photo_url,
        "vehicle_back_photo_url": vehicle.vehicle_back_photo_url,
        "vehicle_left_photo_url": vehicle.vehicle_left_photo_url,
        "vehicle_right_photo_url": vehicle.vehicle_right_photo_url,
        "vehicle_interior_photo_url": vehicle.vehicle_interior_photo_url,
        "vehicle_plate_photo_url": vehicle.vehicle_plate_photo_url,
        "verification_status": vehicle.verification_status.value,
        "verified_at": vehicle.verified_at.isoformat() if vehicle.verified_at else None,
        "reviewed_at": vehicle.reviewed_at.isoformat() if vehicle.reviewed_at else None,
        "review_notes": vehicle.review_notes,
        "document_reviews": list(vehicle.document_reviews.values()),
        "owner_type": vehicle.owner_type,
        "partner_id": str(vehicle.partner_id) if vehicle.partner_id else None,
        "active": vehicle.active,
    }


def _driver_capability_payload(profile: DriverProfile | None, *, vehicle: Vehicle | None) -> dict:
    if profile is None:
        return {
            "type": "driver",
            "exists": False,
            "status": "not_created",
            "verification_status": "not_created",
            "can_go_online": False,
            "blocking_reasons": ["driver_profile_not_created"],
            "driver_profile_id": None,
            "vehicle": None,
            "score": None,
        }

    blocking_reasons: list[str] = []
    if profile.status != DriverStatus.ACTIVE:
        blocking_reasons.append("driver_not_verified")
    if vehicle is None:
        blocking_reasons.append("no_active_vehicle")
    elif vehicle.verification_status != VehicleVerificationStatus.ACTIVE:
        blocking_reasons.append("vehicle_not_verified")

    capability_status = "kyc_rejected" if profile.kyc_status is KycStatus.REJECTED else profile.status.value
    return {
        "type": "driver",
        "exists": True,
        "status": capability_status,
        "verification_status": profile.kyc_status.value,
        "can_go_online": not blocking_reasons,
        "blocking_reasons": blocking_reasons,
        "driver_profile_id": str(profile.id),
        "vehicle": _vehicle_capability_payload(vehicle),
        "score": None,
    }


def _operational_status(profile: DriverProfile, vehicle: Vehicle | None) -> tuple[str, list[str]]:
    if profile.kyc_status is KycStatus.REJECTED:
        return "kyc_rejected", ["resubmit_kyc"]
    if profile.status is DriverStatus.PENDING_VERIFICATION:
        return "pending_verification", ["await_kyc_review"]
    if profile.status is DriverStatus.SUSPENDED:
        return "suspended", ["contact_support"]
    if vehicle is None:
        return "vehicle_missing", ["add_vehicle"]
    if vehicle.verification_status is VehicleVerificationStatus.PENDING_VERIFICATION:
        return "vehicle_pending_verification", ["await_vehicle_review"]
    if vehicle.verification_status is VehicleVerificationStatus.REJECTED:
        return "vehicle_rejected", ["resubmit_vehicle"]
    if vehicle.verification_status is not VehicleVerificationStatus.ACTIVE or not vehicle.active:
        return "vehicle_unavailable", ["contact_support"]
    return "offline", ["go_online"]


def _vehicle_capability_payload(vehicle: Vehicle | None) -> dict | None:
    if vehicle is None:
        return None
    return {
        "id": str(vehicle.id),
        "status": vehicle.verification_status.value,
        "active": vehicle.active,
        "category": vehicle.category.value,
        "comfort_level": vehicle.comfort_level.value,
        "owner_type": vehicle.owner_type,
        "partner_id": str(vehicle.partner_id) if vehicle.partner_id else None,
    }


def _update_vehicle_kyv_fields(
    vehicle: Vehicle,
    *,
    registration_document_file_id: UUID | None,
    insurance_document_file_id: UUID | None,
    technical_inspection_document_file_id: UUID | None,
    transport_authorization_document_file_id: UUID | None,
    vehicle_photo_file_id: UUID | None,
    vehicle_front_photo_file_id: UUID | None,
    vehicle_back_photo_file_id: UUID | None,
    vehicle_left_photo_file_id: UUID | None,
    vehicle_right_photo_file_id: UUID | None,
    vehicle_interior_photo_file_id: UUID | None,
    vehicle_plate_photo_file_id: UUID | None,
    registration_document_url: str | None,
    insurance_document_url: str | None,
    technical_inspection_document_url: str | None,
    transport_authorization_document_url: str | None,
    vehicle_photo_url: str | None,
    vehicle_front_photo_url: str | None,
    vehicle_back_photo_url: str | None,
    vehicle_left_photo_url: str | None,
    vehicle_right_photo_url: str | None,
    vehicle_interior_photo_url: str | None,
    vehicle_plate_photo_url: str | None,
) -> None:
    if registration_document_file_id is not None:
        vehicle.registration_document_file_id = registration_document_file_id
    if insurance_document_file_id is not None:
        vehicle.insurance_document_file_id = insurance_document_file_id
    if technical_inspection_document_file_id is not None:
        vehicle.technical_inspection_document_file_id = technical_inspection_document_file_id
    if transport_authorization_document_file_id is not None:
        vehicle.transport_authorization_document_file_id = transport_authorization_document_file_id
    if vehicle_photo_file_id is not None:
        vehicle.vehicle_photo_file_id = vehicle_photo_file_id
    if vehicle_front_photo_file_id is not None:
        vehicle.vehicle_front_photo_file_id = vehicle_front_photo_file_id
    if vehicle_back_photo_file_id is not None:
        vehicle.vehicle_back_photo_file_id = vehicle_back_photo_file_id
    if vehicle_left_photo_file_id is not None:
        vehicle.vehicle_left_photo_file_id = vehicle_left_photo_file_id
    if vehicle_right_photo_file_id is not None:
        vehicle.vehicle_right_photo_file_id = vehicle_right_photo_file_id
    if vehicle_interior_photo_file_id is not None:
        vehicle.vehicle_interior_photo_file_id = vehicle_interior_photo_file_id
    if vehicle_plate_photo_file_id is not None:
        vehicle.vehicle_plate_photo_file_id = vehicle_plate_photo_file_id
    if registration_document_url is not None:
        vehicle.registration_document_url = _blank_to_none(registration_document_url)
    if insurance_document_url is not None:
        vehicle.insurance_document_url = _blank_to_none(insurance_document_url)
    if technical_inspection_document_url is not None:
        vehicle.technical_inspection_document_url = _blank_to_none(technical_inspection_document_url)
    if transport_authorization_document_url is not None:
        vehicle.transport_authorization_document_url = _blank_to_none(transport_authorization_document_url)
    if vehicle_photo_url is not None:
        vehicle.vehicle_photo_url = _blank_to_none(vehicle_photo_url)
    if vehicle_front_photo_url is not None:
        vehicle.vehicle_front_photo_url = _blank_to_none(vehicle_front_photo_url)
    if vehicle_back_photo_url is not None:
        vehicle.vehicle_back_photo_url = _blank_to_none(vehicle_back_photo_url)
    if vehicle_left_photo_url is not None:
        vehicle.vehicle_left_photo_url = _blank_to_none(vehicle_left_photo_url)
    if vehicle_right_photo_url is not None:
        vehicle.vehicle_right_photo_url = _blank_to_none(vehicle_right_photo_url)
    if vehicle_interior_photo_url is not None:
        vehicle.vehicle_interior_photo_url = _blank_to_none(vehicle_interior_photo_url)
    if vehicle_plate_photo_url is not None:
        vehicle.vehicle_plate_photo_url = _blank_to_none(vehicle_plate_photo_url)


def _ensure_vehicle_kyv_documents_complete(vehicle: Vehicle) -> None:
    missing = [
        key
        for key, present in {
            "registration_document": bool(vehicle.registration_document_file_id or vehicle.registration_document_url),
            "insurance_document": bool(vehicle.insurance_document_file_id or vehicle.insurance_document_url),
            "technical_inspection_document": bool(
                vehicle.technical_inspection_document_file_id or vehicle.technical_inspection_document_url
            ),
            "vehicle_front_photo": bool(vehicle.vehicle_front_photo_file_id or vehicle.vehicle_front_photo_url),
            "vehicle_back_photo": bool(vehicle.vehicle_back_photo_file_id or vehicle.vehicle_back_photo_url),
            "vehicle_left_photo": bool(vehicle.vehicle_left_photo_file_id or vehicle.vehicle_left_photo_url),
            "vehicle_right_photo": bool(vehicle.vehicle_right_photo_file_id or vehicle.vehicle_right_photo_url),
            "vehicle_interior_photo": bool(
                vehicle.vehicle_interior_photo_file_id or vehicle.vehicle_interior_photo_url
            ),
            "vehicle_plate_photo": bool(vehicle.vehicle_plate_photo_file_id or vehicle.vehicle_plate_photo_url),
        }.items()
        if not present
    ]
    if missing:
        raise ApiError(
            422,
            ErrorCode.INVALID_VEHICLE_KYV_DOCUMENTS,
            "Le dossier KYV vehicule est incomplet.",
            {"missing_documents": missing},
        )


def _blank_to_none(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def _review_note(notes: str | None, reviewed_by_user_id: UUID) -> str:
    cleaned = _blank_to_none(notes)
    suffix = f"reviewed_by={reviewed_by_user_id}"
    return f"{cleaned} ({suffix})" if cleaned else suffix


def _apply_rejection_decisions(
    current: dict[str, dict],
    history: list[dict],
    decisions: list[dict] | None,
    *,
    allowed_types: set[str],
    reviewed_by_user_id: UUID,
    reviewed_at: datetime,
) -> None:
    if not decisions or not any(item.get("decision") == "rejected" for item in decisions):
        raise ApiError(
            422,
            ErrorCode.DOCUMENT_REJECTION_DETAILS_REQUIRED,
            "Un rejet doit identifier au moins une piece rejetee et la correction attendue.",
        )
    for item in decisions:
        if item.get("decision") == "rejected" and not all(
            item.get(key) for key in ("reason_code", "reason", "expected_correction")
        ):
            raise ApiError(
                422,
                ErrorCode.DOCUMENT_REJECTION_DETAILS_REQUIRED,
                "Chaque piece rejetee exige reason_code, reason et expected_correction.",
                {"document_type": item.get("document_type")},
            )
    _apply_document_decisions(
        current,
        history,
        decisions,
        allowed_types=allowed_types,
        reviewed_by_user_id=reviewed_by_user_id,
        reviewed_at=reviewed_at,
    )


def _apply_document_decisions(
    current: dict[str, dict],
    history: list[dict],
    decisions: list[dict],
    *,
    allowed_types: set[str],
    reviewed_by_user_id: UUID,
    reviewed_at: datetime,
) -> None:
    seen: set[str] = set()
    for raw in decisions:
        item = dict(raw)
        document_type = str(item.get("document_type") or "")
        if document_type not in allowed_types:
            raise ApiError(
                422,
                ErrorCode.INVALID_DOCUMENT_TYPE,
                "Type de piece inconnu pour ce dossier.",
                {"document_type": document_type, "allowed": sorted(allowed_types)},
            )
        if document_type in seen:
            raise ApiError(
                422,
                ErrorCode.DUPLICATE_DOCUMENT_DECISION,
                "Une piece ne peut etre decidee qu'une fois.",
            )
        seen.add(document_type)
        decision = {
            "document_type": document_type,
            "status": item["decision"],
            "reason_code": item.get("reason_code"),
            "reason": item.get("reason"),
            "expected_correction": item.get("expected_correction"),
            "reviewed_at": reviewed_at.isoformat(),
        }
        current[document_type] = decision
        history.append({**decision, "reviewed_by_user_id": str(reviewed_by_user_id)})


def _ensure_all_documents_approved(current: dict[str, dict], required: set[str], dossier: str) -> None:
    missing = sorted(
        document_type
        for document_type in required
        if current.get(document_type, {}).get("status") != "approved"
    )
    if missing:
        raise ApiError(
            422,
            ErrorCode.DOCUMENT_DECISIONS_INCOMPLETE,
            f"Toutes les pieces obligatoires du dossier {dossier} doivent etre approuvees.",
            {"missing_decisions": missing},
        )


def _mark_resubmitted_documents_pending(
    current: dict[str, dict], history: list[dict], document_types: set[str], *, now: datetime,
) -> None:
    for document_type in document_types:
        decision = {
            "document_type": document_type,
            "status": "pending",
            "reason_code": None,
            "reason": None,
            "expected_correction": None,
            "reviewed_at": None,
        }
        current[document_type] = decision
        history.append({**decision, "resubmitted_at": now.isoformat()})


def _submitted_kyc_document_types(**values: object) -> set[str]:
    mapping = {
        "license_document": "license_front",
        "license_back_document": "license_back",
        "national_id_document": "national_id_front",
        "national_id_back_document": "national_id_back",
        "selfie_document": "selfie",
    }
    return {
        document_type
        for prefix, document_type in mapping.items()
        if values.get(f"{prefix}_file_id") is not None or values.get(f"{prefix}_url") is not None
    }


def _submitted_vehicle_document_types(**values: object) -> set[str]:
    mapping = {
        "registration_document": "registration",
        "insurance_document": "insurance",
        "technical_inspection_document": "technical_inspection",
        "transport_authorization_document": "transport_authorization",
        "vehicle_front_photo": "vehicle_front",
        "vehicle_back_photo": "vehicle_back",
        "vehicle_left_photo": "vehicle_left",
        "vehicle_right_photo": "vehicle_right",
        "vehicle_interior_photo": "vehicle_interior",
        "vehicle_plate_photo": "vehicle_plate",
    }
    return {
        document_type
        for prefix, document_type in mapping.items()
        if values.get(f"{prefix}_file_id") is not None or values.get(f"{prefix}_url") is not None
    }
