"""FastAPI dependencies (dependency injection).

Central place for all `Depends`-injected services and resources. Routers
import from here rather than constructing repos or service instances inline.

Design:
  - `session_dep` yields an AsyncSession, committed if no exception
  - `get_redis` returns the shared pool from `app.state.redis`
  - `get_diddimap` returns the DiddiMap HTTP client from `app.state.diddimap`
  - Per-repo factories take the session and return a concrete repository
    satisfying the matching `Protocol` from the corresponding `domain/interfaces`
  - Per-service factories wire repositories together:
      ride_service = RideService(ride_repo, diddimap, pricing_rule_repo)
      payment_service = PaymentService(payment_repo, ride_repo)

Routers declare e.g.:
    `ride_svc: RideService = Depends(ride_service)`
and FastAPI resolves each layer automatically.
"""

# NOTE: deliberately no `from __future__ import annotations`. FastAPI reads
# the runtime annotations of dependency functions; under PEP 563 the `Request`
# parameters below arrive as the string "Request", which FastAPI cannot
# recognise as the ASGI request and instead treats as a required query
# parameter — producing `422 missing query.request` on every dependent route.

from fastapi import Depends, Request
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app_base.core.database import get_session
from app_base.core.redis import get_redis  # noqa: F401 — re-exported
from app_base.core.s2s_command_store import S2SCommandStore
from app_base.core.settings import settings
from app_base.modules.audit.infra.repositories import SqlAlchemyBackofficeAuditRepository
from app_base.modules.auth.application.services import AuthService
from app_base.modules.auth.infra.repositories import (
    SqlAlchemyOTPRepository,
    SqlAlchemyUserRepository,
)
from app_base.modules.notification.application import DeviceService, PushNotificationService
from app_base.modules.notification.infra.fcm import build_push_gateway
from app_base.modules.notification.infra.repositories import SqlAlchemyUserDeviceRepository
from app_base.modules.notification.infra.sms import DisabledSmsProvider
from app_base.modules.partner.application.services import PartnerService
from app_base.modules.partner.infra.repositories import SqlAlchemyPartnerRepository
from app_base.modules.payment.application.return_contexts import PaymentReturnContextStore
from app_base.modules.payment.application.services import PaymentService
from app_base.modules.payment.application.wallet_service import DriverWalletService
from app_base.modules.payment.infra.diddipay_client import DiddiPayClient
from app_base.modules.payment.infra.repositories import SqlAlchemyPaymentRepository
from app_base.modules.ride.application.breakdown_service import RideBreakdownService
from app_base.modules.ride.application.capability_projection import DurableDriverCapabilityPublisher
from app_base.modules.ride.application.driver_access_sync import DriverAccessStatusPublisher
from app_base.modules.ride.application.driver_online_eligibility import DriverOnlineEligibilityService
from app_base.modules.ride.application.driver_provisioning_service import DriverProvisioningService
from app_base.modules.ride.application.driver_service import KYC_DOCUMENT_TYPES, DriverService
from app_base.modules.ride.application.emergency_contact_service import EmergencyContactService
from app_base.modules.ride.application.emergency_notifications import EmergencyNotificationService
from app_base.modules.ride.application.fissa_estimate import FissaEstimateService, SharedRouteEstimates
from app_base.modules.ride.application.matching_service import MatchingService
from app_base.modules.ride.application.nearby_drivers import NearbyDriversService
from app_base.modules.ride.application.priority_service import DriverPriorityService, PriorityLedger
from app_base.modules.ride.application.scoring_service import ScoringService
from app_base.modules.ride.application.services import RideService
from app_base.modules.ride.application.summary_service import RideSummaryService
from app_base.modules.ride.domain.pricing_policy import PricingPolicy
from app_base.modules.ride.infra.breakdown_cache import RedisRideBreakdownCache
from app_base.modules.ride.infra.breakdown_repository import SqlAlchemyRideBreakdownRepository
from app_base.modules.ride.infra.capability_projection_repository import (
    SqlAlchemyDriverCapabilityProjectionRepository,
)
from app_base.modules.ride.infra.diddifiles_client import DiddiFilesClient
from app_base.modules.ride.infra.diddirewards_client import DiddiRewardsClient
from app_base.modules.ride.infra.dispatch_config_store import SqlAlchemyDispatchConfigStore
from app_base.modules.ride.infra.driver_access_repository import SqlAlchemyDriverAccessStatusRepository
from app_base.modules.ride.infra.driver_location import RedisDriverLocationService
from app_base.modules.ride.infra.fissa_trace import SqlAlchemyFissaSearchRecorder
from app_base.modules.ride.infra.identity_capability_client import IdentityCapabilityClient
from app_base.modules.ride.infra.offer_store import RedisOfferStore
from app_base.modules.ride.infra.priority_repository import SqlAlchemyPriorityLedgerRepository
from app_base.modules.ride.infra.repositories import (
    SqlAlchemyDriverProfileRepository,
    SqlAlchemyEmergencyContactRepository,
    SqlAlchemyPricingRuleRepository,
    SqlAlchemyRideQuoteRepository,
    SqlAlchemyRideRepository,
    SqlAlchemyVehicleRepository,
)
from app_base.modules.ride.infra.routing_client import DiddiMapRoutingClient
from app_base.modules.ride.infra.summary_repository import SqlAlchemyRideSummaryRepository
from app_base.shared_kernel.contracts.routing import MapProvider, TraceProvider
from app_base.shared_kernel.contracts.sms import SmsProvider

# --- sessions & resources --------------------------------------------------

# `get_session` is already an async-generator dependency that commits on
# success and rolls back on error. Re-export it directly rather than wrapping
# it in another generator: an `async for` wrapper is abandoned mid-iteration
# when FastAPI closes the outer dependency, so the inner generator's code
# after `yield` — the commit — never runs, and every write is silently lost.
session_dep = get_session


def pricing_policy_from_settings() -> PricingPolicy | None:
    """The VTC pricing policy of ticket 408, or None while `PRICING_V2_ENABLED` is off (old rule)."""
    if not settings.pricing_v2_enabled:
        return None
    return PricingPolicy(
        pickup_fee=settings.pricing_pickup_fee_xof,
        tier1_upto_km=settings.pricing_tier1_upto_km,
        tier1_per_km=settings.pricing_tier1_per_km_xof,
        tier2_upto_km=settings.pricing_tier2_upto_km,
        tier2_per_km=settings.pricing_tier2_per_km_xof,
        tier3_per_km=settings.pricing_tier3_per_km_xof,
        per_minute=settings.pricing_per_minute_xof,
        minimum_fare=settings.pricing_minimum_fare_xof,
        comfort_standard=settings.pricing_comfort_multiplier_standard,
        comfort_comfort=settings.pricing_comfort_multiplier_comfort,
        comfort_premium=settings.pricing_comfort_multiplier_premium,
        traffic_ratio_medium=settings.pricing_traffic_ratio_medium,
        traffic_ratio_high=settings.pricing_traffic_ratio_high,
        traffic_multiplier_medium=settings.pricing_traffic_multiplier_medium,
        traffic_multiplier_high=settings.pricing_traffic_multiplier_high,
        surge_cap=settings.pricing_surge_cap,
    )


def get_diddimap(request: Request) -> DiddiMapRoutingClient:
    """FastAPI dependency — returns the DiddiMap HTTP client mounted on
    app.state by the lifespan."""
    client: DiddiMapRoutingClient | None = getattr(request.app.state, "diddimap", None)
    if client is None:
        raise RuntimeError("DiddiMap client not initialized — lifespan may not have run.")
    return client


def get_map_provider(request: Request) -> MapProvider:
    provider: MapProvider | None = getattr(request.app.state, "map_provider", None)
    if provider is None:
        # Test applications created without lifespan historically only mount
        # app.state.diddimap; retain that compatibility without a silent
        # geographic fallback.
        provider = getattr(request.app.state, "diddimap", None)
    if provider is None:
        raise RuntimeError("Map provider not initialized — lifespan may not have run.")
    return provider


def get_trace_provider(request: Request) -> TraceProvider:
    return get_diddimap(request)


def get_sms_provider(request: Request) -> SmsProvider:
    provider: SmsProvider | None = getattr(request.app.state, "sms_provider", None)
    return provider if provider is not None else DisabledSmsProvider()


def get_diddipay(request: Request) -> DiddiPayClient:
    """FastAPI dependency — returns the DiddiPay HTTP client mounted on
    app.state by the lifespan (keeps its S2S token cache alive across requests)."""
    client: DiddiPayClient | None = getattr(request.app.state, "diddipay", None)
    if client is None:
        raise RuntimeError("DiddiPay client not initialized — lifespan may not have run.")
    return client


def get_diddifiles(request: Request) -> DiddiFilesClient:
    """FastAPI dependency — returns the DiddiFiles HTTP client mounted on
    app.state by the lifespan."""
    client: DiddiFilesClient | None = getattr(request.app.state, "diddifiles", None)
    if client is None:
        raise RuntimeError("DiddiFiles client not initialized — lifespan may not have run.")
    return client


def get_diddirewards(request: Request) -> DiddiRewardsClient:
    """FastAPI dependency for the optional DiddiRewards adapter."""
    client: DiddiRewardsClient | None = getattr(request.app.state, "diddirewards", None)
    if client is None:
        raise RuntimeError("DiddiRewards client not initialized — lifespan may not have run.")
    return client


def optional_driver_locations(request: Request) -> RedisDriverLocationService | None:
    """The Redis driver positions when the app has them (lifespan), else None: the ride detail then has no
    driver position, it never fails."""
    return getattr(request.app.state, "driver_locations", None)


def get_driver_locations(request: Request) -> RedisDriverLocationService:
    """FastAPI dependency — Redis GEO driver location service from app.state."""
    service: RedisDriverLocationService | None = getattr(
        request.app.state,
        "driver_locations",
        None,
    )
    if service is None:
        raise RuntimeError("Driver location service not initialized — lifespan may not have run.")
    return service


async def kyc_command_store(redis: Redis = Depends(get_redis)) -> S2SCommandStore:
    return S2SCommandStore(
        redis,
        namespace="kyc-command",
        ttl_seconds=settings.kyc_command_idempotency_ttl_seconds,
    )


async def ride_cancel_command_store(redis: Redis = Depends(get_redis)) -> S2SCommandStore:
    return S2SCommandStore(
        redis,
        namespace="ride-cancel-command",
        ttl_seconds=settings.kyc_command_idempotency_ttl_seconds,
    )


async def driver_provisioning_command_store(redis: Redis = Depends(get_redis)) -> S2SCommandStore:
    return S2SCommandStore(
        redis,
        namespace="driver-provision",
        ttl_seconds=settings.driver_provisioning_idempotency_ttl_seconds,
    )


async def driver_profile_command_store(redis: Redis = Depends(get_redis)) -> S2SCommandStore:
    return S2SCommandStore(
        redis,
        namespace="driver-profile",
        ttl_seconds=settings.driver_provisioning_idempotency_ttl_seconds,
    )


async def partner_command_store(redis: Redis = Depends(get_redis)) -> S2SCommandStore:
    return S2SCommandStore(
        redis,
        namespace="partner-command",
        ttl_seconds=settings.kyc_command_idempotency_ttl_seconds,
    )


async def passenger_debt_command_store(redis: Redis = Depends(get_redis)) -> S2SCommandStore:
    return S2SCommandStore(
        redis,
        namespace="passenger-debt",
        ttl_seconds=settings.passenger_debt_idempotency_ttl_seconds,
    )


_unconfigured_identity_capabilities = IdentityCapabilityClient(
    base_url=None,
    client_id=None,
    client_secret=None,
)


def get_identity_capabilities(request: Request) -> IdentityCapabilityClient:
    client: IdentityCapabilityClient | None = getattr(request.app.state, "identity_capabilities", None)
    return client or _unconfigured_identity_capabilities


async def capability_projection_publisher(
    session: AsyncSession = Depends(session_dep),
) -> DurableDriverCapabilityPublisher:
    return DurableDriverCapabilityPublisher(SqlAlchemyDriverCapabilityProjectionRepository(session))


# --- repositories ----------------------------------------------------------


async def user_repo(session: AsyncSession = Depends(session_dep)) -> SqlAlchemyUserRepository:
    return SqlAlchemyUserRepository(session)


async def otp_repo(session: AsyncSession = Depends(session_dep)) -> SqlAlchemyOTPRepository:
    return SqlAlchemyOTPRepository(session)


async def backoffice_audit_repo(
    session: AsyncSession = Depends(session_dep),
) -> SqlAlchemyBackofficeAuditRepository:
    return SqlAlchemyBackofficeAuditRepository(session)


async def ride_repo(session: AsyncSession = Depends(session_dep)) -> SqlAlchemyRideRepository:
    return SqlAlchemyRideRepository(session)


async def ride_summary_service(session: AsyncSession = Depends(session_dep)) -> RideSummaryService:
    return RideSummaryService(SqlAlchemyRideSummaryRepository(session))


async def ride_breakdown_service(
    session: AsyncSession = Depends(session_dep),
    redis: Redis = Depends(get_redis),
) -> RideBreakdownService:
    return RideBreakdownService(
        SqlAlchemyRideBreakdownRepository(session),
        RedisRideBreakdownCache(redis),
    )


async def driver_profile_repo(
    session: AsyncSession = Depends(session_dep),
) -> SqlAlchemyDriverProfileRepository:
    return SqlAlchemyDriverProfileRepository(session)


async def vehicle_repo(session: AsyncSession = Depends(session_dep)) -> SqlAlchemyVehicleRepository:
    return SqlAlchemyVehicleRepository(session)


async def pricing_rule_repo(
    session: AsyncSession = Depends(session_dep),
) -> SqlAlchemyPricingRuleRepository:
    return SqlAlchemyPricingRuleRepository(session)


async def ride_quote_repo(session: AsyncSession = Depends(session_dep)) -> SqlAlchemyRideQuoteRepository:
    return SqlAlchemyRideQuoteRepository(session)


async def priority_ledger_repo(
    session: AsyncSession = Depends(session_dep),
) -> SqlAlchemyPriorityLedgerRepository:
    return SqlAlchemyPriorityLedgerRepository(session)


async def dispatch_config_store(
    session: AsyncSession = Depends(session_dep),
) -> SqlAlchemyDispatchConfigStore:
    return SqlAlchemyDispatchConfigStore(session, settings)


async def payment_repo(session: AsyncSession = Depends(session_dep)) -> SqlAlchemyPaymentRepository:
    return SqlAlchemyPaymentRepository(session)


async def user_device_repo(session: AsyncSession = Depends(session_dep)) -> SqlAlchemyUserDeviceRepository:
    return SqlAlchemyUserDeviceRepository(session)


async def partner_repo(session: AsyncSession = Depends(session_dep)) -> SqlAlchemyPartnerRepository:
    return SqlAlchemyPartnerRepository(session)


async def emergency_contact_repo(
    session: AsyncSession = Depends(session_dep),
) -> SqlAlchemyEmergencyContactRepository:
    return SqlAlchemyEmergencyContactRepository(session)


# --- services --------------------------------------------------------------


async def auth_service(
    user_repo_dep: SqlAlchemyUserRepository = Depends(user_repo),
    otp_repo_dep: SqlAlchemyOTPRepository = Depends(otp_repo),
) -> AuthService:
    return AuthService(user_repo=user_repo_dep, otp_repo=otp_repo_dep)


async def ride_service(
    ride_repo_dep: SqlAlchemyRideRepository = Depends(ride_repo),
    pricing_rule_repo_dep: SqlAlchemyPricingRuleRepository = Depends(pricing_rule_repo),
    quote_repo_dep: SqlAlchemyRideQuoteRepository = Depends(ride_quote_repo),
    maps: MapProvider = Depends(get_map_provider),
    traces: TraceProvider = Depends(get_trace_provider),
    sms: SmsProvider = Depends(get_sms_provider),
    driver_repo_dep: SqlAlchemyDriverProfileRepository = Depends(driver_profile_repo),
    vehicle_repo_dep: SqlAlchemyVehicleRepository = Depends(vehicle_repo),
    user_repo_dep: SqlAlchemyUserRepository = Depends(user_repo),
    emergency_contact_repo_dep: SqlAlchemyEmergencyContactRepository = Depends(emergency_contact_repo),
    diddifiles: DiddiFilesClient = Depends(get_diddifiles),
    priority_ledger_repo_dep: SqlAlchemyPriorityLedgerRepository = Depends(priority_ledger_repo),
    config_store: SqlAlchemyDispatchConfigStore = Depends(dispatch_config_store),
    payment_repo_dep: SqlAlchemyPaymentRepository = Depends(payment_repo),
    diddirewards: DiddiRewardsClient = Depends(get_diddirewards),
    driver_locations: RedisDriverLocationService | None = Depends(optional_driver_locations),
) -> RideService:
    return RideService(
        ride_repo=ride_repo_dep,
        routing=maps,
        trace_provider=traces,
        pricing_rules=pricing_rule_repo_dep,
        quote_repo=quote_repo_dep,
        driver_repo=driver_repo_dep,
        vehicle_repo=vehicle_repo_dep,
        user_repo=user_repo_dep,
        driver_locations=driver_locations,
        emergency_contact_repo=emergency_contact_repo_dep,
        emergency_notifications=EmergencyNotificationService(sms_provider=sms),
        diddifiles=diddifiles,
        priority_ledger=PriorityLedger(priority_ledger_repo_dep, await config_store.load()),
        payment_repo=payment_repo_dep,
        diddirewards=diddirewards,
        surge_override=settings.surge_multiplier_override,
        reverse_geocoding=settings.diddimap_reverse_geocoding_enabled,
        pricing_policy=pricing_policy_from_settings(),
        surge_cap=settings.pricing_surge_cap,
        toll_fixed_amount=settings.pricing_toll_fixed_xof,
    )


async def payment_service(
    payment_repo_dep: SqlAlchemyPaymentRepository = Depends(payment_repo),
    ride_repo_dep: SqlAlchemyRideRepository = Depends(ride_repo),
    redis: Redis = Depends(get_redis),
    diddipay: DiddiPayClient = Depends(get_diddipay),
    diddirewards: DiddiRewardsClient = Depends(get_diddirewards),
) -> PaymentService:
    return PaymentService(
        payment_repo=payment_repo_dep,
        ride_repo=ride_repo_dep,
        diddipay=diddipay,
        diddirewards=diddirewards,
        return_contexts=PaymentReturnContextStore(
            redis,
            ttl_seconds=settings.payment_return_context_ttl_seconds,
        ),
    )


async def driver_wallet_service(
    payment_repo_dep: SqlAlchemyPaymentRepository = Depends(payment_repo),
    driver_repo_dep: SqlAlchemyDriverProfileRepository = Depends(driver_profile_repo),
    redis: Redis = Depends(get_redis),
    diddipay: DiddiPayClient = Depends(get_diddipay),
    sms: SmsProvider = Depends(get_sms_provider),
) -> DriverWalletService:
    return DriverWalletService(
        payment_repo=payment_repo_dep,
        driver_repo=driver_repo_dep,
        diddipay=diddipay,
        sms=sms,
        return_contexts=PaymentReturnContextStore(
            redis,
            ttl_seconds=settings.payment_return_context_ttl_seconds,
        ),
    )


async def payment_return_context_store(redis: Redis = Depends(get_redis)) -> PaymentReturnContextStore:
    return PaymentReturnContextStore(redis, ttl_seconds=settings.payment_return_context_ttl_seconds)


async def driver_online_eligibility_service(
    wallets: DriverWalletService = Depends(driver_wallet_service),
    partner_repo_dep: SqlAlchemyPartnerRepository = Depends(partner_repo),
) -> DriverOnlineEligibilityService:
    return DriverOnlineEligibilityService(
        wallets=wallets,
        partners=PartnerService(partner_repo=partner_repo_dep),
    )


async def driver_access_publisher(
    session: AsyncSession = Depends(session_dep),
) -> DriverAccessStatusPublisher:
    # Ticket 084: same session as the KYC change, so the status is queued in the same commit.
    return DriverAccessStatusPublisher(
        SqlAlchemyDriverAccessStatusRepository(session), required_documents=set(KYC_DOCUMENT_TYPES)
    )


async def driver_service(
    driver_repo_dep: SqlAlchemyDriverProfileRepository = Depends(driver_profile_repo),
    vehicle_repo_dep: SqlAlchemyVehicleRepository = Depends(vehicle_repo),
    capability_publisher: DurableDriverCapabilityPublisher = Depends(capability_projection_publisher),
    online_eligibility: DriverOnlineEligibilityService = Depends(driver_online_eligibility_service),
    access_publisher: DriverAccessStatusPublisher = Depends(driver_access_publisher),
) -> DriverService:
    return DriverService(
        driver_repo=driver_repo_dep,
        vehicle_repo=vehicle_repo_dep,
        capability_publisher=capability_publisher,
        online_eligibility=online_eligibility,
        access_publisher=access_publisher,
    )


async def nearby_drivers_service(
    drivers: SqlAlchemyDriverProfileRepository = Depends(driver_profile_repo),
    vehicles: SqlAlchemyVehicleRepository = Depends(vehicle_repo),
    rides: SqlAlchemyRideRepository = Depends(ride_repo),
    locations: RedisDriverLocationService = Depends(get_driver_locations),
    eligibility: DriverOnlineEligibilityService = Depends(driver_online_eligibility_service),
) -> NearbyDriversService:
    return NearbyDriversService(drivers, vehicles, rides, locations, eligibility)


async def fissa_estimate_service(
    ride_repo_dep: SqlAlchemyRideRepository = Depends(ride_repo),
    pricing_rule_repo_dep: SqlAlchemyPricingRuleRepository = Depends(pricing_rule_repo),
    maps: MapProvider = Depends(get_map_provider),
    nearby: NearbyDriversService = Depends(nearby_drivers_service),
) -> FissaEstimateService:
    """FISSA price comparison (ticket 281). Reads pricing rules and driver positions; writes only the trace."""
    return FissaEstimateService(
        pricing=RideService(
            ride_repo=ride_repo_dep,
            routing=SharedRouteEstimates(maps),
            pricing_rules=pricing_rule_repo_dep,
            surge_override=settings.surge_multiplier_override,
            pricing_policy=pricing_policy_from_settings(),
            surge_cap=settings.pricing_surge_cap,
            toll_fixed_amount=settings.pricing_toll_fixed_xof,
        ),
        nearby=nearby,
        routing=maps,
        ttl_seconds=settings.ride_quote_ttl_seconds,
        nearby_radius_km=settings.fissa_nearby_radius_km,
        recorder=SqlAlchemyFissaSearchRecorder(),
    )


async def driver_provisioning_service(
    users: SqlAlchemyUserRepository = Depends(user_repo),
    drivers: DriverService = Depends(driver_service),
) -> DriverProvisioningService:
    return DriverProvisioningService(users=users, drivers=drivers)


async def scoring_service(
    ride_repo_dep: SqlAlchemyRideRepository = Depends(ride_repo),
    driver_repo_dep: SqlAlchemyDriverProfileRepository = Depends(driver_profile_repo),
) -> ScoringService:
    return ScoringService(ride_repo=ride_repo_dep, driver_repo=driver_repo_dep)


async def emergency_contact_service(
    emergency_contact_repo_dep: SqlAlchemyEmergencyContactRepository = Depends(emergency_contact_repo),
) -> EmergencyContactService:
    return EmergencyContactService(contacts=emergency_contact_repo_dep)


async def device_service(
    user_device_repo_dep: SqlAlchemyUserDeviceRepository = Depends(user_device_repo),
) -> DeviceService:
    return DeviceService(devices=user_device_repo_dep)


async def push_notification_service(
    user_device_repo_dep: SqlAlchemyUserDeviceRepository = Depends(user_device_repo),
) -> PushNotificationService:
    return PushNotificationService(devices=user_device_repo_dep, gateway=build_push_gateway())


async def partner_service(
    partner_repo_dep: SqlAlchemyPartnerRepository = Depends(partner_repo),
    vehicle_repo_dep: SqlAlchemyVehicleRepository = Depends(vehicle_repo),
    driver_repo_dep: SqlAlchemyDriverProfileRepository = Depends(driver_profile_repo),
) -> PartnerService:
    return PartnerService(
        partner_repo=partner_repo_dep,
        vehicle_repo=vehicle_repo_dep,
        driver_repo=driver_repo_dep,
    )


def get_offer_store(redis: Redis = Depends(get_redis)) -> RedisOfferStore:
    return RedisOfferStore(redis=redis)


async def matching_service(
    ride_repo_dep: SqlAlchemyRideRepository = Depends(ride_repo),
    driver_repo_dep: SqlAlchemyDriverProfileRepository = Depends(driver_profile_repo),
    vehicle_repo_dep: SqlAlchemyVehicleRepository = Depends(vehicle_repo),
    payment_repo_dep: SqlAlchemyPaymentRepository = Depends(payment_repo),
    partner_service_dep: PartnerService = Depends(partner_service),
    locations: RedisDriverLocationService = Depends(get_driver_locations),
    offers: RedisOfferStore = Depends(get_offer_store),
    maps: MapProvider = Depends(get_map_provider),
    priority_ledger_repo_dep: SqlAlchemyPriorityLedgerRepository = Depends(priority_ledger_repo),
    config_store: SqlAlchemyDispatchConfigStore = Depends(dispatch_config_store),
    diddirewards: DiddiRewardsClient = Depends(get_diddirewards),
) -> MatchingService:
    config = await config_store.load()
    return MatchingService(
        ride_repo=ride_repo_dep,
        driver_repo=driver_repo_dep,
        vehicle_repo=vehicle_repo_dep,
        partner_service=partner_service_dep,
        locations=locations,
        offers=offers,
        payment_repo=payment_repo_dep,
        routing=maps,
        priority=DriverPriorityService(priority_ledger_repo_dep, config),
        config=config,
        diddirewards=diddirewards,
    )


__all__ = [
    "Depends",
    "Redis",
    "get_diddimap",
    "get_map_provider",
    "get_trace_provider",
    "get_sms_provider",
    "get_driver_locations",
    "get_offer_store",
    "get_redis",
    "session_dep",
    "auth_service",
    "ride_service",
    "payment_service",
    "driver_wallet_service",
    "driver_online_eligibility_service",
    "driver_service",
    "scoring_service",
    "device_service",
    "push_notification_service",
    "matching_service",
    "fissa_estimate_service",
    "capability_projection_publisher",
    "user_repo",
    "otp_repo",
    "backoffice_audit_repo",
    "ride_repo",
    "driver_profile_repo",
    "vehicle_repo",
    "pricing_rule_repo",
    "payment_repo",
    "user_device_repo",
    "partner_repo",
    "emergency_contact_repo",
    "partner_service",
    "emergency_contact_service",
]
