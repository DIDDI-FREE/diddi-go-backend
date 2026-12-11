"""Application settings, powered by pydantic-settings.

Sources (highest priority first):
  1. process environment (useful in tests / docker-compose)
  2. values from `./.env` (local dev — never committed)
  3. defaults declared below

Instantiated at module import time as `settings` — importers do
`from app_base.core.settings import settings`.
"""

from __future__ import annotations

from decimal import Decimal

from pydantic import AliasChoices, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_name: str = "DiddiGo"
    environment: str = Field(default="development", validation_alias=AliasChoices("ENVIRONMENT", "APP_ENV"))
    api_prefix: str = "/v1"
    cors_origins: str = ""
    cors_origin_regex: str | None = r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$"
    log_level: str = "INFO"
    log_format: str = "json"
    observability_log_file: str | None = Field(default=None, validation_alias=AliasChoices("OBSERVABILITY_LOG_FILE"))
    observability_log_max_bytes: int = Field(default=50 * 1024 * 1024, ge=1_048_576, le=1_073_741_824)
    observability_log_backup_count: int = Field(default=5, ge=1, le=30)

    # DIDDI Observability v1. Values are intentionally unset where the
    # central platform must provide an address or secret.
    service_version: str = Field(default="0.1.0", validation_alias=AliasChoices("SERVICE_VERSION", "GIT_SHA"))
    service_instance_id: str | None = Field(default=None, validation_alias=AliasChoices("SERVICE_INSTANCE_ID"))
    diddi_deployment_id: str = Field(
        default="diddigo-local",
        validation_alias=AliasChoices("DEPLOYMENT_ID", "DIDDI_DEPLOYMENT_ID"),
    )
    diddi_component: str = Field(default="api", validation_alias=AliasChoices("DIDDI_COMPONENT"))
    observability_metrics_token: str | None = Field(
        default=None,
        validation_alias=AliasChoices("METRICS_BEARER_TOKEN", "OBSERVABILITY_METRICS_TOKEN"),
    )
    otel_exporter_otlp_endpoint: str | None = Field(
        default=None, validation_alias=AliasChoices("OTEL_EXPORTER_OTLP_ENDPOINT")
    )
    otel_exporter_otlp_logs_endpoint: str | None = Field(
        default=None, validation_alias=AliasChoices("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT")
    )
    otel_logs_enabled: bool = Field(default=False, validation_alias=AliasChoices("OTEL_LOGS_ENABLED"))
    otel_exporter_otlp_headers: str | None = Field(
        default=None, validation_alias=AliasChoices("OTEL_EXPORTER_OTLP_HEADERS")
    )
    otel_exporter_otlp_ca_file: str | None = Field(
        default=None, validation_alias=AliasChoices("OTEL_EXPORTER_OTLP_CA_FILE")
    )
    otel_exporter_otlp_client_certificate_file: str | None = Field(
        default=None, validation_alias=AliasChoices("OTEL_EXPORTER_OTLP_CLIENT_CERTIFICATE_FILE")
    )
    otel_exporter_otlp_client_key_file: str | None = Field(
        default=None, validation_alias=AliasChoices("OTEL_EXPORTER_OTLP_CLIENT_KEY_FILE")
    )
    otel_traces_sampler_arg: float = Field(
        default=0.1, ge=0, le=1, validation_alias=AliasChoices("OTEL_TRACES_SAMPLER_ARG")
    )
    otel_export_timeout_seconds: float = Field(default=5.0, gt=0, le=5)
    otel_max_queue_size: int = Field(default=2048, ge=128, le=2048)
    otel_schedule_delay_ms: int = Field(default=5000, ge=100, le=5000)

    # The runtime async engine uses `database_url` (asyncpg driver).
    # Alembic and any sync-only tooling can coexist with a separate url later.
    database_url: str = "postgresql+asyncpg://postgres:postgres@localhost:15432/diddi_go"
    redis_url: str = "redis://localhost:16379/0"

    jwt_secret: str = "change-me-in-prod-at-least-32-characters-long"
    jwt_access_lifetime_minutes: int = 15
    jwt_refresh_lifetime_days: int = 30

    otp_rate_limit_seconds: int = 60
    otp_code_lifetime_seconds: int = 300
    otp_plaintext_logging_enabled: bool = Field(
        default=False,
        validation_alias=AliasChoices("OTP_PLAINTEXT_LOGGING_ENABLED"),
    )
    otp_plaintext_logging_scope: str = Field(
        default="local_only",
        validation_alias=AliasChoices("OTP_PLAINTEXT_LOGGING_SCOPE"),
    )

    diddimap_base_url: str = "http://localhost:4000"
    diddimap_access_token: str | None = None
    diddimap_service_client_id: str | None = None
    diddimap_service_token: str | None = None
    diddimap_service_client_secret: str | None = None
    diddimap_service_audience: str = "diddimap"
    diddimap_service_token_url: str | None = None
    # Ticket 398: fill a missing quote address with DiddiMap's reverse geocoding (public endpoint).
    diddimap_reverse_geocoding_enabled: bool = Field(
        default=True, validation_alias=AliasChoices("DIDDIMAP_REVERSE_GEOCODING_ENABLED")
    )
    # Ticket 395: ask DiddiMap for the traffic time (`traffic=true`) and use it for the ETA and the
    # price. Off by default. Needs the service-token flow and the scope below (DiddiMap ticket 387).
    diddimap_traffic_enabled: bool = Field(default=False, validation_alias=AliasChoices("DIDDIMAP_TRAFFIC_ENABLED"))
    diddimap_traffic_scope: str = Field(
        default="diddimap:routing:read", validation_alias=AliasChoices("DIDDIMAP_TRAFFIC_SCOPE")
    )
    map_provider: str = "diddimap"

    # Dispatch ranking (SCRUM-63 / UC-283): among the nearest-first eligible
    # drivers, re-rank a bounded shortlist by real DiddiMap ETA to the pickup.
    # If DiddiMap is unavailable the engine silently keeps the distance order,
    # so ranking never blocks dispatch.
    matching_eta_ranking_enabled: bool = True
    matching_eta_shortlist_size: int = 10

    # Dispatch wave dynamics (SCRUM-63): widen the search radius on each new
    # wave (UC-280), cap it, and abandon the whole search after a wall-clock
    # budget (UC-282) so a ride never spins forever hunting for a driver.
    matching_search_radius_step_km: float = 2.0
    matching_search_radius_max_km: float = 15.0
    matching_search_budget_seconds: int = 120

    # Driver priority engine (SCRUM-63 Phase 3). Points accrue on a sliding
    # window and nudge dispatch ranking, capped so proximity stays dominant
    # (UC-284). These seed the DB-backed dispatch_config (editable per UC-288).
    matching_priority_window_days: int = 7
    matching_priority_cap_seconds: int = 120
    matching_priority_seconds_per_point: int = 10
    matching_priority_points_ride_completed: int = 1
    matching_priority_points_ride_cancelled_by_driver: int = -3

    # Internal Pilotage reports are intentionally bounded to a recent window
    # so a service caller cannot turn a daily endpoint into an unbounded scan.
    ride_summary_max_age_days: int = Field(default=31, ge=0, le=3660)
    pilotage_breakdown_current_ttl_seconds: int = Field(default=300, ge=1, le=3600)
    pilotage_breakdown_final_ttl_seconds: int = Field(default=86400, ge=60, le=604800)
    pilotage_summary_freshness_window_seconds: int = Field(default=600, ge=30, le=86400)

    identity_base_url: str | None = None
    identity_jwks_url: str | None = None
    identity_issuer: str = "diddifree-id"
    identity_profile_url: str | None = None
    identity_service_key: str | None = None
    diddicomms_service_client_id: str = "diddicomms-staging-diddigo"
    diddisupport_service_client_id: str = "diddisupport-staging-diddigo"
    # DiddiFree Pro reads normalized DiddiGo reputation scores through a
    # dedicated service token. It never receives matching-priority signals.
    diddifreepro_service_client_id: str = "diddifreepro-staging-diddigo"
    # Shared DiddiComms policy: completed rides keep new messages open for
    # this configurable period, while call handoff closes immediately.
    ride_comms_completed_chat_retention_seconds: int = Field(default=172800, ge=0, le=31536000)
    identity_service_client_id: str | None = None
    identity_service_client_secret: str | None = None
    identity_service_timeout_seconds: float = 5.0
    # Ticket 084: send driver access statuses (enabled / suspended / rejected) to DiddiFreeID.
    # Off until the human turns it on after the deploy: statuses wait in the queue meanwhile.
    driver_access_status_sync_enabled: bool = Field(
        default=False, validation_alias=AliasChoices("DRIVER_ACCESS_STATUS_SYNC_ENABLED")
    )
    # Scope of that route (DiddiFreeID contract, ticket 083), asked in its own token so a
    # missing grant never breaks the existing status projection (`capabilities:write`).
    identity_driver_access_scope: str | None = Field(
        default="capabilities:access:write", validation_alias=AliasChoices("IDENTITY_DRIVER_ACCESS_SCOPE")
    )
    # Ticket 393: one surge multiplier for every city and category, wins over the stored rule.
    # Empty or unset = use the rules. `1.00` switches surge off. Range checked at startup (lifespan).
    surge_multiplier_override: Decimal | None = Field(
        default=None, validation_alias=AliasChoices("SURGE_MULTIPLIER_OVERRIDE")
    )

    @field_validator("surge_multiplier_override", mode="before")
    @classmethod
    def _empty_surge_override_means_unset(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    # Ticket 408: VTC pricing policy for Abidjan (decision 2026-12-10). Off by default: until
    # PRICING_V2_ENABLED=true the old rule (stored pricing rule) prices every quote. Every number is
    # a variable; a bad value stops the app at startup. Money in whole francs.
    pricing_v2_enabled: bool = Field(default=False, validation_alias=AliasChoices("PRICING_V2_ENABLED"))
    pricing_pickup_fee_xof: Decimal = Field(
        default=Decimal("350"),
        validation_alias=AliasChoices("PRICING_PICKUP_FEE_XOF"), ge=Decimal("0"), le=Decimal("100000")
    )
    pricing_tier1_upto_km: Decimal = Field(
        default=Decimal("12"),
        validation_alias=AliasChoices("PRICING_TIER1_UPTO_KM"), gt=Decimal("0"), le=Decimal("1000")
    )
    pricing_tier1_per_km_xof: Decimal = Field(
        default=Decimal("160"),
        validation_alias=AliasChoices("PRICING_TIER1_PER_KM_XOF"), ge=Decimal("0"), le=Decimal("100000")
    )
    pricing_tier2_upto_km: Decimal = Field(
        default=Decimal("20"),
        validation_alias=AliasChoices("PRICING_TIER2_UPTO_KM"), gt=Decimal("0"), le=Decimal("1000")
    )
    pricing_tier2_per_km_xof: Decimal = Field(
        default=Decimal("130"),
        validation_alias=AliasChoices("PRICING_TIER2_PER_KM_XOF"), ge=Decimal("0"), le=Decimal("100000")
    )
    pricing_tier3_per_km_xof: Decimal = Field(
        default=Decimal("105"),
        validation_alias=AliasChoices("PRICING_TIER3_PER_KM_XOF"), ge=Decimal("0"), le=Decimal("100000")
    )
    pricing_per_minute_xof: Decimal = Field(
        default=Decimal("30"),
        validation_alias=AliasChoices("PRICING_PER_MINUTE_XOF"), ge=Decimal("0"), le=Decimal("100000")
    )
    pricing_minimum_fare_xof: Decimal = Field(
        default=Decimal("1200"),
        validation_alias=AliasChoices("PRICING_MINIMUM_FARE_XOF"), ge=Decimal("0"), le=Decimal("1000000")
    )
    pricing_comfort_multiplier_standard: Decimal = Field(
        default=Decimal("1.00"),
        validation_alias=AliasChoices("PRICING_COMFORT_MULTIPLIER_STANDARD"), ge=Decimal("1"), le=Decimal("3")
    )
    pricing_comfort_multiplier_comfort: Decimal = Field(
        default=Decimal("1.15"),
        validation_alias=AliasChoices("PRICING_COMFORT_MULTIPLIER_COMFORT"), ge=Decimal("1"), le=Decimal("3")
    )
    pricing_comfort_multiplier_premium: Decimal = Field(
        default=Decimal("1.30"),
        validation_alias=AliasChoices("PRICING_COMFORT_MULTIPLIER_PREMIUM"), ge=Decimal("1"), le=Decimal("3")
    )
    pricing_traffic_ratio_medium: Decimal = Field(
        default=Decimal("1.6"),
        validation_alias=AliasChoices("PRICING_TRAFFIC_RATIO_MEDIUM"), gt=Decimal("1"), le=Decimal("10")
    )
    pricing_traffic_ratio_high: Decimal = Field(
        default=Decimal("2.1"),
        validation_alias=AliasChoices("PRICING_TRAFFIC_RATIO_HIGH"), gt=Decimal("1"), le=Decimal("10")
    )
    pricing_traffic_multiplier_medium: Decimal = Field(
        default=Decimal("1.10"),
        validation_alias=AliasChoices("PRICING_TRAFFIC_MULTIPLIER_MEDIUM"), ge=Decimal("1"), le=Decimal("3")
    )
    pricing_traffic_multiplier_high: Decimal = Field(
        default=Decimal("1.20"),
        validation_alias=AliasChoices("PRICING_TRAFFIC_MULTIPLIER_HIGH"), ge=Decimal("1"), le=Decimal("3")
    )
    pricing_surge_cap: Decimal = Field(
        default=Decimal("1.60"), validation_alias=AliasChoices("PRICING_SURGE_CAP"), ge=Decimal("1"), le=Decimal("3")
    )
    pricing_toll_fixed_xof: Decimal = Field(
        default=Decimal("500"),
        validation_alias=AliasChoices("PRICING_TOLL_FIXED_XOF"), ge=Decimal("0"), le=Decimal("100000")
    )

    @model_validator(mode="after")
    def _check_pricing_policy(self) -> Settings:
        """Cross checks of the PRICING_* values: a typo stops the app instead of mispricing rides."""
        if self.pricing_tier1_upto_km >= self.pricing_tier2_upto_km:
            raise ValueError("PRICING_TIER1_UPTO_KM must be below PRICING_TIER2_UPTO_KM.")
        if self.pricing_traffic_ratio_medium >= self.pricing_traffic_ratio_high:
            raise ValueError("PRICING_TRAFFIC_RATIO_MEDIUM must be below PRICING_TRAFFIC_RATIO_HIGH.")
        if self.pricing_traffic_multiplier_medium > self.pricing_traffic_multiplier_high:
            raise ValueError("PRICING_TRAFFIC_MULTIPLIER_MEDIUM must not exceed PRICING_TRAFFIC_MULTIPLIER_HIGH.")
        for name in (
            "pricing_pickup_fee_xof", "pricing_tier1_per_km_xof", "pricing_tier2_per_km_xof",
            "pricing_tier3_per_km_xof", "pricing_per_minute_xof", "pricing_minimum_fare_xof",
            "pricing_toll_fixed_xof",
        ):
            if getattr(self, name) != getattr(self, name).to_integral_value():
                raise ValueError(f"{name.upper()} must be a whole number of francs.")
        return self

    capability_projection_enabled: bool = True
    capability_projection_delivery_interval_seconds: int = Field(default=5, ge=1, le=300)
    capability_projection_reconciliation_interval_seconds: int = Field(default=30, ge=10, le=86400)
    capability_projection_refresh_seconds: int = Field(default=45, ge=10, le=86400)
    capability_projection_batch_size: int = Field(default=100, ge=1, le=1000)
    capability_projection_retry_base_seconds: int = Field(default=5, ge=1, le=300)
    capability_projection_retry_max_seconds: int = Field(default=300, ge=5, le=86400)

    # Ticket 372: activity batches (demand / supply per H3 cell) for the DiddiMap heatmap, sent to
    # the shared Redis. Off by default. Cells and counts only: no user id, no coordinates.
    geoactivity_enabled: bool = Field(default=False, validation_alias=AliasChoices("GEOACTIVITY_ENABLED"))
    geoactivity_window_seconds: int = Field(
        default=60, ge=10, le=3600, validation_alias=AliasChoices("GEOACTIVITY_WINDOW_SECONDS")
    )
    geoactivity_redis_url: str | None = Field(
        default=None,
        validation_alias=AliasChoices("GEOACTIVITY_REDIS_URL", "DIDDI_GEOACTIVITY_REDIS_URL"),
    )
    geoactivity_stream: str = Field(
        default="diddigo.geoactivity.v1", validation_alias=AliasChoices("GEOACTIVITY_STREAM")
    )
    # Wait after a window ends so every instance has pushed its own counts before one sends the batch.
    geoactivity_flush_grace_seconds: int = Field(default=5, ge=1, le=60)
    geoactivity_send_timeout_seconds: float = Field(default=2.0, gt=0, le=30)

    push_enabled: bool = False
    fcm_project_id: str | None = None
    fcm_service_account_json: str | None = None
    fcm_service_account_file: str | None = None

    diddifiles_base_url: str | None = None
    diddifiles_service_client_id: str | None = None
    diddifiles_service_client_secret: str | None = None
    diddifiles_timeout_seconds: float = 5.0

    diddipay_base_url: str | None = None
    diddipay_client_id: str = "diddigo"
    diddipay_service_key: str | None = None
    # S2S migration (SCRUM-504): set to switch DiddiPayClient from X-Service-Key to a real
    # DiddiFreeID service token, mirroring diddifiles_service_client_secret. Unset = unchanged
    # legacy behavior.
    diddipay_service_client_secret: str | None = None
    diddipay_callback_secret: str | None = None
    diddipay_http_timeout_seconds: float = 15.0
    # DiddiRewards adapter. The central team supplies the URL and S2S secret.
    diddi_rewards_base_url: str | None = Field(default=None, validation_alias=AliasChoices("DIDDI_REWARDS_BASE_URL"))
    diddi_rewards_client_id: str = Field(default="diddigo", validation_alias=AliasChoices("DIDDI_REWARDS_CLIENT_ID"))
    diddi_rewards_service_token: str | None = Field(
        default=None, validation_alias=AliasChoices("DIDDI_REWARDS_SERVICE_TOKEN")
    )
    diddi_rewards_service_client_secret: str | None = Field(
        default=None, validation_alias=AliasChoices("DIDDI_REWARDS_SERVICE_CLIENT_SECRET")
    )
    diddi_rewards_timeout_seconds: float = Field(default=5.0, gt=0, le=30)
    # Scopes reellement exiges par les routes Rewards (quote, reserve, consume, correct, reconciliation).
    # Le client DiddiFreeID `diddigo-staging-rewards` doit les autoriser tous.
    diddi_rewards_service_scopes: str = Field(
        default=(
            "diddirewards:benefits:quote diddirewards:benefits:reserve diddirewards:benefits:release "
            "diddirewards:benefits:consume "
            "diddirewards:benefits:correct diddirewards:reconcile"
        ),
        validation_alias=AliasChoices("DIDDI_REWARDS_SERVICE_SCOPES"),
    )
    diddi_rewards_enabled: bool = Field(default=False, validation_alias=AliasChoices("DIDDI_REWARDS_ENABLED"))
    # Ticket 040: ask Rewards for the customer's best offer at every estimate, without a campaign_id
    # from the app. Off until the Rewards stack accepts a quote without campaign_id.
    diddi_rewards_auto_quote_enabled: bool = Field(
        default=False, validation_alias=AliasChoices("DIDDI_REWARDS_AUTO_QUOTE_ENABLED")
    )
    diddi_rewards_campaign_id: str | None = Field(
        default=None, validation_alias=AliasChoices("DIDDI_REWARDS_CAMPAIGN_ID")
    )
    diddi_rewards_events_redis_url: str | None = Field(
        default=None, validation_alias=AliasChoices("DIDDI_REWARDS_EVENTS_REDIS_URL")
    )
    diddi_rewards_events_stream: str = Field(
        default="diddigo.events.v1", validation_alias=AliasChoices("DIDDI_REWARDS_EVENTS_STREAM")
    )
    diddi_rewards_events_delivery_interval_seconds: int = Field(default=5, ge=1, le=300)
    diddi_rewards_events_batch_size: int = Field(default=100, ge=1, le=500)
    diddi_rewards_events_retry_base_seconds: int = Field(default=5, ge=1, le=300)
    diddi_rewards_events_retry_max_seconds: int = Field(default=300, ge=5, le=86400)
    diddigo_payment_callback_url: str | None = None
    diddigo_consumer_return_url: str | None = None
    diddigo_pro_return_url: str | None = None
    # DiddiPay return_target names (ticket 403). When set, the payment is created with
    # return_target + return_context and callback_url is no longer sent (refused in production).
    diddigo_consumer_return_target: str | None = None
    diddigo_pro_return_target: str | None = None
    payment_return_context_ttl_seconds: int = Field(default=900, ge=60, le=3600)
    passenger_debt_idempotency_ttl_seconds: int = Field(default=86400, ge=300, le=604800)
    kyc_command_idempotency_ttl_seconds: int = Field(default=86400, ge=300, le=604800)
    driver_provisioning_idempotency_ttl_seconds: int = Field(default=86400, ge=300, le=604800)
    driver_min_balance: int = 0
    driver_max_estimated_commission: int = 0

    # Frozen DiddiGo MVP business parameters. Changes are applied through an
    # environment update and redeploy; there is deliberately no hot reload.
    diddigo_commission_rate: float = Field(default=0.18, ge=0, le=1)
    ride_quote_ttl_seconds: int = Field(default=900, ge=60, le=3600)

    # FISSA (DGTTC price comparison, ticket 281): read-only `GET /v1/estimate` with its own Bearer token.
    # Off by default. Only SHA-256 hashes of the token are configured, never the token itself.
    # Two comma-separated hashes allowed so the token can be rotated without a gap.
    fissa_enabled: bool = False
    fissa_token_sha256: str = ""
    fissa_rate_limit_rps: int = Field(default=10, ge=1, le=1000)
    fissa_nearby_radius_km: float = Field(default=5.0, gt=0, le=50)
    # Search trace (ticket 282): searches older than this are deleted, daily counts are kept.
    fissa_retention_days: int = Field(default=90, ge=1, le=3650)
    # A ride left in_progress/waiting longer than this is cancelled for the support (ticket 456). 0 = off.
    ride_abandoned_after_hours: int = Field(default=24, ge=0, le=720)
    driver_arrival_max_distance_meters: int = Field(default=50, ge=5, le=1000)
    pre_ride_wait_free_seconds: int = Field(default=180, ge=0, le=3600)
    pre_ride_wait_price_per_minute_xof: int = Field(default=100, ge=0)
    pre_ride_no_show_seconds: int = Field(default=600, ge=60, le=7200)
    ride_start_code_max_attempts: int = Field(default=5, ge=1, le=20)
    ride_start_code_secret: str = "change-me-in-production"
    driver_withdrawal_min_amount_xof: int = Field(default=2000, ge=1)
    driver_withdrawal_fee_xof: int = Field(default=0, ge=0)
    # Ticket 426 (migration like DiddiSend ticket 427): true = the withdrawal fee is DiddiPay's (`fee-quote`),
    # the payout sends the gross amount and `expected_fee`, and DRIVER_WITHDRAWAL_FEE_XOF is ignored.
    # False (default) = today's behaviour. To be removed with DRIVER_WITHDRAWAL_FEE_XOF once validated.
    driver_withdrawal_fee_by_diddipay: bool = False
    driver_withdrawal_quote_ttl_seconds: int = Field(default=300, ge=30, le=3600)
    driver_withdrawal_otp_ttl_seconds: int = Field(default=300, ge=60, le=900)
    driver_withdrawal_otp_retry_seconds: int = Field(default=60, ge=10, le=600)
    driver_withdrawal_otp_max_attempts: int = Field(default=5, ge=1, le=10)
    # Test-only diagnostic switch. It is deliberately ignored in production so
    # an accidental Portainer variable can never expose a real OTP in logs.
    withdrawal_otp_log_code_for_tests: bool = False
    ride_emergency_rate_limit_seconds: int = Field(default=60, ge=1, le=3600)
    ride_emergency_contact_notify_once: bool = True
    vehicle_kyv_required_photos: str = "front,back,left,right,interior,plate"
    diddimap_trace_anonymization_enabled: bool = True

    # Manual ride waiting. GPS drift is tolerated up to the configured speed;
    # telemetry older than the Redis TTL cannot authorize a waiting start.
    waiting_price_per_minute_xof: int = Field(default=100, ge=0)
    waiting_stationary_speed_threshold_kmh: float = Field(default=3.0, ge=0)
    waiting_telemetry_ttl_seconds: int = Field(default=30, ge=5, le=300)

    emergency_support_email: str = "direction.generale@diddifree.com"
    emergency_support_whatsapp: str | None = None
    emergency_support_sms: str | None = None
    evolution_api_url: str | None = None
    evolution_api_key: str | None = None
    evolution_instance: str | None = None
    evolution_api_timeout_seconds: float = Field(default=20.0, gt=0, le=120)
    sms_provider: str = "disabled"
    sms_timeout_seconds: float = Field(default=20.0, gt=0, le=120)
    senndo_api_key: str | None = None
    senndo_base_url: str = "https://api.senndo.com"
    senndo_sender: str | None = None
    yellika_api_token: str | None = None
    yellika_base_url: str = "https://panel.yellikasms.com"
    yellika_sender_id: str = "DiddiFree"
    emergency_email_from: str = "alerts@diddifree.com"
    emergency_smtp_host: str | None = None
    emergency_smtp_port: int = 587
    emergency_smtp_username: str | None = None
    emergency_smtp_password: str | None = None
    emergency_smtp_use_tls: bool = True
    emergency_notification_timeout_seconds: float = 10.0

    # Reconciliation re-reads GET /payment-intents/{id} for anything still
    # waiting on a DiddiPay callback, so a lost webhook self-heals instead of
    # stranding a payment in `requires_action` forever.
    payment_reconciliation_enabled: bool = True
    payment_reconciliation_interval_seconds: int = 300
    payment_reconciliation_batch_size: int = 50
    # Grace period before an intent is considered late — the payer may still be
    # on the checkout page.
    payment_reconciliation_min_age_seconds: int = 120
    # Past this age DiddiPay has expired the intent; chasing it is pointless.
    payment_reconciliation_max_age_seconds: int = 259_200  # 72h

    @property
    def cors_origin_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @property
    def effective_identity_jwks_url(self) -> str | None:
        if self.identity_jwks_url:
            return self.identity_jwks_url
        if self.identity_base_url:
            return f"{self.identity_base_url.rstrip('/')}/.well-known/jwks.json"
        return None

    @property
    def effective_identity_profile_url(self) -> str | None:
        if self.identity_profile_url:
            return self.identity_profile_url
        if self.identity_base_url:
            return f"{self.identity_base_url.rstrip('/')}/identity/v1/users/me"
        return None

    @property
    def can_log_withdrawal_otp_code(self) -> bool:
        return self.withdrawal_otp_log_code_for_tests and self.environment.strip().lower() in {
            "development",
            "test",
            "testing",
            "staging",
        }


settings = Settings()
