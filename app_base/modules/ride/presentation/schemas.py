"""Pydantic request/response schemas for the ride endpoints.

Shape matches the API contract (`DiddiGo_Contrat_API.md` §2):
  - `PointPayload` is shared between pricing estimate and ride creation.
  - `RideCreateRequest.scheduled_at` accepts ISO 8601 or null (immediate ride).
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field, field_validator, model_validator


class PointPayload(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)
    address: str | None = None


class PlaceSearchResponseItem(BaseModel):
    label: str
    lat: float
    lng: float


class PricingEstimateRequest(BaseModel):
    pickup: PointPayload
    dropoff: PointPayload
    vehicle_category: str = Field(default="standard")
    comfort_level: str = Field(default="standard")
    campaign_id: str | None = Field(default=None, min_length=1, max_length=120)
    # From the FISSA deep link (ticket 282). It never fails a quote: a bad value is ignored.
    fissa_ref: UUID | None = None

    @field_validator("fissa_ref", mode="before")
    @classmethod
    def _ignore_malformed_fissa_ref(cls, value: object) -> UUID | None:
        try:
            return UUID(str(value))
        except ValueError:
            return None


class RideCreateRequest(BaseModel):
    quote_id: UUID
    payment_method: Literal["cash", "mobile_money"] = "cash"
    scheduled_at: datetime | None = None  # null = ride immédiat, sinon ISO 8601


class RideStatusUpdateRequest(BaseModel):
    status: str


class EarlyStopResponse(BaseModel):
    ride_id: UUID
    status: str
    completion_reason: str | None = None
    requested_at: datetime | None = None
    expires_at: datetime | None = None
    confirmed_at: datetime | None = None
    provisional: bool
    amount: int
    currency: str


class RideStartRequest(BaseModel):
    code: str = Field(pattern=r"^\d{6}$")


class RideCancelRequest(BaseModel):
    reason: str


class RideRatingRequest(BaseModel):
    # Keep range validation in the application service so callers receive the
    # documented business error envelope instead of a generic schema error.
    rating: int
    comment: str | None = None


class PersonalScoreMetricsResponse(BaseModel):
    total_rides: int
    eligible_rides: int
    completed_rides: int
    cancelled_rides: int
    emergency_reports: int
    rating_count: int
    rating_avg: float | None = None
    completion_rate: float
    cancellation_rate: float


class PersonalScoreResponse(BaseModel):
    subject_type: Literal["passenger", "driver"]
    subject_id: UUID
    score_value: float
    score_level: Literal["new", "excellent", "good", "fair", "risk"]
    score_status: Literal["insufficient_data", "stable"]
    reason_codes: list[str]
    last_calculated_at: datetime
    sample_size: int
    metrics: PersonalScoreMetricsResponse


class MyScoresResponse(BaseModel):
    user_id: UUID
    service: Literal["diddigo"]
    passenger_score: PersonalScoreResponse
    driver_score: PersonalScoreResponse | None = None


class RideScoreMetricsResponse(BaseModel):
    ride_status: str
    rating_count: int
    rating_avg: float | None = None
    emergency_status: str | None = None
    cancellation_reason: str | None = None


class RideScoreResponse(BaseModel):
    ride_id: UUID
    subject_type: Literal["trip"]
    score_value: float
    score_level: Literal["new", "excellent", "good", "fair", "risk"]
    score_status: Literal["provisional", "stable"]
    reason_codes: list[str]
    last_calculated_at: datetime
    sample_size: int
    metrics: RideScoreMetricsResponse


class RideRatingResponse(BaseModel):
    id: UUID
    ride_id: UUID
    rating: int
    rater_role: Literal["passenger", "driver"]


class RideDestinationUpdateRequest(BaseModel):
    dropoff: PointPayload


class RideStopCreateRequest(BaseModel):
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    address: str | None = Field(default=None, max_length=500)
    note: str | None = Field(default=None, max_length=500)


class RidePricePreviewResponse(BaseModel):
    """The price if the stop were added (or the destination moved), before the passenger confirms."""

    ride_id: UUID
    current_fare: int | None = Field(description="Trip price now (XOF), without waiting fees and supplements.")
    new_fare: int = Field(description="Trip price with the change (XOF). Nothing is saved.")
    difference: int | None = Field(description="new_fare - current_fare, to show '+X F'.")
    currency: str
    surge_amount: int = Field(description="Share of new_fare due to the surge (the 'Forte demande' line).")
    distance_km: float
    duration_seconds: int


class RideStopResponse(BaseModel):
    id: UUID
    ride_id: UUID
    sequence: int
    latitude: float
    longitude: float
    address: str | None = None
    note: str | None = None
    created_at: datetime | None = None


class RideSupplementCreateRequest(BaseModel):
    type: str | None = Field(default=None, min_length=1, max_length=40)
    amount: Decimal | None = Field(default=None, gt=0)
    custom_label: str | None = Field(default=None, min_length=1, max_length=120)
    reason: str | None = Field(default=None, min_length=1, max_length=120)

    @model_validator(mode="after")
    def normalize_legacy_reason(self) -> RideSupplementCreateRequest:
        # `reason` was the original category field. Keep accepting it during
        # the migration while exposing the clearer `type` contract.
        if self.type is None:
            self.type = self.reason
        if self.type is None:
            raise ValueError("type is required")
        if self.type.strip().lower() == "other" and self.custom_label is None:
            raise ValueError("custom_label is required when type is other")
        return self


class RideSupplementDecisionRequest(BaseModel):
    decision: str = Field(pattern="^(accepted|disputed)$")


class RideLocationSamplePayload(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)
    recorded_at: datetime | None = None
    heading: int | None = Field(default=None, ge=0, le=359)
    speed_kmh: float | None = Field(default=None, ge=0)
    accuracy_m: float | None = Field(default=None, ge=0)
    source: str = Field(default="driver")


class RideLocationSamplesRequest(BaseModel):
    batch_id: UUID | None = None
    samples: list[RideLocationSamplePayload] = Field(min_length=1, max_length=120)


class RideLocationSamplesResponse(BaseModel):
    ride_id: UUID
    batch_id: UUID
    accepted_samples: int
    replayed: bool


class PreRideArrivalResponse(BaseModel):
    ride_id: UUID
    status: str
    arrived_at: datetime
    waiting_started_at: datetime
    free_seconds: int
    no_show_after_seconds: int
    price_per_minute_xof: int


class RideArrivalResponse(BaseModel):
    """Arrival and pre-departure waiting settings, safe to restore after reconnect."""

    arrived_at: datetime | None = None
    waiting_started_at: datetime | None = None
    waiting_seconds: int
    waiting_fee: int | None = None
    free_seconds: int
    price_per_minute_xof: int
    no_show_after_seconds: int


class RidePointResponse(BaseModel):
    lat: float | None = None
    lng: float | None = None
    address: str | None = None


class RideHistoryItemResponse(BaseModel):
    id: UUID
    status: str
    completion_reason: str | None = None
    final_fare: int | None = None
    currency: str
    requested_at: datetime | None = None
    completed_at: datetime | None = None
    cancelled_at: datetime | None = None
    pickup_address: str | None = None
    dropoff_address: str | None = None
    pickup: RidePointResponse
    dropoff: RidePointResponse
    planned_distance_km: float | None = Field(default=None, description="Distance du devis, en kilomètres.")
    actual_distance_km: float | None = Field(default=None, description="Distance mesurée ; null si indisponible.")
    trace_analysis_status: str | None = None


class RideHistoryPagination(BaseModel):
    page: int
    page_size: int
    total_items: int
    total_pages: int


class RideHistoryResponse(BaseModel):
    data: list[RideHistoryItemResponse]
    pagination: RideHistoryPagination


class RidePassengerResponse(BaseModel):
    id: UUID = Field(
        description="DiddiFreeID user id of the passenger: the `target_user_id` of a DiddiComms call (ticket 674)."
    )
    full_name: str | None = None
    phone: str | None = None  # the passenger, an admin, or the assigned driver while the ride is live (ticket 510)


class RideVehiclePublicResponse(BaseModel):
    make: str | None = None
    model: str | None = None
    color: str | None = None
    plate_number: str | None = None
    category: str
    comfort_level: str


class RideDriverResponse(BaseModel):
    id: UUID = Field(description="Driver profile id.")
    user_id: UUID = Field(
        description="DiddiFreeID user id of the driver: the `target_user_id` of a DiddiComms call (ticket 637)."
    )
    full_name: str | None = None
    rating_avg: float
    rating_count: int
    rating_status: Literal["new", "rated"]
    phone: str | None = None
    photo_url: str | None = None
    vehicle: RideVehiclePublicResponse | None = None


class RidePricingResponse(BaseModel):
    base_fare: int | None = None
    distance_fare: int | None = None
    duration_fare: int | None = None
    surge_multiplier: float
    surge_amount: int | None = Field(
        default=None,
        description="Share of the trip price (estimated_fare) due to the surge, for the receipt line "
        "'Forte demande'. 0 without surge or when the minimum fare decided the price. Null when the "
        "viewer may not see the money.",
    )
    surge_cap: float
    commission_rate: float
    comfort_multiplier: float
    platform_commission: int | None = None
    driver_payout_estimate: int | None = None
    actual_distance_km: float | None = None
    actual_duration_seconds: int | None = None
    actual_pricing_fare: int | None = None
    pricing_delta: int | None = None
    waiting_fee: int | None = None
    waiting_rate_per_minute: int | None = None


class RideTraceAnalysisResponse(BaseModel):
    status: str
    error_code: str | None = None
    recommendation: str | None = None
    quality_label: str | None = None
    quality_score: float | None = None
    points_count: int | None = None
    usable_points_count: int | None = None


class RideWaitingResponse(BaseModel):
    active: bool
    started_at: datetime | None = None
    duration_seconds: int
    fee: int | None = None
    rate_per_minute: int | None = None


class RidePaymentResponse(BaseModel):
    method: Literal["cash", "mobile_money"]
    transaction_id: UUID | None = None
    ready: bool


class RideRewardsResponse(BaseModel):
    campaign_id: str | None = None
    discount_amount_minor: int = 0
    client_payable_amount: int | None = None
    status: str | None = None
    # Offer block relayed from DiddiRewards, frozen at order time (ticket 040). Null without offer.
    offer: dict[str, Any] | None = None


class RideEarlyStopResponse(BaseModel):
    requested_at: datetime | None = None
    expires_at: datetime | None = None
    confirmed_at: datetime | None = None


class RideStartAuthorizationResponse(BaseModel):
    code: str | None = None
    qr_payload: str | None = None
    attempts: int | None = None
    blocked: bool
    used_at: datetime | None = None


class RideEmergencyResponse(BaseModel):
    status: str | None = None
    requested_at: datetime | None = None
    support_notified: bool = Field(
        default=False,
        description="The last SOS of the ride reached the support by at least one automatic channel. "
        "False when the ride never had an SOS.",
    )


class RideDriverLocationResponse(BaseModel):
    lat: float
    lng: float
    at: datetime = Field(description="When the driver app sent this position.")


class RideDetailResponse(BaseModel):
    """Canonical read model returned by ride detail and active-ride recovery."""

    id: UUID
    status: str
    completion_reason: str | None = None
    passenger: RidePassengerResponse
    driver: RideDriverResponse | None = None
    driver_location: RideDriverLocationResponse | None = Field(
        default=None,
        description="Driver's recent position, for the passenger and an admin while the ride is live "
        "(fallback when the WebSocket is down). Null when unknown or older than the presence window.",
    )
    pickup: RidePointResponse
    dropoff: RidePointResponse
    stops: list[RideStopResponse] = Field(default_factory=list)
    vehicle_category: str
    comfort_level: str
    estimated_fare: int | None = None
    final_fare: int | None = None
    rewards: RideRewardsResponse
    currency: str
    distance_km: float | None = None
    duration_seconds: int | None = None
    pricing: RidePricingResponse
    trace_analysis: RideTraceAnalysisResponse
    waiting: RideWaitingResponse
    payment: RidePaymentResponse
    quote_id: UUID | None = None
    early_stop: RideEarlyStopResponse
    arrival: RideArrivalResponse
    start_authorization: RideStartAuthorizationResponse
    emergency: RideEmergencyResponse
    requested_at: datetime | None = None
    matched_at: datetime | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None


class DriverVehicleCapabilityResponse(BaseModel):
    id: UUID
    status: str
    active: bool
    category: str
    comfort_level: str
    owner_type: str
    partner_id: UUID | None = None


class DriverProfessionalProfileResponse(BaseModel):
    type: Literal["driver"]
    exists: bool
    status: str
    verification_status: str
    can_go_online: bool
    blocking_reasons: list[str]
    driver_profile_id: UUID | None = None
    vehicle: DriverVehicleCapabilityResponse | None = None
    score: float | None = None
    online_requirements: dict[str, dict] | None = None


class ConsumerCapabilityResponse(BaseModel):
    type: Literal["passenger"]
    enabled: bool
    status: str
    blocking_reasons: list[str]


class ProMetiersResponse(BaseModel):
    scope: Literal["diddigo_local"]
    user_id: UUID
    metiers: list[DriverProfessionalProfileResponse]
    consumer: ConsumerCapabilityResponse


class RideSupplementResponse(BaseModel):
    id: UUID
    ride_id: UUID
    amount: int
    reason: str
    type: Literal["toll", "parking", "baggage_standard", "baggage_large", "other"]
    custom_label: str | None = None
    source: Literal["catalog"]
    status: Literal["pending", "accepted", "disputed"]
    created_by_user_id: UUID | None = None
    created_at: datetime | None = None
    decided_by_user_id: UUID | None = None
    decided_at: datetime | None = None


class RideSupplementListResponse(BaseModel):
    items: list[RideSupplementResponse]
    supplements_total: int


class RideSupplementCatalogItem(BaseModel):
    type: Literal["toll", "parking", "baggage_standard", "baggage_large", "other"]
    label: str
    amount_xof: int | None = None
    minimum_amount_xof: int | None = None
    maximum_amount_xof: int | None = None
    requires_custom_label: bool = False


class RideSupplementCatalogResponse(BaseModel):
    currency: Literal["XOF"]
    items: list[RideSupplementCatalogItem]


class RideEmergencyRequest(BaseModel):
    note: str | None = Field(default=None, max_length=500)


class EmergencyContactUpsertRequest(BaseModel):
    contact_name: str | None = Field(default=None, max_length=160)
    phone: str | None = Field(default=None, max_length=32)
    email: str | None = Field(default=None, max_length=254)
    relationship: str | None = Field(default=None, max_length=80)
