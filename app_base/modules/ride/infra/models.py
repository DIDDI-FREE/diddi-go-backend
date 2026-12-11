"""Ride module — PostgreSQL tables in the `ride` schema.

Mirrors architecture doc §3.2 exactly:
    ride.driver_profiles
    ride.vehicles
    ride.rides                              (includes PostGIS GEOGRAPHY columns)
    ride.ride_status_history
    ride.ride_route_points                  (PostGIS GEOGRAPHY column)
    ride.pricing_rules
    ride.ride_ratings                       (CHECK rating 1..5, UNIQUE ride_id+rater_role)

Spatial columns (`pickup_location`, `dropoff_location`, `ride_route_points.location`)
use GeoAlchemy2 `Geography(geometry_type='POINT', srid=4326)` — WGS84 coords
in degrees, distances in meters on the sphere. This matches the architecture
doc SQL which specifies `GEOGRAPHY(POINT, 4326)`.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from geoalchemy2 import Geography
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app_base.core.database import Base

_PG_UUID = PG_UUID(as_uuid=True)


class DriverProfileModel(Base):
    __tablename__ = "driver_profiles"
    __table_args__ = {"schema": "ride"}

    id: Mapped[UUID] = mapped_column(
        _PG_UUID, primary_key=True, server_default=text("uuid_generate_v4()"),
    )
    user_id: Mapped[UUID] = mapped_column(
        _PG_UUID,
        ForeignKey("auth.users.id"),
        unique=True,
        nullable=False,
    )
    license_number: Mapped[str] = mapped_column(String(50), nullable=False)
    license_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    legal_name: Mapped[str | None] = mapped_column(String(160), nullable=True)
    birth_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    residence_address: Mapped[str | None] = mapped_column(Text, nullable=True)
    license_document_file_id: Mapped[UUID | None] = mapped_column(_PG_UUID, nullable=True)
    license_back_document_file_id: Mapped[UUID | None] = mapped_column(_PG_UUID, nullable=True)
    national_id_document_file_id: Mapped[UUID | None] = mapped_column(_PG_UUID, nullable=True)
    national_id_back_document_file_id: Mapped[UUID | None] = mapped_column(_PG_UUID, nullable=True)
    selfie_document_file_id: Mapped[UUID | None] = mapped_column(_PG_UUID, nullable=True)
    profile_photo_file_id: Mapped[UUID | None] = mapped_column(_PG_UUID, nullable=True)
    license_document_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    license_back_document_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    national_id_document_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    national_id_back_document_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    selfie_document_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    license_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    national_id_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    kyc_submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    kyc_reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    kyc_review_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    kyc_status: Mapped[str] = mapped_column(
        String(30), nullable=False, default="pending_verification",
    )
    kyc_document_reviews: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    kyc_review_history: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="pending_verification",
    )  # pending_verification | active | suspended | offline
    rating_avg: Mapped[Decimal] = mapped_column(
        Numeric(3, 2), nullable=False, default=Decimal("5.00"), server_default="5.00",
    )
    rating_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    is_review_account: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()"),
    )


class VehicleModel(Base):
    __tablename__ = "vehicles"
    __table_args__ = {"schema": "ride"}

    id: Mapped[UUID] = mapped_column(
        _PG_UUID, primary_key=True, server_default=text("uuid_generate_v4()"),
    )
    driver_id: Mapped[UUID] = mapped_column(
        _PG_UUID,
        ForeignKey("ride.driver_profiles.id", ondelete="CASCADE"),
        nullable=False,
    )
    plate_number: Mapped[str] = mapped_column(String(20), unique=True, nullable=False)
    make: Mapped[str | None] = mapped_column(String(50), nullable=True)
    model: Mapped[str | None] = mapped_column(String(50), nullable=True)
    color: Mapped[str | None] = mapped_column(String(30), nullable=True)
    registration_document_file_id: Mapped[UUID | None] = mapped_column(_PG_UUID, nullable=True)
    insurance_document_file_id: Mapped[UUID | None] = mapped_column(_PG_UUID, nullable=True)
    technical_inspection_document_file_id: Mapped[UUID | None] = mapped_column(_PG_UUID, nullable=True)
    transport_authorization_document_file_id: Mapped[UUID | None] = mapped_column(_PG_UUID, nullable=True)
    vehicle_photo_file_id: Mapped[UUID | None] = mapped_column(_PG_UUID, nullable=True)
    vehicle_front_photo_file_id: Mapped[UUID | None] = mapped_column(_PG_UUID, nullable=True)
    vehicle_back_photo_file_id: Mapped[UUID | None] = mapped_column(_PG_UUID, nullable=True)
    vehicle_left_photo_file_id: Mapped[UUID | None] = mapped_column(_PG_UUID, nullable=True)
    vehicle_right_photo_file_id: Mapped[UUID | None] = mapped_column(_PG_UUID, nullable=True)
    vehicle_interior_photo_file_id: Mapped[UUID | None] = mapped_column(_PG_UUID, nullable=True)
    vehicle_plate_photo_file_id: Mapped[UUID | None] = mapped_column(_PG_UUID, nullable=True)
    registration_document_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    insurance_document_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    technical_inspection_document_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    transport_authorization_document_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    vehicle_photo_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    vehicle_front_photo_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    vehicle_back_photo_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    vehicle_left_photo_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    vehicle_right_photo_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    vehicle_interior_photo_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    vehicle_plate_photo_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    verification_status: Mapped[str] = mapped_column(String(30), nullable=False, default="pending_verification")
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    review_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    document_reviews: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    review_history: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    owner_type: Mapped[str] = mapped_column(String(20), nullable=False, default="driver")
    partner_id: Mapped[UUID | None] = mapped_column(_PG_UUID, ForeignKey("partner.partners.id"), nullable=True)
    category: Mapped[str] = mapped_column(String(20), nullable=False, default="standard")  # standard | comfort | van
    comfort_level: Mapped[str] = mapped_column(String(20), nullable=False, default="standard")
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()"),
    )


class RideModel(Base):
    __tablename__ = "rides"
    __table_args__ = (
        Index(
            "uq_rides_one_active_per_driver",
            "driver_id",
            unique=True,
            postgresql_where=text(
                "driver_id IS NOT NULL AND status IN "
                "('matched', 'driver_en_route', 'arrived', 'in_progress', 'waiting')",
            ),
        ),
        {"schema": "ride"},
    )

    id: Mapped[UUID] = mapped_column(
        _PG_UUID, primary_key=True, server_default=text("uuid_generate_v4()"),
    )
    passenger_user_id: Mapped[UUID] = mapped_column(
        _PG_UUID,
        ForeignKey("auth.users.id"),
        nullable=False,
        index=True,
    )
    driver_id: Mapped[UUID | None] = mapped_column(
        _PG_UUID,
        ForeignKey("ride.driver_profiles.id"),
        nullable=True,
    )
    vehicle_id: Mapped[UUID | None] = mapped_column(
        _PG_UUID,
        ForeignKey("ride.vehicles.id"),
        nullable=True,
    )
    # NOTE: the architecture doc specifies VARCHAR(20), but the longest status
    # value it defines — `cancelled_by_passenger` — is 22 characters, so a
    # passenger cancellation would fail at the DB level. Widened to 30 to hold
    # every value in the enum with headroom for the future `payment_pending`
    # status the API contract reserves.
    status: Mapped[str] = mapped_column(String(30), nullable=False, index=True, default="requested")
    vehicle_category: Mapped[str] = mapped_column(String(20), nullable=False, default="standard")
    comfort_level: Mapped[str] = mapped_column(String(20), nullable=False, default="standard")
    is_review_account: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    # -- Spatial columns: WGS84 geography (degrees); distances computed in meters on the sphere.
    pickup_location = mapped_column(Geography(geometry_type="POINT", srid=4326), nullable=False)
    pickup_address: Mapped[str | None] = mapped_column(Text, nullable=True)
    dropoff_location = mapped_column(Geography(geometry_type="POINT", srid=4326), nullable=False)
    dropoff_address: Mapped[str | None] = mapped_column(Text, nullable=True)
    # -- Timestamps
    scheduled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    requested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()"),
    )
    matched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    arrived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancellation_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    completion_reason: Mapped[str | None] = mapped_column(String(40), nullable=True)
    early_stop_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    early_stop_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    early_stop_requested_by_user_id: Mapped[UUID | None] = mapped_column(_PG_UUID, nullable=True)
    early_stop_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # -- Pricing (XOF has no sub-unit → stored as integer-equivalent decimals)
    estimated_fare: Mapped[Decimal | None] = mapped_column(Numeric(10, 2), nullable=True)
    final_fare: Mapped[Decimal | None] = mapped_column(Numeric(10, 2), nullable=True)
    waiting_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    waiting_duration_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    waiting_fee: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False, default=Decimal("0"))
    waiting_rate_per_minute: Mapped[Decimal | None] = mapped_column(Numeric(10, 2), nullable=True)
    pre_ride_wait_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    pre_ride_wait_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    pre_ride_wait_fee: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False, default=Decimal("0"))
    supplements_total: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False, default=Decimal("0"))
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="XOF")
    distance_km: Mapped[Decimal | None] = mapped_column(Numeric(6, 2), nullable=True)  # from DiddiMap
    duration_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)  # from DiddiMap
    base_fare: Mapped[Decimal | None] = mapped_column(Numeric(10, 2), nullable=True)
    distance_fare: Mapped[Decimal | None] = mapped_column(Numeric(10, 2), nullable=True)
    duration_fare: Mapped[Decimal | None] = mapped_column(Numeric(10, 2), nullable=True)
    surge_multiplier: Mapped[Decimal] = mapped_column(Numeric(4, 2), nullable=False, default=Decimal("1.00"))
    surge_cap: Mapped[Decimal] = mapped_column(Numeric(4, 2), nullable=False, default=Decimal("1.60"))
    commission_rate: Mapped[Decimal] = mapped_column(Numeric(4, 2), nullable=False, default=Decimal("0.18"))
    driver_payout_estimate: Mapped[Decimal | None] = mapped_column(Numeric(10, 2), nullable=True)
    platform_commission: Mapped[Decimal | None] = mapped_column(Numeric(10, 2), nullable=True)
    actual_distance_km: Mapped[Decimal | None] = mapped_column(Numeric(8, 3), nullable=True)
    actual_duration_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    actual_pricing_fare: Mapped[Decimal | None] = mapped_column(Numeric(10, 2), nullable=True)
    pricing_delta: Mapped[Decimal | None] = mapped_column(Numeric(10, 2), nullable=True)
    map_trace_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    trace_analysis_status: Mapped[str | None] = mapped_column(String(30), nullable=True)
    trace_analysis_error_code: Mapped[str | None] = mapped_column(String(80), nullable=True)
    trace_recommendation: Mapped[str | None] = mapped_column(String(80), nullable=True)
    trace_quality_label: Mapped[str | None] = mapped_column(String(40), nullable=True)
    trace_quality_score: Mapped[Decimal | None] = mapped_column(Numeric(5, 4), nullable=True)
    trace_points_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    trace_usable_points_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    payment_method: Mapped[str] = mapped_column(String(20), nullable=False, default="cash")
    quote_id: Mapped[UUID | None] = mapped_column(_PG_UUID, nullable=True, unique=True)
    rewards_campaign_id: Mapped[str | None] = mapped_column(String(120), nullable=True)
    rewards_entitlement_id: Mapped[UUID | None] = mapped_column(_PG_UUID, nullable=True)
    rewards_campaign_version_id: Mapped[UUID | None] = mapped_column(_PG_UUID, nullable=True)
    rewards_discount_amount: Mapped[Decimal | None] = mapped_column(Numeric(10, 2), nullable=True)
    rewards_reservation_id: Mapped[UUID | None] = mapped_column(_PG_UUID, nullable=True)
    rewards_consumption_id: Mapped[UUID | None] = mapped_column(_PG_UUID, nullable=True)
    rewards_status: Mapped[str | None] = mapped_column(String(30), nullable=True)
    rewards_offer: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    start_code_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    start_code_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    start_code_blocked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    start_code_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # -- Cross-module reference (resolved via payment_module, never via direct SQL)
    payment_transaction_id: Mapped[UUID | None] = mapped_column(_PG_UUID, nullable=True)
    share_token: Mapped[str | None] = mapped_column(String(80), nullable=True, unique=True)
    share_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    emergency_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    emergency_status: Mapped[str | None] = mapped_column(String(30), nullable=True)
    emergency_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()"),
    )


class RideQuoteModel(Base):
    __tablename__ = "ride_quotes"
    __table_args__ = (
        Index("ix_ride_quotes_passenger_expires", "passenger_user_id", "expires_at"),
        {"schema": "ride"},
    )

    id: Mapped[UUID] = mapped_column(_PG_UUID, primary_key=True)
    passenger_user_id: Mapped[UUID] = mapped_column(_PG_UUID, ForeignKey("auth.users.id"), nullable=False)
    pickup_lat: Mapped[Decimal] = mapped_column(Numeric(9, 6), nullable=False)
    pickup_lng: Mapped[Decimal] = mapped_column(Numeric(9, 6), nullable=False)
    pickup_address: Mapped[str | None] = mapped_column(Text, nullable=True)
    dropoff_lat: Mapped[Decimal] = mapped_column(Numeric(9, 6), nullable=False)
    dropoff_lng: Mapped[Decimal] = mapped_column(Numeric(9, 6), nullable=False)
    dropoff_address: Mapped[str | None] = mapped_column(Text, nullable=True)
    vehicle_category: Mapped[str] = mapped_column(String(20), nullable=False)
    comfort_level: Mapped[str] = mapped_column(String(20), nullable=False)
    estimated_fare: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    distance_km: Mapped[Decimal] = mapped_column(Numeric(8, 3), nullable=False)
    duration_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    base_fare: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    distance_fare: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    duration_fare: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    surge_multiplier: Mapped[Decimal] = mapped_column(Numeric(4, 2), nullable=False)
    surge_cap: Mapped[Decimal] = mapped_column(Numeric(4, 2), nullable=False)
    commission_rate: Mapped[Decimal] = mapped_column(Numeric(5, 4), nullable=False)
    platform_commission: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    driver_payout_estimate: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    tariff_version: Mapped[str] = mapped_column(String(80), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ride_id: Mapped[UUID | None] = mapped_column(_PG_UUID, nullable=True, unique=True)
    rewards_campaign_id: Mapped[str | None] = mapped_column(String(120), nullable=True)
    rewards_entitlement_id: Mapped[UUID | None] = mapped_column(_PG_UUID, nullable=True)
    rewards_campaign_version_id: Mapped[UUID | None] = mapped_column(_PG_UUID, nullable=True)
    rewards_discount_amount: Mapped[Decimal | None] = mapped_column(Numeric(10, 2), nullable=True)
    rewards_final_amount: Mapped[Decimal | None] = mapped_column(Numeric(10, 2), nullable=True)
    rewards_reason: Mapped[str | None] = mapped_column(String(120), nullable=True)
    rewards_quote_id: Mapped[UUID | None] = mapped_column(_PG_UUID, nullable=True)
    rewards_offer: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    # FISSA search this quote comes from (ticket 282). No foreign key: retention deletes searches.
    fissa_search_id: Mapped[UUID | None] = mapped_column(_PG_UUID, nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"))


class FissaSearchModel(Base):
    """One answered FISSA price search (ticket 282). Positions are rounded, no user."""

    __tablename__ = "fissa_searches"
    __table_args__ = {"schema": "ride"}

    id: Mapped[UUID] = mapped_column(_PG_UUID, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    pickup_lat: Mapped[Decimal] = mapped_column(Numeric(6, 3), nullable=False)
    pickup_lng: Mapped[Decimal] = mapped_column(Numeric(6, 3), nullable=False)
    dropoff_lat: Mapped[Decimal] = mapped_column(Numeric(6, 3), nullable=False)
    dropoff_lng: Mapped[Decimal] = mapped_column(Numeric(6, 3), nullable=False)
    offers_count: Mapped[int] = mapped_column(Integer, nullable=False)
    any_available: Mapped[bool] = mapped_column(Boolean, nullable=False)
    offers: Mapped[list] = mapped_column(JSONB, nullable=False)
    response_ms: Mapped[int] = mapped_column(Integer, nullable=False)


class RideStatusHistoryModel(Base):
    __tablename__ = "ride_status_history"
    __table_args__ = {"schema": "ride"}

    id: Mapped[UUID] = mapped_column(
        _PG_UUID, primary_key=True, server_default=text("uuid_generate_v4()"),
    )
    ride_id: Mapped[UUID] = mapped_column(
        _PG_UUID,
        ForeignKey("ride.rides.id", ondelete="CASCADE"),
        nullable=False,
    )
    # Same widening as ride.rides.status — see the note there.
    from_status: Mapped[str | None] = mapped_column(String(30), nullable=True)
    to_status: Mapped[str] = mapped_column(String(30), nullable=False)
    changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()"),
    )
    # SQLAlchemy Declarative reserves the `metadata` attribute name on `Table`.
    # The column is named `metadata` in the DB, but accessible in Python as
    # `extra` (mapped via the positional name arg of mapped_column).
    extra: Mapped[dict | None] = mapped_column("metadata", JSONB, nullable=True)


class RideEmergencyEventModel(Base):
    __tablename__ = "ride_emergency_events"
    __table_args__ = (
        UniqueConstraint("ride_id", "sequence", name="uq_ride_emergency_event_sequence"),
        Index("ix_ride_emergency_events_ride_requested", "ride_id", "requested_at"),
        {"schema": "ride"},
    )

    id: Mapped[UUID] = mapped_column(_PG_UUID, primary_key=True)
    ride_id: Mapped[UUID] = mapped_column(
        _PG_UUID,
        ForeignKey("ride.rides.id", ondelete="CASCADE"),
        nullable=False,
    )
    actor_user_id: Mapped[UUID] = mapped_column(_PG_UUID, nullable=False)
    actor_role: Mapped[str] = mapped_column(String(30), nullable=False)
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    contact_notified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    notification_results: Mapped[list | None] = mapped_column(JSONB, nullable=True)


class RideRoutePointModel(Base):
    """Sampled trajectory points along a completed ride — stored at low frequency
    (not the high-rate live stream, which stays in Redis). Architecture doc §3.2."""

    __tablename__ = "ride_route_points"
    __table_args__ = {"schema": "ride"}

    # BIGSERIAL — SQLAlchemy maps `BigInteger` + primary key to `BIGSERIAL`
    # on PostgreSQL when the column has an integer default strategy. Route
    # points are insert-only and indexed by `(ride_id, recorded_at)` for
    # time-series queries.
    id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, autoincrement=True,
    )
    ride_id: Mapped[UUID] = mapped_column(
        _PG_UUID,
        ForeignKey("ride.rides.id", ondelete="CASCADE"),
        nullable=False,
    )
    location = mapped_column(Geography(geometry_type="POINT", srid=4326), nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    heading: Mapped[int | None] = mapped_column(Integer, nullable=True)
    speed_kmh: Mapped[Decimal | None] = mapped_column(Numeric(7, 2), nullable=True)
    accuracy_m: Mapped[Decimal | None] = mapped_column(Numeric(7, 2), nullable=True)
    source: Mapped[str] = mapped_column(String(20), nullable=False, default="driver")
    extra: Mapped[dict | None] = mapped_column("metadata", JSONB, nullable=True)


class RideLocationBatchModel(Base):
    """Idempotency receipt for one durable GPS sample batch."""

    __tablename__ = "ride_location_batches"
    __table_args__ = (
        UniqueConstraint("ride_id", "batch_id", name="uq_ride_location_batch"),
        Index("ix_ride_location_batches_ride_created", "ride_id", "created_at"),
        {"schema": "ride"},
    )

    id: Mapped[UUID] = mapped_column(
        _PG_UUID, primary_key=True, server_default=text("uuid_generate_v4()"),
    )
    ride_id: Mapped[UUID] = mapped_column(
        _PG_UUID,
        ForeignKey("ride.rides.id", ondelete="CASCADE"),
        nullable=False,
    )
    batch_id: Mapped[UUID] = mapped_column(_PG_UUID, nullable=False)
    actor_user_id: Mapped[UUID] = mapped_column(_PG_UUID, nullable=False)
    samples_count: Mapped[int] = mapped_column(Integer, nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(),
    )


class PricingRuleModel(Base):
    """Per-city, per-vehicle-category fare configuration. Architecture doc §3.2."""

    __tablename__ = "pricing_rules"
    __table_args__ = {"schema": "ride"}

    id: Mapped[UUID] = mapped_column(
        _PG_UUID, primary_key=True, server_default=text("uuid_generate_v4()"),
    )
    city: Mapped[str] = mapped_column(String(50), nullable=False)
    vehicle_category: Mapped[str] = mapped_column(
        String(20), nullable=False, default="standard",
    )
    base_fare: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    price_per_km: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    price_per_min: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    min_fare: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    surge_multiplier: Mapped[Decimal] = mapped_column(
        Numeric(3, 2), nullable=False, default=Decimal("1.00"),
    )  # capped by product policy — see infra doc §plafond x1.6
    # `floor`: compared with traffic and demand, the highest wins. `fixed`: replaces them (ticket 502).
    surge_mode: Mapped[str] = mapped_column(
        String(10), nullable=False, default="floor", server_default=text("'floor'"),
    )
    active_from: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()"),
    )
    active_to: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class RideRatingModel(Base):
    """Post-ride rating. One per role per ride (UNIQUE constraint enforced at DB
    level). Architecture doc §3.2 — CHECK 1..5 on the rating column."""

    __tablename__ = "ride_ratings"
    __table_args__ = (
        CheckConstraint("rating BETWEEN 1 AND 5", name="ride_ratings_rating_check"),
        UniqueConstraint("ride_id", "rater_role", name="ride_ratings_ride_rater_unique"),
        {"schema": "ride"},
    )

    id: Mapped[UUID] = mapped_column(
        _PG_UUID, primary_key=True, server_default=text("uuid_generate_v4()"),
    )
    ride_id: Mapped[UUID] = mapped_column(
        _PG_UUID,
        ForeignKey("ride.rides.id", ondelete="CASCADE"),
        nullable=False,
    )
    rater_role: Mapped[str] = mapped_column(
        String(10), nullable=False,
    )  # 'passenger' | 'driver'
    rating: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()"),
    )


class RideStopModel(Base):
    """Extra stop added mid-ride (SCRUM-524 #2)."""

    __tablename__ = "ride_stops"
    __table_args__ = {"schema": "ride"}

    id: Mapped[UUID] = mapped_column(
        _PG_UUID, primary_key=True, server_default=text("uuid_generate_v4()"),
    )
    ride_id: Mapped[UUID] = mapped_column(
        _PG_UUID,
        ForeignKey("ride.rides.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    sequence: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    latitude: Mapped[float] = mapped_column(Numeric(9, 6), nullable=False)
    longitude: Mapped[float] = mapped_column(Numeric(9, 6), nullable=False)
    address: Mapped[str | None] = mapped_column(Text, nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()"),
    )


class RideSupplementModel(Base):
    """Fare add-on proposal. Only accepted rows contribute to the ride fare."""

    __tablename__ = "ride_supplements"
    __table_args__ = (
        CheckConstraint("amount > 0", name="ride_supplements_amount_positive"),
        CheckConstraint(
            "status IN ('pending', 'accepted', 'disputed')",
            name="ride_supplements_status_valid",
        ),
        {"schema": "ride"},
    )

    id: Mapped[UUID] = mapped_column(
        _PG_UUID, primary_key=True, server_default=text("uuid_generate_v4()"),
    )
    ride_id: Mapped[UUID] = mapped_column(
        _PG_UUID,
        ForeignKey("ride.rides.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    amount: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    reason: Mapped[str] = mapped_column(String(120), nullable=False)
    custom_label: Mapped[str | None] = mapped_column(String(120), nullable=True)
    source: Mapped[str] = mapped_column(String(10), nullable=False, default="manual")
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    created_by_user_id: Mapped[UUID | None] = mapped_column(_PG_UUID, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()"),
    )
    decided_by_user_id: Mapped[UUID | None] = mapped_column(_PG_UUID, nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class EmergencyContactModel(Base):
    __tablename__ = "emergency_contacts"
    __table_args__ = {"schema": "ride"}

    id: Mapped[UUID] = mapped_column(
        _PG_UUID, primary_key=True, server_default=text("uuid_generate_v4()"),
    )
    user_id: Mapped[UUID] = mapped_column(
        _PG_UUID,
        ForeignKey("auth.users.id"),
        unique=True,
        nullable=False,
        index=True,
    )
    contact_name: Mapped[str | None] = mapped_column(String(160), nullable=True)
    phone: Mapped[str | None] = mapped_column(String(32), nullable=True)
    email: Mapped[str | None] = mapped_column(String(254), nullable=True)
    relationship: Mapped[str | None] = mapped_column(String(80), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()"),
    )


class DriverCapabilityProjectionStateModel(Base):
    __tablename__ = "driver_capability_projection_states"
    __table_args__ = {"schema": "ride"}

    user_id: Mapped[UUID] = mapped_column(
        _PG_UUID, ForeignKey("auth.users.id", ondelete="CASCADE"), primary_key=True,
    )
    projection_version: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    desired_operational_status: Mapped[str | None] = mapped_column(String(50), nullable=True)
    desired_actions: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    last_event_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    sync_status: Mapped[str] = mapped_column(String(30), nullable=False, default="pending")
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_succeeded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    next_refresh_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()"),
    )


class DriverCapabilityProjectionEventModel(Base):
    __tablename__ = "driver_capability_projection_events"
    __table_args__ = (
        UniqueConstraint("user_id", "projection_version", name="uq_driver_projection_user_version"),
        UniqueConstraint("event_id", name="uq_driver_projection_event_id"),
        Index("idx_driver_projection_due", "status", "next_attempt_at"),
        {"schema": "ride"},
    )

    id: Mapped[UUID] = mapped_column(
        _PG_UUID, primary_key=True, server_default=text("uuid_generate_v4()"),
    )
    event_id: Mapped[str] = mapped_column(String(200), nullable=False)
    user_id: Mapped[UUID] = mapped_column(
        _PG_UUID, ForeignKey("auth.users.id", ondelete="CASCADE"), nullable=False,
    )
    projection_version: Mapped[int] = mapped_column(BigInteger, nullable=False)
    operational_status: Mapped[str] = mapped_column(String(50), nullable=False)
    actions: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    request_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()"),
    )
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()"),
    )


class DriverAccessStatusEventModel(Base):
    """A driver access status to send to DiddiFreeID (ticket 084), kept until accepted."""

    __tablename__ = "driver_access_status_events"
    __table_args__ = (
        UniqueConstraint("event_id", name="uq_driver_access_status_event_id"),
        Index("idx_driver_access_status_due", "status", "next_attempt_at"),
        Index("idx_driver_access_status_user", "user_id", "created_at"),
        {"schema": "ride"},
    )

    id: Mapped[UUID] = mapped_column(_PG_UUID, primary_key=True)
    event_id: Mapped[str] = mapped_column(String(200), nullable=False)
    user_id: Mapped[UUID] = mapped_column(_PG_UUID, nullable=False)
    access_status: Mapped[str] = mapped_column(String(30), nullable=False)
    enabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reason: Mapped[str] = mapped_column(String(180), nullable=False)
    source: Mapped[str] = mapped_column(String(30), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class DriverPriorityEventModel(Base):
    """Append-only driver priority ledger (SCRUM-63 Phase 3). Keyed by
    driver_profile id; summed over a sliding window at dispatch time."""

    __tablename__ = "driver_priority_events"
    __table_args__ = (
        Index("idx_driver_priority_events_driver_created", "driver_id", "created_at"),
        {"schema": "ride"},
    )

    id: Mapped[UUID] = mapped_column(
        _PG_UUID, primary_key=True, server_default=text("uuid_generate_v4()"),
    )
    driver_id: Mapped[UUID] = mapped_column(
        _PG_UUID, ForeignKey("ride.driver_profiles.id", ondelete="CASCADE"), nullable=False,
    )
    ride_id: Mapped[UUID | None] = mapped_column(_PG_UUID, nullable=True)
    zone_id: Mapped[UUID | None] = mapped_column(_PG_UUID, nullable=True)
    kind: Mapped[str] = mapped_column(String(40), nullable=False)
    points: Mapped[int] = mapped_column(Integer, nullable=False)
    reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()"),
    )
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class DispatchConfigModel(Base):
    """Editable dispatch tunables (UC-288). A single effective row; settings
    seed the defaults."""

    __tablename__ = "dispatch_config"
    __table_args__ = {"schema": "ride"}

    id: Mapped[UUID] = mapped_column(
        _PG_UUID, primary_key=True, server_default=text("uuid_generate_v4()"),
    )
    search_radius_km: Mapped[Decimal] = mapped_column(Numeric(6, 2), nullable=False)
    search_radius_step_km: Mapped[Decimal] = mapped_column(Numeric(6, 2), nullable=False)
    search_radius_max_km: Mapped[Decimal] = mapped_column(Numeric(6, 2), nullable=False)
    offer_wave_size: Mapped[int] = mapped_column(Integer, nullable=False)
    search_budget_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    eta_shortlist_size: Mapped[int] = mapped_column(Integer, nullable=False)
    priority_window_days: Mapped[int] = mapped_column(Integer, nullable=False)
    priority_cap_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    priority_seconds_per_point: Mapped[int] = mapped_column(Integer, nullable=False)
    points_ride_completed: Mapped[int] = mapped_column(Integer, nullable=False)
    points_ride_cancelled_by_driver: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()"),
    )
