"""Ride use cases - DB-backed, stateless, injected repositories."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import math
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from app_base.core.errors import ApiError
from app_base.core.money import is_whole_francs, xof, xof_int
from app_base.core.observability import log_event
from app_base.core.settings import settings
from app_base.modules.auth.domain.interfaces import UserRepository
from app_base.modules.payment.domain.interfaces import PaymentRepository
from app_base.modules.ride.application.emergency_notifications import EmergencyNotificationService
from app_base.modules.ride.application.geoactivity import record_ride_requested
from app_base.modules.ride.application.priority_service import PriorityLedger
from app_base.modules.ride.domain.entities import (
    VALID_CANCEL_REASONS,
    CancelReason,
    ComfortLevel,
    InvalidStatusTransition,
    PaymentMethod,
    Ride,
    RideEmergencyEvent,
    RideQuote,
    RideRating,
    RideRoutePoint,
    RideStatus,
    RideStop,
    RideSupplement,
    VehicleCategory,
)
from app_base.modules.ride.domain.interfaces import (
    DriverProfileRepository,
    EmergencyContactRepository,
    PricingRuleRepository,
    RideQuoteRepository,
    RideRepository,
    VehicleRepository,
)
from app_base.modules.ride.domain.pricing_policy import PricingPolicy, price_quote, price_trip
from app_base.modules.ride.domain.surge import SURGE_CAP, effective_surge
from app_base.modules.ride.infra.diddifiles_client import DiddiFilesClient
from app_base.modules.ride.infra.diddirewards_client import DiddiRewardsClient
from app_base.shared_kernel.contracts.routing import MapProvider, TraceProvider
from app_base.shared_kernel.types import GeoPoint

logger = logging.getLogger("uvicorn.error")

_DEFAULT_BASE_FARE = Decimal("250")
_DEFAULT_PRICE_PER_KM = Decimal("240")
_DEFAULT_PRICE_PER_MIN = Decimal("0")
_ADDRESS_PRECISIONS = frozenset({"address", "street", "landmark"})  # ticket 398
_SURGE_CAP = SURGE_CAP  # ticket 393: the cap lives in ride/domain/surge.py
_SHARE_TOKEN_BYTES = 24
_SHARE_TTL_HOURS = 24
_SUPPLEMENT_FIXED_AMOUNTS = {
    "toll": Decimal("500"),
    "parking": Decimal("200"),
    "baggage_standard": Decimal("500"),
    "baggage_large": Decimal("1000"),
}
_SUPPLEMENT_OTHER_MAX = Decimal("1000")
# Passed on to the driver in full: no commission on these (human, 2026-12-08, ticket 315).
_COMMISSION_FREE_SUPPLEMENTS = frozenset({"toll", "parking"})
# A destination can be changed from the order until the ride ends (ticket 316).
_DESTINATION_CHANGE_STATUSES = frozenset({
    RideStatus.REQUESTED, RideStatus.MATCHED, RideStatus.DRIVER_EN_ROUTE, RideStatus.ARRIVED,
    RideStatus.IN_PROGRESS, RideStatus.WAITING,
})
_SUPPLEMENT_CATALOG = (
    {"type": "toll", "label": "Peage", "amount_xof": 500},
    {"type": "parking", "label": "Parking", "amount_xof": 200},
    {"type": "baggage_standard", "label": "Bagage", "amount_xof": 500},
    {"type": "baggage_large", "label": "Bagage volumineux", "amount_xof": 1000},
    {
        "type": "other",
        "label": "Autre frais",
        "minimum_amount_xof": 1,
        "maximum_amount_xof": 1000,
        "requires_custom_label": True,
    },
)


def iso_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


@dataclass
class RideService:
    ride_repo: RideRepository
    routing: MapProvider
    pricing_rules: PricingRuleRepository
    trace_provider: TraceProvider | None = None
    quote_repo: RideQuoteRepository | None = None
    driver_repo: DriverProfileRepository | None = None
    vehicle_repo: VehicleRepository | None = None
    user_repo: UserRepository | None = None
    # Live driver positions (Redis), for the ride detail of the passenger; anything with `live_position(user_id)`.
    driver_locations: Any | None = None
    emergency_contact_repo: EmergencyContactRepository | None = None
    emergency_notifications: EmergencyNotificationService | None = None
    diddifiles: DiddiFilesClient | None = None
    priority_ledger: PriorityLedger | None = None
    payment_repo: PaymentRepository | None = None
    diddirewards: DiddiRewardsClient | None = None
    # Ticket 393: SURGE_MULTIPLIER_OVERRIDE, set by the dependency builders (not read from settings here).
    surge_override: Decimal | None = None
    # Ticket 398: fill a missing quote address from DiddiMap (set by the dependency builder).
    reverse_geocoding: bool = False
    # Ticket 408: the VTC pricing policy (None = the old rule), the cap of every multiplier
    # (`PRICING_SURGE_CAP`) and the fixed toll amount (`PRICING_TOLL_FIXED_XOF`).
    pricing_policy: PricingPolicy | None = None
    surge_cap: Decimal = SURGE_CAP
    toll_fixed_amount: Decimal = Decimal("500")

    async def _record_priority_outcome(self, ride: Ride) -> None:
        """Append the terminal-ride priority fact (SCRUM-63). No-op unless a
        ledger is wired and the ride is a completed / driver-cancelled one —
        so the call sites stay one-liners with no point logic of their own."""
        if self.priority_ledger is not None:
            await self.priority_ledger.record_ride_outcome(ride)

    async def estimate_pricing(
        self,
        pickup: GeoPoint,
        dropoff: GeoPoint,
        vehicle_category: str,
        comfort_level: str = "standard",
    ) -> dict:
        category = _vehicle_category(vehicle_category)
        comfort = _comfort_level(comfort_level)

        estimate = await self.routing.estimate(origin=pickup, destination=dropoff, profile="palh_vtc")
        return await self._price_route(
            _coerce_decimal(estimate.distance_km), int(estimate.duration_seconds), category, comfort,
            normal_duration_seconds=getattr(estimate, "normal_duration_seconds", None),
            traffic_status=getattr(estimate, "traffic_status", "not_requested"),
        )

    async def _price_route(
        self, distance_km: Decimal, duration_seconds: int, category: VehicleCategory, comfort: ComfortLevel,
        *, normal_duration_seconds: int | None = None, traffic_status: str = "not_requested",
    ) -> dict:
        if distance_km <= 0:
            raise ApiError(502, "DIDDIMAP_INVALID_RESPONSE", "Distance DiddiMap invalide.")

        rule = await self.pricing_rules.find_active(city="Abidjan", vehicle_category=category)
        if self.pricing_policy is not None:
            pricing, multiplier, extras = price_quote(
                self.pricing_policy,
                distance_km=distance_km,
                duration_seconds=duration_seconds,
                normal_duration_seconds=normal_duration_seconds,
                traffic_status=traffic_status,
                comfort=comfort.value,
                stored_surge=rule.surge_multiplier if rule else None,
                stored_mode=rule.surge_mode if rule else "floor",
                override=self.surge_override,
                commission_rate=Decimal(str(settings.diddigo_commission_rate)),
            )
            return _pricing_response(
                distance_km, duration_seconds, pricing, multiplier, comfort,
                surge_cap=self.pricing_policy.surge_cap,
                comfort_multiplier=pricing["comfort_multiplier"], extras=extras,
            )
        base_fare = rule.base_fare if rule else _DEFAULT_BASE_FARE
        price_per_km = rule.price_per_km if rule else _DEFAULT_PRICE_PER_KM
        price_per_min = rule.price_per_min if rule else _DEFAULT_PRICE_PER_MIN
        surge_multiplier, _source = effective_surge(
            rule.surge_multiplier if rule else None, self.surge_override, self.surge_cap,
        )
        pricing = _pricing_breakdown(
            distance_km=distance_km,
            duration_seconds=duration_seconds,
            base_fare=base_fare,
            price_per_km=price_per_km,
            price_per_min=price_per_min,
            surge_multiplier=surge_multiplier,
            comfort_multiplier=_comfort_multiplier(comfort),
        )
        return _pricing_response(
            distance_km, duration_seconds, pricing, surge_multiplier, comfort, surge_cap=self.surge_cap,
        )

    async def _address_or_lookup(self, point: GeoPoint, address: str | None) -> str | None:
        """The address the app sent, else (switch on) DiddiMap's address for the point when it is
        precise enough, else None. Never raises: an address is optional (ticket 398)."""
        cleaned = _clean_address(address)
        if cleaned is not None or not self.reverse_geocoding:
            return cleaned
        found = await self.routing.reverse_geocode(point)
        if found is None or found.precision not in _ADDRESS_PRECISIONS:
            return None
        return _clean_address(found.formatted)

    async def create_quote(
        self,
        *,
        passenger_user_id: UUID,
        pickup: GeoPoint,
        pickup_address: str | None,
        dropoff: GeoPoint,
        dropoff_address: str | None,
        vehicle_category: str,
        comfort_level: str,
        campaign_id: str | None = None,
        request_id: str | None = None,
        fissa_ref: UUID | None = None,
    ) -> dict:
        if self.quote_repo is None:
            raise ApiError(503, "QUOTE_STORE_UNAVAILABLE", "Le service de devis est indisponible.")
        category = _vehicle_category(vehicle_category)
        comfort = _comfort_level(comfort_level)
        estimate = await self.estimate_pricing(pickup, dropoff, vehicle_category, comfort_level)
        pickup_address, dropoff_address = await asyncio.gather(
            self._address_or_lookup(pickup, pickup_address),
            self._address_or_lookup(dropoff, dropoff_address),
        )
        now = datetime.now(UTC)
        quote = RideQuote(
            id=RideQuote.new_id(),
            passenger_user_id=passenger_user_id,
            pickup_location=pickup,
            pickup_address=pickup_address,
            dropoff_location=dropoff,
            dropoff_address=dropoff_address,
            vehicle_category=category,
            comfort_level=comfort,
            estimated_fare=Decimal(estimate["estimated_fare"]),
            distance_km=Decimal(str(estimate["distance_km"])),
            duration_seconds=int(estimate["duration_seconds"]),
            base_fare=Decimal(estimate["base_fare"]),
            distance_fare=Decimal(estimate["distance_fare"]),
            duration_fare=Decimal(estimate["duration_fare"]),
            surge_multiplier=Decimal(str(estimate["surge_multiplier"])),
            surge_cap=Decimal(str(estimate["surge_cap"])),
            commission_rate=Decimal(str(estimate["commission_rate"])),
            platform_commission=Decimal(estimate["platform_commission"]),
            driver_payout_estimate=Decimal(estimate["driver_payout_estimate"]),
            tariff_version=_tariff_version(self.pricing_policy),
            expires_at=now + timedelta(seconds=settings.ride_quote_ttl_seconds),
            created_at=now,
            fissa_search_id=fissa_ref,
        )
        # Offers apply by themselves (ticket 040): with auto-quote on, Rewards is asked at every
        # estimate and picks the customer's best offer. A campaign_id sent by the app is still honoured.
        ask_rewards = bool(campaign_id) or settings.diddi_rewards_auto_quote_enabled
        if ask_rewards and settings.diddi_rewards_enabled and self.diddirewards is not None:
            quote.rewards_campaign_id = campaign_id
            try:
                rewards_quote = await self.diddirewards.quote(
                    consumer_id=passenger_user_id,
                    campaign_id=campaign_id,
                    amount_initial_minor=xof_int(quote.estimated_fare),
                    request_id=request_id or str(quote.id),
                    # Price shown = price paid while this quote is valid (decision 2026-11-25, point 1).
                    honour_until=iso_utc(quote.expires_at),
                )
            except ApiError as exc:
                # Une promotion indisponible ne doit jamais empecher un devis : plein tarif, raison explicite.
                log_event(
                    "ride.quote.rewards_unavailable", quote_id=quote.id, campaign_id=campaign_id,
                    error_code=exc.code, status_code=exc.status_code,
                )
                # Nothing was asked by the app: no rewards block, plain full price.
                quote.rewards_reason = "rewards_unavailable" if campaign_id else None
            else:
                # Non eligible : Rewards renvoie eligible=false sans entitlement_id ; ce n'est pas une erreur.
                quote.rewards_entitlement_id = _optional_uuid(rewards_quote, "entitlement_id")
                quote.rewards_campaign_version_id = _optional_uuid(rewards_quote, "campaign_version_id")
                quote.rewards_discount_amount = _money_value(rewards_quote, "discount_amount_minor")
                quote.rewards_final_amount = _money_value(rewards_quote, "final_amount_minor")
                quote.rewards_reason = str(rewards_quote.get("reason") or "") or None
                if not rewards_quote.get("eligible", quote.rewards_entitlement_id is not None):
                    quote.rewards_entitlement_id = None
                    quote.rewards_discount_amount = Decimal("0")
                    quote.rewards_final_amount = quote.estimated_fare
                else:
                    # Kept to be sent back at reserve, and the offer to show (ticket 040).
                    quote.rewards_quote_id = _optional_uuid(rewards_quote, "quote_id")
                    offer = rewards_quote.get("offer")
                    quote.rewards_offer = offer if isinstance(offer, dict) else None
                if quote.rewards_entitlement_id is not None and not campaign_id:
                    # Rewards chose the offer: keep the campaign it names (None on an older Rewards).
                    quote.rewards_campaign_id = str(rewards_quote.get("campaign_id") or "") or None
                if not campaign_id and quote.rewards_entitlement_id is None:
                    # The app asked for nothing and nothing applies: no "offer refused" message to show.
                    quote.rewards_reason = None
        await self.quote_repo.save(quote)
        log_event(
            "ride.quote.addresses", quote_id=quote.id,
            pickup_address_present=bool(quote.pickup_address),
            dropoff_address_present=bool(quote.dropoff_address),
        )
        response = {
            **estimate,
            "quote_id": str(quote.id),
            "tariff_version": quote.tariff_version,
            "expires_at": iso_utc(quote.expires_at),
        }
        if quote.rewards_campaign_id is not None or quote.rewards_entitlement_id is not None:
            response["rewards"] = {
                "campaign_id": quote.rewards_campaign_id,
                "eligible": quote.rewards_entitlement_id is not None
                and quote.rewards_discount_amount is not None
                and quote.rewards_discount_amount > 0,
                "entitlement_id": str(quote.rewards_entitlement_id) if quote.rewards_entitlement_id else None,
                "campaign_version_id": str(quote.rewards_campaign_version_id)
                if quote.rewards_campaign_version_id
                else None,
                "discount_amount_minor": xof_int(quote.rewards_discount_amount or 0),
                "final_amount_minor": xof_int(quote.rewards_final_amount or quote.estimated_fare),
                "currency": "XOF",
                "reason": quote.rewards_reason,
                # Display data from Rewards, relayed untouched; null when no offer applies.
                "offer": quote.rewards_offer,
            }
        return response

    async def request_ride(
        self,
        *,
        passenger_user_id: UUID,
        is_review_account: bool = False,
        quote_id: UUID,
        payment_method: str,
        scheduled_at: datetime | None,
    ) -> Ride:
        method = _payment_method(payment_method)
        if self.quote_repo is None:
            raise ApiError(503, "QUOTE_STORE_UNAVAILABLE", "Le service de devis est indisponible.")
        quote = await self.quote_repo.find_by_id(quote_id)
        if quote is None or quote.passenger_user_id != passenger_user_id:
            raise ApiError(404, "QUOTE_NOT_FOUND", "Devis introuvable.")
        now = datetime.now(UTC)
        if quote.consumed_at is not None:
            raise ApiError(409, "QUOTE_ALREADY_USED", "Ce devis a deja ete utilise.")
        if quote.expires_at <= now:
            raise ApiError(409, "QUOTE_EXPIRED", "Ce devis a expire. Demandez un nouveau devis.")
        if await self.ride_repo.has_active_ride(passenger_user_id):
            raise ApiError(
                409,
                "ACTIVE_RIDE_ALREADY_EXISTS",
                "Un passager ne peut pas avoir deux courses actives simultanement.",
            )

        ride = Ride(
            id=Ride.new_id(),
            passenger_user_id=passenger_user_id,
            status=RideStatus.REQUESTED,
            vehicle_category=quote.vehicle_category,
            comfort_level=quote.comfort_level,
            is_review_account=is_review_account,
            pickup_location=quote.pickup_location,
            pickup_address=quote.pickup_address,
            dropoff_location=quote.dropoff_location,
            dropoff_address=quote.dropoff_address,
            scheduled_at=scheduled_at,
            estimated_fare=quote.estimated_fare,
            currency="XOF",
            distance_km=quote.distance_km,
            duration_seconds=quote.duration_seconds,
            base_fare=quote.base_fare,
            distance_fare=quote.distance_fare,
            duration_fare=quote.duration_fare,
            surge_multiplier=quote.surge_multiplier,
            surge_cap=quote.surge_cap,
            commission_rate=quote.commission_rate,
            platform_commission=quote.platform_commission,
            driver_payout_estimate=quote.driver_payout_estimate,
            payment_method=method,
            quote_id=quote.id,
            rewards_campaign_id=quote.rewards_campaign_id,
            rewards_entitlement_id=quote.rewards_entitlement_id,
            rewards_campaign_version_id=quote.rewards_campaign_version_id,
            rewards_discount_amount=quote.rewards_discount_amount,
            rewards_status="quoted" if quote.rewards_entitlement_id else None,
            # Frozen at order time: the receipt shows the offer as it was when ordered.
            rewards_offer=_frozen_offer(quote.rewards_offer) if quote.rewards_entitlement_id else None,
            requested_at=now,
        )
        await self.ride_repo.save(ride)
        # Ticket 372: heatmap demand, one in-memory increment; never raises.
        record_ride_requested(quote.pickup_location.lat, quote.pickup_location.lng)
        await self.quote_repo.consume(quote, ride_id=ride.id, consumed_at=now)
        if (
            self.diddirewards is not None
            and settings.diddi_rewards_enabled
            and ride.rewards_entitlement_id is not None
            and ride.rewards_discount_amount is not None
            and ride.rewards_discount_amount > 0
        ):
            try:
                reservation = await self.diddirewards.reserve(
                    consumer_id=passenger_user_id,
                    entitlement_id=ride.rewards_entitlement_id,
                    ride_id=ride.id,
                    requested_amount_minor=xof_int(ride.rewards_discount_amount),
                    idempotency_key=f"diddigo:ride:{ride.id}:rewards-reserve:v1",
                    request_id=str(ride.id),
                    # No expires_at: the quote expiry says nothing about when the ride is paid.
                    # DiddiGo closes every reservation itself (confirm or release, ticket 014).
                    quote_id=quote.rewards_quote_id,
                )
            except ApiError as exc:
                if _rewards_refusal_code(exc) == "right_used_up":
                    # The only case where the quoted discount is not honoured (decision 2026-11-25,
                    # point 1): the right was used up by another order. The error rolls the request
                    # back, so the ride is not created and the quote is not consumed.
                    log_event(
                        "rewards.reservation.right_used_up", level="warning",
                        quote_id=quote.id, passenger_user_id=passenger_user_id,
                    )
                    raise ApiError(
                        409,
                        "REWARDS_OFFER_ALREADY_USED",
                        "Cette offre a deja servi pour une autre commande. Demandez un nouveau devis.",
                    ) from exc
                raise
            ride.rewards_reservation_id = _required_uuid(reservation, "reservation_id")
            ride.rewards_status = "reserved"
            # With quote_honoured=true Rewards reserves exactly the quoted discount. Otherwise
            # (quote expired on Rewards side, right partly used, older Rewards) it may reserve
            # less, and the ride discount must be what was really reserved or the confirm is refused.
            quoted_amount = ride.rewards_discount_amount
            reserved_amount = _money_value(reservation, "reserved_amount_minor")
            if reserved_amount is None:
                log_event(
                    "rewards.reservation.amount_missing", level="warning", ride_id=ride.id, quoted=quoted_amount
                )
            elif reserved_amount < quoted_amount:
                ride.rewards_discount_amount = reserved_amount
                log_event(
                    "rewards.reservation.partial",
                    level="error" if reservation.get("quote_honoured") is True else "warning",
                    ride_id=ride.id,
                    quoted=quoted_amount,
                    reserved=reserved_amount,
                    quote_honoured=reservation.get("quote_honoured"),
                    quote_reason=reservation.get("quote_reason"),
                )
            await self.ride_repo.save(ride)
            if ride.rewards_discount_amount <= 0:
                await self._release_rewards_if_needed(ride, reason="nothing_reserved")
        for transition in ride.status_history:
            await self.ride_repo.record_status_transition(transition)
        log_event(
            "ride.created",
            ride_id=ride.id,
            passenger_user_id=passenger_user_id,
            vehicle_category=quote.vehicle_category.value,
            comfort_level=quote.comfort_level.value,
            payment_method=method.value,
            is_review_account=is_review_account,
            estimated_fare=ride.estimated_fare,
            distance_km=ride.distance_km,
            duration_seconds=ride.duration_seconds,
        )
        return ride

    async def load_ride(self, ride_id: UUID) -> Ride:
        ride = await self.ride_repo.find_by_id(ride_id)
        if ride is None:
            raise ApiError(404, "RIDE_NOT_FOUND", "Aucune course trouvee avec cet identifiant.")
        return ride

    async def get_ride(self, ride_id: UUID, *, actor_user_id: UUID, actor_role: str) -> dict:
        ride = await self.load_ride(ride_id)
        is_admin = actor_role == "admin"
        is_passenger = ride.passenger_user_id == actor_user_id
        is_assigned_driver = await self._is_assigned_driver(ride, actor_user_id)
        if not is_passenger and not is_assigned_driver and not is_admin:
            logger.warning(
                "ride_detail_denied ride_id=%s actor_user_id=%s actor_role=%s passenger_user_id=%s driver_id=%s",
                ride_id,
                actor_user_id,
                actor_role,
                ride.passenger_user_id,
                ride.driver_id,
            )
            raise ApiError(403, "RIDE_NOT_OWNED_BY_USER", "Cette course ne vous appartient pas.")
        viewer_role = "admin" if is_admin else "driver" if is_assigned_driver else "passenger"
        return await self._detail_payload(ride, driver=await self._driver_payload(ride), viewer_role=viewer_role)

    async def _detail_payload(self, ride: Ride, driver: dict | None, *, viewer_role: str) -> dict:
        payload = _ride_detail_payload(ride, driver, viewer_role=viewer_role)
        if self.pricing_policy is not None and "pricing" in payload and isinstance(payload["pricing"], dict):
            payload["pricing"]["comfort_multiplier"] = float(
                self.pricing_policy.comfort_multiplier(ride.comfort_level.value)
            )
        if _money_visible(ride, viewer_role):  # money hidden from this viewer stays hidden
            minimum = self.pricing_policy.minimum_fare if self.pricing_policy is not None else None
            payload["pricing"]["surge_amount"] = _ride_surge_amount(ride, minimum)
        payload["stops"] = [_stop_payload(stop) for stop in await self.ride_repo.list_stops(ride.id)]
        payload["passenger"] = await self._passenger_payload(ride, viewer_role=viewer_role)
        payload["driver_location"] = await self._driver_location_payload(ride, viewer_role=viewer_role)
        payload["emergency"]["support_notified"] = await self._support_notified(ride)
        return payload

    async def _support_notified(self, ride: Ride) -> bool:
        """Whether the last SOS of the ride reached the support (same value as the SOS answer), so the apps
        still know it when they read the ride again. False when the ride never had an SOS."""
        if ride.emergency_requested_at is None:
            return False
        latest = await self.ride_repo.latest_emergency_event(ride.id)
        return latest is not None and _support_was_notified(latest.notification_results or [])

    async def _driver_location_payload(self, ride: Ride, *, viewer_role: str) -> dict | None:
        """Where the driver is now, for the passenger (and an admin) while the ride is live: a fallback for the
        map when the WebSocket is down. Only a recent position (pushed within the presence window), else None.
        Never fails the ride detail."""
        if (
            viewer_role not in {"admin", "passenger"}
            or ride.status not in _LIVE_RIDE_STATUSES
            or ride.driver_id is None
            or self.driver_locations is None
        ):
            return None
        try:
            driver_user_id = await self.ride_repo.driver_user_id(ride.driver_id)
            live = await self.driver_locations.live_position(driver_user_id) if driver_user_id else None
        except Exception as exc:  # Redis down must not break the ride detail
            log_event("ride.detail.driver_location_failed", level="warning", ride_id=ride.id,
                      error_type=type(exc).__name__)
            return None
        if live is None:
            return None
        position, received_at = live
        return {"lat": position.lat, "lng": position.lng, "at": iso_utc(received_at)}

    async def _passenger_payload(self, ride: Ride, *, viewer_role: str) -> dict:
        """The passenger's name and phone (ticket 510). The passenger and an admin always see them; the
        assigned driver only while the ride is live (no number kept after the trip). A placeholder phone
        (`+000...`) counts as none, like for payments."""
        payload = {"id": str(ride.passenger_user_id), "full_name": None, "phone": None}
        visible = viewer_role in {"admin", "passenger"} or (
            viewer_role == "driver" and ride.status in _LIVE_RIDE_STATUSES
        )
        if not visible or self.user_repo is None:
            return payload
        user = await self.user_repo.find_by_id(ride.passenger_user_id)
        if user is None:
            return payload
        payload["full_name"] = user.full_name
        payload["phone"] = user.phone if user.phone and not user.phone.startswith("+000") else None
        return payload

    async def _driver_payload(self, ride: Ride) -> dict | None:
        if ride.driver_id is None or self.driver_repo is None:
            return None
        profile = await self.driver_repo.find_by_id(ride.driver_id)
        if profile is None:
            return None
        vehicle = await self.vehicle_repo.find_active_for_driver(profile.id) if self.vehicle_repo else None
        full_name = None
        phone = None
        if self.user_repo is not None:
            user = await self.user_repo.find_by_id(profile.user_id)
            if user is not None:
                full_name = user.full_name
                phone = user.phone
        photo_url = None
        if self.diddifiles is not None:
            photo_url = await self.diddifiles.resolve_public_url(profile.profile_photo_file_id)
        return {
            "id": str(profile.id),
            "user_id": str(profile.user_id),
            "full_name": full_name,
            "rating_avg": float(profile.rating_avg),
            "rating_count": profile.rating_count,
            "rating_status": "new" if profile.rating_count == 0 else "rated",
            "phone": phone,
            "photo_url": photo_url,
            "vehicle": {
                "make": vehicle.make,
                "model": vehicle.model,
                "color": vehicle.color,
                "plate_number": vehicle.plate_number,
                "category": vehicle.category.value,
                "comfort_level": vehicle.comfort_level.value,
            }
            if vehicle
            else None,
        }

    async def list_rides(
        self,
        *,
        actor_user_id: UUID,
        actor_role: str,
        view_role: str | None = None,
        passenger_user_id: UUID | None = None,
        driver_id: UUID | None = None,
        status: RideStatus | None = None,
        from_date: datetime | None = None,
        to_date: datetime | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> dict:
        identity_role = _normalise_actor_role(actor_role)
        selected_role = view_role or identity_role
        if selected_role not in {"admin", "passenger", "driver"}:
            raise ApiError(422, "INVALID_ROLE", "Vue de courses inconnue.")
        if selected_role == "admin" and identity_role != "admin":
            raise ApiError(403, "FORBIDDEN_ROLE", "Rôle insuffisant pour cette action.")
        if selected_role == "driver":
            if identity_role != "admin" or driver_id is None:
                driver_id = await self._driver_profile_id_for_user(actor_user_id)
            if driver_id is None:
                return _paginated_rides([], 0, page=page, page_size=page_size)
        elif selected_role == "passenger":
            passenger_user_id = actor_user_id
            driver_id = None
        rides, total = await self.ride_repo.list_by(
            passenger_user_id=passenger_user_id,
            driver_id=driver_id,
            status=status,
            from_date=from_date,
            to_date=to_date,
            page=page,
            page_size=page_size,
        )
        return _paginated_rides(rides, total, page=page, page_size=page_size)

    async def get_active_ride(self, *, actor_user_id: UUID, actor_role: str) -> dict:
        """Return the caller's single active ride, if any.

        The database rule already prevents a passenger from holding multiple
        active rides. Drivers are similarly assigned to at most one active
        ride, so the response is intentionally a resource, not a list.
        """
        if _normalise_actor_role(actor_role) == "driver":
            ride = await self.ride_repo.find_active_by_driver_user_id(actor_user_id)
            viewer_role = "driver"
        else:
            ride = await self.ride_repo.find_active_by_passenger_user_id(actor_user_id)
            viewer_role = "passenger"
        if ride is None:
            raise ApiError(404, "ACTIVE_RIDE_NOT_FOUND", "Aucune course active pour cet utilisateur.")
        driver = await self._driver_payload(ride)
        return await self._detail_payload(ride, driver=driver, viewer_role=viewer_role)

    def get_supplement_catalog(self) -> dict:
        """Expose pricing rules so mobile clients never hard-code fare add-ons."""
        return {"currency": "XOF", "items": list(_SUPPLEMENT_CATALOG)}

    async def update_status(
        self,
        ride_id: UUID,
        new_status: RideStatus,
        *,
        actor_user_id: UUID,
        actor_role: str = "driver",
    ) -> dict:
        ride = await self.load_ride(ride_id)
        if actor_role != "admin" and not await self._is_assigned_driver(ride, actor_user_id):
            raise ApiError(
                403,
                "RIDE_NOT_OWNED_BY_USER",
                "Seul le chauffeur assigne peut modifier l'etat de cette course.",
            )
        if ride.status is RideStatus.COMPLETED and new_status is RideStatus.COMPLETED:
            log_event(
                "ride.completion.retry",
                level="warning",
                ride_id=ride.id,
                actor_user_id=actor_user_id,
                actor_role=actor_role,
            )
            viewer_role = "admin" if actor_role == "admin" else "driver"
            return await self._detail_payload(ride, driver=None, viewer_role=viewer_role)
        if ride.status is RideStatus.WAITING and new_status is RideStatus.IN_PROGRESS:
            raise ApiError(
                409,
                "WAITING_STOP_ENDPOINT_REQUIRED",
                "Utilisez la route d'arret d'attente pour reprendre la course.",
            )
        if new_status is RideStatus.IN_PROGRESS:
            raise ApiError(409, "RIDE_START_CODE_REQUIRED", "Utilisez la route de demarrage avec le code passager.")
        if new_status is RideStatus.COMPLETED and ride.status is RideStatus.WAITING:
            await self.stop_waiting(
                ride_id,
                actor_user_id=actor_user_id,
                actor_role=actor_role,
                reason="ride_completed",
            )
            ride = await self.load_ride(ride_id)
        if new_status is RideStatus.IN_PROGRESS:
            await self._ensure_map_trace_started(ride)
        if new_status is RideStatus.COMPLETED:
            try:
                await self._apply_actual_pricing_if_possible(ride)
            except ApiError as exc:
                ride.trace_analysis_status = "provider_error"
                ride.trace_analysis_error_code = exc.code
                logger.exception(
                    "ride_actual_pricing_failed ride_id=%s error_code=%s; completing_with_locked_fare",
                    ride.id,
                    exc.code,
                )
                log_event(
                    "ride.actual_pricing.failed",
                    level="error",
                    ride_id=ride.id,
                    map_trace_id=ride.map_trace_id,
                    error_code=exc.code,
                    fallback="locked_estimated_fare",
                )
        try:
            ride.transition(new_status)
        except InvalidStatusTransition as exc:
            raise ApiError(
                409,
                "INVALID_STATUS_TRANSITION",
                "Transition de statut invalide.",
                {"current_status": ride.status.value, "attempted_status": new_status.value},
            ) from exc
        if new_status is RideStatus.COMPLETED:
            ride.completion_reason = ride.completion_reason or "destination_reached"
            base_fare = ride.final_fare or ride.estimated_fare or Decimal("0")
            _settle_fare(
                ride,
                base_fare + ride.pre_ride_wait_fee + ride.waiting_fee + ride.supplements_total,
                commission_free=await self._commission_free_supplements_total(ride),
            )
        await self.ride_repo.save(ride)
        for transition in ride.status_history:
            await self.ride_repo.record_status_transition(transition)
        await self._record_priority_outcome(ride)
        log_event(
            "ride.status_changed",
            ride_id=ride.id,
            actor_user_id=actor_user_id,
            actor_role=actor_role,
            status=ride.status.value,
        )
        viewer_role = "admin" if actor_role == "admin" else "driver"
        return await self._detail_payload(ride, driver=None, viewer_role=viewer_role)

    async def request_early_stop(self, ride_id: UUID, *, passenger_user_id: UUID) -> dict:
        ride = await self.load_ride(ride_id)
        if ride.passenger_user_id != passenger_user_id:
            raise ApiError(403, "RIDE_NOT_OWNED_BY_USER", "Cette course ne vous appartient pas.")
        if ride.status not in {RideStatus.IN_PROGRESS, RideStatus.WAITING}:
            raise ApiError(409, "EARLY_STOP_INVALID_RIDE_STATUS", "L'arret anticipe exige une course en cours.")
        now = datetime.now(UTC)
        ride.early_stop_requested_at = now
        ride.early_stop_expires_at = now + timedelta(minutes=2)
        ride.early_stop_requested_by_user_id = passenger_user_id
        await self.ride_repo.save(ride)
        amount = await self._provisional_early_stop_amount(ride, now=now)
        log_event("ride.early_stop.requested", ride_id=ride.id, expires_at=ride.early_stop_expires_at)
        return _early_stop_payload(ride, amount=amount, provisional=True)

    async def confirm_early_stop(
        self,
        ride_id: UUID,
        *,
        actor_user_id: UUID,
        actor_role: str,
    ) -> dict:
        ride = await self.load_ride(ride_id)
        if actor_role != "admin" and not await self._is_assigned_driver(ride, actor_user_id):
            raise ApiError(403, "RIDE_NOT_OWNED_BY_USER", "Seul le chauffeur assigne peut confirmer l'arret.")
        if ride.status not in {RideStatus.IN_PROGRESS, RideStatus.WAITING}:
            raise ApiError(409, "EARLY_STOP_INVALID_RIDE_STATUS", "Cette course ne peut plus etre arretee.")
        now = datetime.now(UTC)
        if ride.early_stop_requested_at is None or ride.early_stop_expires_at is None:
            raise ApiError(409, "EARLY_STOP_NOT_REQUESTED", "Aucune demande d'arret anticipe active.")
        if ride.early_stop_expires_at <= now:
            raise ApiError(409, "EARLY_STOP_REQUEST_EXPIRED", "La demande d'arret anticipe a expire.")
        if ride.status is RideStatus.WAITING:
            await self.stop_waiting(
                ride_id,
                actor_user_id=actor_user_id,
                actor_role=actor_role,
                reason="early_stop",
            )
            ride = await self.load_ride(ride_id)
        await self._apply_actual_pricing_if_possible(ride)
        if ride.trace_analysis_status != "applied" or ride.actual_pricing_fare is None:
            raise ApiError(
                503,
                "EARLY_STOP_PRICING_UNAVAILABLE",
                "La trace chauffeur ne permet pas encore de calculer le prix de l'arret anticipe.",
            )
        _settle_fare(
            ride,
            max(ride.base_fare or _DEFAULT_BASE_FARE, ride.actual_pricing_fare)
            + ride.pre_ride_wait_fee + ride.waiting_fee + ride.supplements_total,
            commission_free=await self._commission_free_supplements_total(ride),
        )
        ride.completion_reason = "early_stop"
        ride.early_stop_confirmed_at = now
        ride.transition(RideStatus.COMPLETED, when=now, metadata={"completion_reason": "early_stop"})
        await self.ride_repo.save(ride)
        for transition in ride.status_history:
            await self.ride_repo.record_status_transition(transition)
        await self._record_priority_outcome(ride)
        log_event("ride.early_stop.confirmed", ride_id=ride.id, final_fare=ride.final_fare)
        return _early_stop_payload(ride, amount=ride.final_fare, provisional=False)

    def _breakdown_for_ride(self, ride: Ride, distance_km: Decimal, duration_seconds: int) -> dict:
        """The fare of a distance and a time for this ride (early stop, measured trip). With the VTC
        policy on, the new formula and the ride's own multiplier; else the old rule (ticket 408)."""
        multiplier = min(ride.surge_multiplier, self.surge_cap)
        if self.pricing_policy is not None:
            return price_trip(
                self.pricing_policy, distance_km=distance_km, duration_seconds=duration_seconds,
                comfort=ride.comfort_level.value, multiplier=multiplier,
                commission_rate=Decimal(str(settings.diddigo_commission_rate)),
            )
        return _pricing_breakdown(
            distance_km=distance_km,
            duration_seconds=duration_seconds,
            base_fare=ride.base_fare or _DEFAULT_BASE_FARE,
            price_per_km=_infer_price_per_km(ride),
            price_per_min=_infer_price_per_min(ride),
            surge_multiplier=multiplier,
            comfort_multiplier=_comfort_multiplier(ride.comfort_level),
        )

    async def _provisional_early_stop_amount(self, ride: Ride, *, now: datetime) -> Decimal:
        points = await self.ride_repo.list_route_points(ride.id)
        distance_km = sum(
            (
                Decimal(str(_distance_meters(previous.location, current.location) / 1000))
                for previous, current in zip(points, points[1:], strict=False)
            ),
            Decimal("0"),
        )
        duration_seconds = max(0, int((now - ride.started_at).total_seconds())) if ride.started_at else 0
        pricing = self._breakdown_for_ride(ride, distance_km, duration_seconds)
        return max(ride.base_fare or _DEFAULT_BASE_FARE, pricing["total_fare"]) + (
            ride.pre_ride_wait_fee + ride.waiting_fee + ride.supplements_total
        )

    async def mark_arrived(
        self,
        ride_id: UUID,
        *,
        actor_user_id: UUID,
        actor_role: str,
        driver_position: GeoPoint | None,
    ) -> dict:
        ride = await self.load_ride(ride_id)
        if actor_role != "admin" and not await self._is_assigned_driver(ride, actor_user_id):
            raise ApiError(403, "RIDE_NOT_OWNED_BY_USER", "Seul le chauffeur assigne peut signaler son arrivee.")
        if ride.status is RideStatus.ARRIVED:
            return _pre_ride_payload(ride)
        if ride.status is not RideStatus.DRIVER_EN_ROUTE:
            raise ApiError(409, "ARRIVAL_INVALID_RIDE_STATUS", "La course ne permet pas de signaler l'arrivee.")
        if driver_position is None or ride.pickup_location is None:
            raise ApiError(422, "DRIVER_LOCATION_REQUIRED", "Une position chauffeur recente est requise.")
        distance_m = _distance_meters(driver_position, ride.pickup_location)
        if distance_m > settings.driver_arrival_max_distance_meters:
            raise ApiError(
                422,
                "DRIVER_TOO_FAR_FROM_PICKUP",
                "Le chauffeur est trop loin du point de prise en charge.",
                {
                    "distance_meters": round(distance_m, 1),
                    "maximum_meters": settings.driver_arrival_max_distance_meters,
                },
            )
        now = datetime.now(UTC)
        code = _ride_start_code(ride.id)
        ride.start_code_hash = _hash_start_code(ride.id, code)
        ride.pre_ride_wait_started_at = now
        ride.transition(RideStatus.ARRIVED, when=now, metadata={"distance_meters": round(distance_m, 1)})
        await self.ride_repo.save(ride)
        await self.ride_repo.record_status_transition(ride.status_history[-1])
        log_event("ride.driver_arrived", ride_id=ride.id, distance_meters=distance_m)
        return _pre_ride_payload(ride)

    async def start_ride_with_code(
        self,
        ride_id: UUID,
        *,
        actor_user_id: UUID,
        actor_role: str,
        code: str,
    ) -> dict:
        ride = await self.load_ride(ride_id)
        if actor_role != "admin" and not await self._is_assigned_driver(ride, actor_user_id):
            raise ApiError(403, "RIDE_NOT_OWNED_BY_USER", "Seul le chauffeur assigne peut demarrer la course.")
        if ride.status is not RideStatus.ARRIVED:
            raise ApiError(409, "RIDE_START_INVALID_STATUS", "Le chauffeur doit d'abord signaler son arrivee.")
        if ride.start_code_used_at is not None:
            raise ApiError(409, "RIDE_START_CODE_ALREADY_USED", "Le code de demarrage a deja ete utilise.")
        if ride.start_code_blocked_at is not None:
            raise ApiError(423, "RIDE_START_CODE_BLOCKED", "Le code est bloque. Contactez le support.")
        expected_hash = ride.start_code_hash or ""
        if not hmac.compare_digest(expected_hash, _hash_start_code(ride.id, code)):
            ride.start_code_attempts += 1
            if ride.start_code_attempts >= settings.ride_start_code_max_attempts:
                ride.start_code_blocked_at = datetime.now(UTC)
                log_event(
                    "ride_start_code_blocked", level="warning", ride_id=ride.id, attempts=ride.start_code_attempts
                )
            await self.ride_repo.save(ride)
            # The API intentionally returns an error for an invalid code. Commit
            # the security counter first, otherwise get_session rolls it back
            # while producing that error response and brute-force protection is
            # silently disabled.
            await self.ride_repo.commit()
            code_name = "RIDE_START_CODE_BLOCKED" if ride.start_code_blocked_at else "INVALID_RIDE_START_CODE"
            status_code = 423 if ride.start_code_blocked_at else 422
            raise ApiError(
                status_code,
                code_name,
                "Code de demarrage invalide.",
                {"attempts": ride.start_code_attempts, "maximum_attempts": settings.ride_start_code_max_attempts},
            )
        now = datetime.now(UTC)
        elapsed = max(0, int((now - (ride.pre_ride_wait_started_at or now)).total_seconds()))
        billable_seconds = max(0, elapsed - settings.pre_ride_wait_free_seconds)
        ride.pre_ride_wait_seconds = elapsed
        ride.pre_ride_wait_fee = xof(
            Decimal(settings.pre_ride_wait_price_per_minute_xof) * Decimal(billable_seconds) / Decimal(60)
        )
        ride.start_code_used_at = now
        ride.transition(RideStatus.IN_PROGRESS, when=now, metadata={"start_code_verified": True})
        await self._ensure_map_trace_started(ride)
        await self.ride_repo.save(ride)
        await self.ride_repo.record_status_transition(ride.status_history[-1])
        log_event(
            "ride.started", ride_id=ride.id, pre_ride_wait_seconds=elapsed, pre_ride_wait_fee=ride.pre_ride_wait_fee
        )
        return await self._detail_payload(ride, driver=None, viewer_role="driver")

    async def mark_passenger_no_show(
        self,
        ride_id: UUID,
        *,
        actor_user_id: UUID,
        actor_role: str,
    ) -> dict:
        ride = await self.load_ride(ride_id)
        if actor_role != "admin" and not await self._is_assigned_driver(ride, actor_user_id):
            raise ApiError(403, "RIDE_NOT_OWNED_BY_USER", "Seul le chauffeur assigne peut declarer l'absence.")
        if ride.status is not RideStatus.ARRIVED or ride.pre_ride_wait_started_at is None:
            raise ApiError(409, "NO_SHOW_INVALID_RIDE_STATUS", "L'attente pre-course n'est pas active.")
        elapsed = int((datetime.now(UTC) - ride.pre_ride_wait_started_at).total_seconds())
        if elapsed < settings.pre_ride_no_show_seconds:
            raise ApiError(
                409,
                "NO_SHOW_TOO_EARLY",
                "Le delai client absent n'est pas atteint.",
                {"remaining_seconds": settings.pre_ride_no_show_seconds - elapsed},
            )
        ride.pre_ride_wait_seconds = elapsed
        ride.pre_ride_wait_fee = Decimal("0")
        ride.cancellation_reason = "passenger_no_show"
        ride.transition(
            RideStatus.CANCELLED_BY_DRIVER,
            when=datetime.now(UTC),
            metadata={"reason": "passenger_no_show"},
        )
        await self.ride_repo.save(ride)
        await self.ride_repo.record_status_transition(ride.status_history[-1])
        log_event(
            "ride.passenger_no_show",
            level="warning",
            ride_id=ride.id,
            passenger_user_id=ride.passenger_user_id,
            waiting_seconds=elapsed,
        )
        return await self._detail_payload(ride, driver=None, viewer_role="driver")

    async def start_waiting(
        self,
        ride_id: UUID,
        *,
        actor_user_id: UUID,
        actor_role: str,
        speed_kmh: float | None,
    ) -> dict:
        ride = await self.load_ride(ride_id)
        if actor_role != "admin" and not await self._is_assigned_driver(ride, actor_user_id):
            raise ApiError(403, "RIDE_NOT_OWNED_BY_USER", "Seul le chauffeur assigne peut activer l'attente.")
        if ride.status is RideStatus.WAITING:
            return _waiting_payload(ride)
        if ride.status is not RideStatus.IN_PROGRESS:
            raise ApiError(409, "WAITING_INVALID_RIDE_STATUS", "L'attente exige une course en cours.")
        if speed_kmh is None:
            raise ApiError(409, "WAITING_TELEMETRY_REQUIRED", "Une vitesse GPS recente est necessaire.")
        if speed_kmh > settings.waiting_stationary_speed_threshold_kmh:
            raise ApiError(
                409,
                "VEHICLE_NOT_STOPPED",
                "Le vehicule doit etre arrete pour activer l'attente.",
                {"speed_kmh": speed_kmh, "maximum_kmh": settings.waiting_stationary_speed_threshold_kmh},
            )
        now = datetime.now(UTC)
        ride.waiting_started_at = now
        ride.waiting_rate_per_minute = Decimal(settings.waiting_price_per_minute_xof)
        ride.transition(RideStatus.WAITING, when=now, metadata={"reason": "manual"})
        await self._persist_waiting_change(ride)
        log_event("ride.waiting.started", ride_id=ride.id, actor_user_id=actor_user_id, speed_kmh=speed_kmh)
        return _waiting_payload(ride)

    async def stop_waiting(
        self,
        ride_id: UUID,
        *,
        actor_user_id: UUID,
        actor_role: str,
        reason: str = "manual",
    ) -> dict:
        ride = await self.load_ride(ride_id)
        if actor_role != "admin" and not await self._is_assigned_driver(ride, actor_user_id):
            raise ApiError(403, "RIDE_NOT_OWNED_BY_USER", "Seul le chauffeur assigne peut arreter l'attente.")
        return await self._stop_waiting(ride, actor_user_id=actor_user_id, reason=reason)

    async def _stop_waiting(self, ride: Ride, *, actor_user_id: UUID, reason: str) -> dict:
        """Finalize an active wait after the caller has already been authorized."""
        if ride.status is not RideStatus.WAITING or ride.waiting_started_at is None:
            raise ApiError(409, "WAITING_NOT_ACTIVE", "Aucune attente active pour cette course.")
        now = datetime.now(UTC)
        started_at = ride.waiting_started_at
        if started_at.tzinfo is None:
            started_at = started_at.replace(tzinfo=UTC)
        elapsed = max(0, math.ceil((now - started_at).total_seconds()))
        billed_minutes = max(1, math.ceil(elapsed / 60))
        rate = ride.waiting_rate_per_minute or Decimal(settings.waiting_price_per_minute_xof)
        ride.waiting_duration_seconds += elapsed
        ride.waiting_fee = xof(ride.waiting_fee + rate * billed_minutes)
        ride.waiting_started_at = None
        ride.transition(
            RideStatus.IN_PROGRESS,
            when=now,
            metadata={"reason": reason, "duration_seconds": elapsed, "billed_minutes": billed_minutes},
        )
        await self._persist_waiting_change(ride)
        log_event(
            "ride.waiting.stopped",
            ride_id=ride.id,
            actor_user_id=actor_user_id,
            reason=reason,
            duration_seconds=elapsed,
            waiting_fee=ride.waiting_fee,
        )
        return _waiting_payload(ride)

    async def _persist_waiting_change(self, ride: Ride) -> None:
        await self.ride_repo.save(ride)

    async def _require_active_ride_for_driver(
        self, ride_id: UUID, *, actor_user_id: UUID, actor_role: str, action: str
    ) -> Ride:
        ride = await self.load_ride(ride_id)
        if actor_role != "admin" and not await self._is_assigned_driver(ride, actor_user_id):
            raise ApiError(403, "RIDE_NOT_OWNED_BY_USER", f"Seul le chauffeur assigne peut {action}.")
        if ride.status not in {RideStatus.IN_PROGRESS, RideStatus.WAITING}:
            raise ApiError(409, "RIDE_NOT_ACTIVE", "Action possible uniquement pendant la course.")
        return ride

    async def add_stop(
        self,
        ride_id: UUID,
        *,
        actor_user_id: UUID,
        actor_role: str,
        latitude: float,
        longitude: float,
        address: str | None = None,
        note: str | None = None,
    ) -> dict:
        ride = await self._ride_open_to_new_stop(ride_id, actor_user_id=actor_user_id, actor_role=actor_role)
        stop = RideStop(
            id=uuid4(),
            ride_id=ride.id,
            sequence=0,  # assigned atomically by the repository
            latitude=latitude,
            longitude=longitude,
            address=_clean_address(address),
            note=note,
            created_at=datetime.now(UTC),
        )
        stop = await self.ride_repo.add_stop(stop)
        # If DiddiMap cannot answer, the request fails and the stop is not kept.
        previous_fare = ride.estimated_fare
        await self._reprice_with_stops(ride)
        await self.ride_repo.save(ride)
        await self.ride_repo.commit()
        log_event(
            "ride.stop.added", ride_id=ride.id, actor_user_id=actor_user_id, sequence=stop.sequence,
            previous_fare=previous_fare, new_fare=ride.estimated_fare,
        )
        return _stop_payload(stop)

    async def _ride_open_to_new_stop(self, ride_id: UUID, *, actor_user_id: UUID, actor_role: str) -> Ride:
        ride = await self.load_ride(ride_id)
        # The price follows the stops, so only the passenger (who pays) decides (ticket 328).
        if actor_role != "admin" and ride.passenger_user_id != actor_user_id:
            raise ApiError(403, "RIDE_NOT_OWNED_BY_USER", "Seul le passager peut ajouter une escale.")
        if ride.status not in {RideStatus.IN_PROGRESS, RideStatus.WAITING}:
            raise ApiError(409, "RIDE_NOT_ACTIVE", "Action possible uniquement pendant la course.")
        return ride

    async def _ride_open_to_new_destination(self, ride_id: UUID, *, actor_user_id: UUID, actor_role: str) -> Ride:
        ride = await self.load_ride(ride_id)
        if actor_role != "admin" and ride.passenger_user_id != actor_user_id:
            raise ApiError(403, "RIDE_NOT_OWNED_BY_USER", "Seul le passager peut changer la destination.")
        if ride.status not in _DESTINATION_CHANGE_STATUSES:
            raise ApiError(
                409, "RIDE_NOT_ACTIVE", "La destination ne peut plus etre changee.",
                {"ride_status": ride.status.value},
            )
        return ride

    async def preview_stop_price(
        self, ride_id: UUID, *, actor_user_id: UUID, actor_role: str, latitude: float, longitude: float,
    ) -> dict:
        """The price if this stop were added, before the passenger confirms. Saves nothing."""
        ride = await self._ride_open_to_new_stop(ride_id, actor_user_id=actor_user_id, actor_role=actor_role)
        stop = RideStop(
            id=uuid4(), ride_id=ride.id, sequence=0, latitude=latitude, longitude=longitude,
            created_at=datetime.now(UTC),
        )
        estimate = await self._route_estimate(ride, extra_stop=stop)
        return _price_preview(ride, estimate)

    async def preview_destination_price(
        self, ride_id: UUID, *, actor_user_id: UUID, actor_role: str, dropoff: GeoPoint,
    ) -> dict:
        """The price if the destination moved there, before the passenger confirms. Saves nothing."""
        ride = await self._ride_open_to_new_destination(
            ride_id, actor_user_id=actor_user_id, actor_role=actor_role,
        )
        estimate = await self._route_estimate(ride, dropoff=dropoff)
        return _price_preview(ride, estimate)

    async def add_supplement(
        self,
        ride_id: UUID,
        *,
        actor_user_id: UUID,
        actor_role: str,
        supplement_type: str,
        amount: Decimal | None,
        custom_label: str | None = None,
    ) -> dict:
        ride = await self._require_active_ride_for_driver(
            ride_id,
            actor_user_id=actor_user_id,
            actor_role=actor_role,
            action="ajouter un supplement",
        )
        supplement_type = supplement_type.strip().lower()
        amount = xof(_supplement_amount(supplement_type, amount, toll_amount=self.toll_fixed_amount))
        if supplement_type == "other":
            custom_label = (custom_label or "").strip()
            if not custom_label:
                raise ApiError(
                    422,
                    "SUPPLEMENT_LABEL_REQUIRED",
                    "Un libelle est requis pour un autre frais.",
                    {"field": "custom_label"},
                )
        else:
            custom_label = None
        supplement = RideSupplement(
            id=uuid4(),
            ride_id=ride.id,
            amount=amount,
            reason=supplement_type,
            custom_label=custom_label,
            source="catalog",
            status="pending",
            created_by_user_id=actor_user_id,
            created_at=datetime.now(UTC),
        )
        await self.ride_repo.add_supplement(supplement)
        log_event(
            "ride.supplement.proposed",
            ride_id=ride.id,
            actor_user_id=actor_user_id,
            amount=str(amount),
            supplement_type=supplement_type,
        )
        return _supplement_payload(supplement)

    async def _reprice_with_stops(self, ride: Ride, dropoff: GeoPoint | None = None) -> None:
        """Route and estimated fare again (tickets 328, 334), written on the ride."""
        estimate = await self._route_estimate(ride, dropoff=dropoff)
        ride.estimated_fare = Decimal(estimate["estimated_fare"])
        ride.distance_km = Decimal(str(estimate["distance_km"]))
        ride.duration_seconds = int(estimate["duration_seconds"])
        ride.base_fare = Decimal(estimate["base_fare"])
        ride.distance_fare = Decimal(estimate["distance_fare"])
        ride.duration_fare = Decimal(estimate["duration_fare"])
        ride.surge_multiplier = Decimal(str(estimate["surge_multiplier"]))
        await self._refresh_driver_share(ride)

    async def _route_estimate(
        self, ride: Ride, *, dropoff: GeoPoint | None = None, extra_stop: RideStop | None = None,
    ) -> dict:
        """The estimate of the route as it stands, plus an extra stop not saved yet (price preview).

        Before the trip starts: pickup, the stops in order, the destination. During the trip: what was
        already driven (distance from the GPS trace, time without the paid waiting) plus what remains,
        from the last known position through the stops not yet reached to the destination. DiddiMap
        answers one leg at a time, so the legs are added up. Without a GPS trace the whole route is
        priced from the pickup. A Rewards discount keeps its amount (ticket 086). Saves nothing.
        """
        stops = await self.ride_repo.list_stops(ride.id)
        if extra_stop is not None:
            stops = [*stops, extra_stop]
        origin_point = ride.pickup_location
        distance_km, duration_seconds = Decimal("0"), 0  # the part already driven
        if ride.status in {RideStatus.IN_PROGRESS, RideStatus.WAITING} and ride.started_at is not None:
            trace = [
                point for point in await self.ride_repo.list_route_points(ride.id)
                if point.recorded_at >= ride.started_at
            ]
            if trace:
                distance_km = sum(
                    (
                        Decimal(str(_distance_meters(previous.location, current.location) / 1000))
                        for previous, current in zip(trace, trace[1:], strict=False)
                    ),
                    Decimal("0"),
                )
                elapsed = int((datetime.now(UTC) - ride.started_at).total_seconds())
                duration_seconds = max(0, elapsed - ride.waiting_duration_seconds)  # waiting is billed apart
                origin_point = trace[-1].location
                stops = [stop for stop in stops if not _stop_reached(stop, trace)]
        points = [origin_point, *(GeoPoint(lat=s.latitude, lng=s.longitude) for s in stops)]
        points.append(dropoff or ride.dropoff_location)
        # Ticket 408: the traffic ratio is computed on the whole trip, so the normal times are added up too.
        normal_seconds, traffic_status = duration_seconds, "not_requested"
        for origin, destination in zip(points, points[1:], strict=False):
            leg = await self.routing.estimate(origin=origin, destination=destination, profile="palh_vtc")
            distance_km += _coerce_decimal(leg.distance_km)
            duration_seconds += int(leg.duration_seconds)
            leg_normal = getattr(leg, "normal_duration_seconds", None)
            normal_seconds += int(leg_normal) if leg_normal else int(leg.duration_seconds)
            if getattr(leg, "traffic_status", "not_requested") == "ok":
                traffic_status = "ok"
        return await self._price_route(
            distance_km, duration_seconds, ride.vehicle_category, ride.comfort_level,
            normal_duration_seconds=normal_seconds, traffic_status=traffic_status,
        )

    async def live_update_target(self, ride_id: UUID) -> tuple[list[UUID], dict]:
        """Who a live ride event goes to, and the route figures it carries. No money (ticket 328).

        The recipients come from the ride row, never from the caller: its passenger and its driver.
        """
        ride = await self.load_ride(ride_id)
        users = [ride.passenger_user_id]
        driver_user_id = await self.ride_repo.driver_user_id(ride.driver_id) if ride.driver_id else None
        if driver_user_id is not None:
            users.append(driver_user_id)
        figures = {
            "distance_km": float(ride.distance_km) if ride.distance_km is not None else None,
            "duration_seconds": ride.duration_seconds,
        }
        return users, figures

    async def _commission_free_supplements_total(self, ride: Ride) -> Decimal:
        items = await self.ride_repo.list_supplements(ride.id)
        return sum(
            (s.amount for s in items if s.status == "accepted" and s.reason in _COMMISSION_FREE_SUPPLEMENTS),
            Decimal("0"),
        )

    async def _refresh_driver_share(self, ride: Ride) -> None:
        """Commission and driver share of the fare as it stands now, same rule as at the end of the ride.

        The fare itself (`final_fare`) is only set when the ride ends, so it is not touched here.
        """
        gross = (ride.final_fare or ride.estimated_fare or Decimal("0")) + (
            ride.pre_ride_wait_fee + ride.waiting_fee + ride.supplements_total
        )
        free = await self._commission_free_supplements_total(ride)
        ride.platform_commission = _commission(gross, ride.commission_rate, free)
        ride.driver_payout_estimate = xof(gross) - ride.platform_commission

    async def change_destination(
        self,
        ride_id: UUID,
        *,
        actor_user_id: UUID,
        actor_role: str,
        dropoff: GeoPoint,
        dropoff_address: str | None,
    ) -> dict:
        """The passenger moves the destination; the price is estimated again from the pickup (ticket 316)."""
        ride = await self._ride_open_to_new_destination(
            ride_id, actor_user_id=actor_user_id, actor_role=actor_role,
        )
        previous_fare = ride.estimated_fare
        await self._reprice_with_stops(ride, dropoff)
        ride.dropoff_location = dropoff
        ride.dropoff_address = _clean_address(dropoff_address)
        await self.ride_repo.save(ride)
        # No position in the log: it is the customer's destination.
        log_event(
            "ride.destination.changed", ride_id=ride.id, actor_user_id=actor_user_id,
            ride_status=ride.status.value, previous_fare=previous_fare, new_fare=ride.estimated_fare,
        )
        return await self._detail_payload(
            ride,
            driver=await self._driver_payload(ride),
            viewer_role="admin" if actor_role == "admin" else "passenger",
        )

    async def list_supplements(self, ride_id: UUID, *, actor_user_id: UUID, actor_role: str) -> dict:
        ride = await self.load_ride(ride_id)
        is_participant = ride.passenger_user_id == actor_user_id or await self._is_assigned_driver(
            ride,
            actor_user_id,
        )
        if actor_role != "admin" and not is_participant:
            raise ApiError(403, "RIDE_NOT_OWNED_BY_USER", "Acces reserve aux participants de la course.")
        items = await self.ride_repo.list_supplements(ride.id)
        return {
            "items": [_supplement_payload(s) for s in items],
            "supplements_total": xof_int(ride.supplements_total),
        }

    async def decide_supplement(
        self,
        ride_id: UUID,
        supplement_id: UUID,
        *,
        actor_user_id: UUID,
        actor_role: str,
        decision: str,
    ) -> dict:
        ride = await self.load_ride(ride_id)
        if actor_role != "admin" and ride.passenger_user_id != actor_user_id:
            raise ApiError(403, "RIDE_NOT_OWNED_BY_USER", "Seul le passager peut valider ce supplement.")
        if ride.status not in {RideStatus.IN_PROGRESS, RideStatus.WAITING}:
            raise ApiError(409, "RIDE_NOT_ACTIVE", "Le supplement doit etre traite pendant la course.")
        supplement = await self.ride_repo.find_supplement_for_update(ride.id, supplement_id)
        if supplement is None:
            raise ApiError(404, "SUPPLEMENT_NOT_FOUND", "Supplement introuvable pour cette course.")
        if supplement.status == decision:
            return _supplement_payload(supplement)
        if supplement.status != "pending":
            raise ApiError(
                409,
                "SUPPLEMENT_ALREADY_DECIDED",
                "Le supplement a deja ete accepte ou conteste.",
                {"status": supplement.status},
            )
        supplement.status = decision
        supplement.decided_by_user_id = actor_user_id
        supplement.decided_at = datetime.now(UTC)
        await self.ride_repo.save_supplement(supplement)
        ride.supplements_total = xof(await self.ride_repo.accepted_supplements_total(ride.id))
        await self._refresh_driver_share(ride)
        await self.ride_repo.save(ride)
        log_event(
            "ride.supplement.decided",
            ride_id=ride.id,
            supplement_id=supplement.id,
            actor_user_id=actor_user_id,
            decision=decision,
            supplements_total=str(ride.supplements_total),
        )
        return _supplement_payload(supplement)

    async def cancel(self, ride_id: UUID, reason: str, *, actor_user_id: UUID, actor_role: str) -> dict:
        if reason not in VALID_CANCEL_REASONS:
            raise ApiError(422, "INVALID_CANCEL_REASON", "Motif d'annulation invalide.")
        ride = await self.load_ride(ride_id)
        is_admin = actor_role == "admin"
        is_passenger = ride.passenger_user_id == actor_user_id
        is_driver = await self._is_assigned_driver(ride, actor_user_id)
        if not is_admin and not is_passenger and not is_driver:
            raise ApiError(403, "RIDE_NOT_OWNED_BY_USER", "Cette course ne vous appartient pas.")
        if ride.status == RideStatus.COMPLETED:
            raise ApiError(409, "RIDE_ALREADY_COMPLETED", "La course est deja terminee.")
        if ride.status in {RideStatus.CANCELLED_BY_PASSENGER, RideStatus.CANCELLED_BY_DRIVER}:
            raise ApiError(409, "RIDE_ALREADY_CANCELLED", "La course est deja annulee.")
        if ride.status == RideStatus.NO_DRIVER_FOUND:
            raise ApiError(409, "RIDE_NOT_CANCELLABLE", "Cette course n'a pas trouve de chauffeur.")
        if ride.status is RideStatus.WAITING:
            await self._stop_waiting(ride, actor_user_id=actor_user_id, reason="ride_cancelled")
        new_status = (
            RideStatus.CANCELLED_BY_DRIVER
            if reason == CancelReason.DRIVER_UNAVAILABLE.value or (is_driver and not is_admin)
            else RideStatus.CANCELLED_BY_PASSENGER
        )
        ride.transition(new_status, metadata={"reason": reason})
        ride.cancellation_reason = reason
        await self.ride_repo.save(ride)
        await self._release_rewards_if_needed(ride, reason=reason)
        await self._record_priority_outcome(ride)
        log_event(
            "ride.cancelled",
            ride_id=ride.id,
            actor_user_id=actor_user_id,
            actor_role=actor_role,
            reason=reason,
            status=ride.status.value,
        )
        return {"id": str(ride.id), "status": ride.status.value, "cancelled_at": iso_utc(ride.cancelled_at)}

    async def _release_rewards_if_needed(self, ride: Ride, *, reason: str) -> None:
        if (
            self.diddirewards is None
            or ride.rewards_reservation_id is None
            or ride.rewards_status in {"confirmed", "corrected", "released"}
        ):
            return
        try:
            await self.diddirewards.release(
                reservation_id=ride.rewards_reservation_id,
                ride_id=ride.id,
                reason=reason,
                idempotency_key=f"diddigo:ride:{ride.id}:rewards-release:v1",
                request_id=str(ride.id),
            )
        except Exception:
            ride.rewards_status = "release_deferred"
            await self.ride_repo.save(ride)
            logger.exception("rewards release deferred ride_id=%s", ride.id)
            log_event("rewards.release.deferred", level="error", ride_id=ride.id, reason=reason)
            return
        ride.rewards_status = "released"
        await self.ride_repo.save(ride)
        log_event("rewards.release.completed", ride_id=ride.id, reason=reason)

    async def rate(
        self,
        ride_id: UUID,
        rating: int,
        comment: str | None,
        *,
        actor_user_id: UUID,
        actor_role: str,
    ) -> dict:
        ride = await self.load_ride(ride_id)
        rater_role = await self._rating_role_for_actor(ride, actor_user_id, actor_role)
        if rater_role is None:
            raise ApiError(403, "RIDE_NOT_OWNED_BY_USER", "Cette course ne vous appartient pas.")
        if ride.status is not RideStatus.COMPLETED:
            raise ApiError(409, "RIDE_NOT_COMPLETED", "La notation est disponible apres la fin de la course.")
        if await self.ride_repo.has_rated(ride_id, rater_role):
            raise ApiError(409, "RATING_ALREADY_SUBMITTED", "La notation a deja ete envoyee pour ce role.")
        if not 1 <= rating <= 5:
            raise ApiError(422, "RATING_OUT_OF_RANGE", "La note doit etre comprise entre 1 et 5.")
        rating_entity = RideRating(
            id=Ride.new_id(),
            ride_id=ride_id,
            rater_role=rater_role,
            rating=rating,
            comment=comment,
        )
        await self.ride_repo.save_rating(rating_entity)
        if rater_role == "passenger" and ride.driver_id is not None and self.driver_repo is not None:
            profile = await self.driver_repo.find_by_id(ride.driver_id)
            if profile is not None:
                summary = await self.ride_repo.driver_rating_summary(ride.driver_id)
                profile.rating_count = int(summary["rating_count"])
                profile.rating_avg = summary["rating_avg"]
                await self.driver_repo.save(profile)
        return {"id": str(rating_entity.id), "ride_id": str(ride_id), "rating": rating, "rater_role": rater_role}

    async def add_location_samples(
        self,
        ride_id: UUID,
        samples: list[dict],
        *,
        actor_user_id: UUID,
        batch_id: UUID,
    ) -> dict:
        ride = await self.load_ride(ride_id)
        if not await self._is_assigned_driver(ride, actor_user_id):
            raise ApiError(403, "RIDE_NOT_OWNED_BY_USER", "Seul le chauffeur assigne peut envoyer ces traces.")
        now = datetime.now(UTC)
        points = [
            RideRoutePoint(
                ride_id=ride_id,
                location=GeoPoint(lat=float(sample["lat"]), lng=float(sample["lng"])),
                recorded_at=sample.get("recorded_at") or now,
                heading=sample.get("heading"),
                speed_kmh=Decimal(str(sample["speed_kmh"])) if sample.get("speed_kmh") is not None else None,
                accuracy_m=Decimal(str(sample["accuracy_m"])) if sample.get("accuracy_m") is not None else None,
                source=sample.get("source", "driver"),
            )
            for sample in samples
        ]
        payload_hash = hashlib.sha256(
            json.dumps(samples, sort_keys=True, separators=(",", ":"), default=_json_default).encode("utf-8")
        ).hexdigest()
        accepted_samples, replayed, conflict = await self.ride_repo.save_route_point_batch(
            batch_id=batch_id,
            actor_user_id=actor_user_id,
            payload_hash=payload_hash,
            points=points,
        )
        if conflict:
            raise ApiError(
                409,
                "GPS_BATCH_IDEMPOTENCY_CONFLICT",
                "Ce batch_id a deja ete utilise avec un lot GPS different.",
                {"batch_id": str(batch_id)},
            )
        log_event(
            "ride.location_samples.saved",
            ride_id=ride_id,
            actor_user_id=actor_user_id,
            batch_id=batch_id,
            samples_count=accepted_samples,
            replayed=replayed,
        )
        return {
            "ride_id": str(ride_id),
            "batch_id": str(batch_id),
            "accepted_samples": accepted_samples,
            "replayed": replayed,
        }

    async def create_share_link(self, ride_id: UUID, *, actor_user_id: UUID, actor_role: str) -> dict:
        ride = await self.load_ride(ride_id)
        is_participant = ride.passenger_user_id == actor_user_id or await self._is_assigned_driver(ride, actor_user_id)
        if not is_participant and actor_role != "admin":
            raise ApiError(403, "RIDE_NOT_OWNED_BY_USER", "Cette course ne vous appartient pas.")
        if not ride.share_token:
            ride.share_token = secrets.token_urlsafe(_SHARE_TOKEN_BYTES)
        ride.share_expires_at = datetime.now(UTC) + timedelta(hours=_SHARE_TTL_HOURS)
        await self.ride_repo.save(ride)
        log_event("ride.share_link.created", ride_id=ride.id, actor_user_id=actor_user_id, actor_role=actor_role)
        return {
            "ride_id": str(ride.id),
            "share_token": ride.share_token,
            "expires_at": iso_utc(ride.share_expires_at),
            "public_path": f"/v1/rides/shared/{ride.share_token}",
        }

    async def get_shared_ride(self, token: str) -> dict:
        ride = await self.ride_repo.find_by_share_token(token)
        if ride is None or ride.share_expires_at is None or ride.share_expires_at < datetime.now(UTC):
            raise ApiError(404, "SHARE_LINK_NOT_FOUND", "Lien de partage introuvable ou expire.")
        latest = await self.ride_repo.latest_route_point(ride.id)
        position = latest.location if latest else None
        return {
            "ride_id": str(ride.id),
            "status": ride.status.value,
            "driver_location": {"lat": position.lat, "lng": position.lng} if position else None,
            "last_location_at": iso_utc(latest.recorded_at) if latest else None,
            "pickup": _point_payload(ride.pickup_location, ride.pickup_address),
            "dropoff": _point_payload(ride.dropoff_location, ride.dropoff_address),
        }

    async def request_emergency(
        self,
        ride_id: UUID,
        *,
        actor_user_id: UUID,
        actor_role: str,
        note: str | None,
    ) -> dict:
        ride = await self.load_ride(ride_id)
        is_participant = ride.passenger_user_id == actor_user_id or await self._is_assigned_driver(ride, actor_user_id)
        if not is_participant and actor_role != "admin":
            raise ApiError(403, "RIDE_NOT_OWNED_BY_USER", "Cette course ne vous appartient pas.")
        latest = await self.ride_repo.latest_emergency_event(ride.id)
        now = datetime.now(UTC)
        if latest is not None:
            elapsed = (now - latest.requested_at).total_seconds()
            if elapsed < settings.ride_emergency_rate_limit_seconds:
                raise ApiError(
                    429,
                    "EMERGENCY_RATE_LIMITED",
                    "Une alerte vient deja d'etre envoyee.",
                    {"retry_after_seconds": math.ceil(settings.ride_emergency_rate_limit_seconds - elapsed)},
                )
        if ride.emergency_requested_at is None:
            ride.emergency_requested_at = now
        ride.emergency_status = "open"
        if ride.emergency_note is None:
            ride.emergency_note = note
        await self.ride_repo.save(ride)
        logger.warning("ride_emergency ride_id=%s actor_user_id=%s actor_role=%s", ride_id, actor_user_id, actor_role)
        log_event(
            "ride.emergency.requested",
            level="warning",
            ride_id=ride_id,
            actor_user_id=actor_user_id,
            actor_role=actor_role,
        )
        notification_results: list[dict] = []
        if self.emergency_notifications is not None:
            contact = (
                await self.emergency_contact_repo.find_by_user_id(actor_user_id)
                if self.emergency_contact_repo is not None
                else None
            )
            include_contact = not (
                settings.ride_emergency_contact_notify_once and latest is not None and latest.contact_notified
            )
            notification_results = await self.emergency_notifications.notify(
                ride=ride,
                actor_user_id=actor_user_id,
                actor_role=actor_role,
                contact=contact,
                note=note,
                include_contact=include_contact,
            )
        contact_notified = (latest.contact_notified if latest is not None else False) or any(
            item.get("target") == "emergency_contact" and item.get("status") == "sent" for item in notification_results
        )
        event = RideEmergencyEvent(
            id=RideEmergencyEvent.new_id(),
            ride_id=ride.id,
            actor_user_id=actor_user_id,
            actor_role=actor_role,
            requested_at=now,
            note=note,
            sequence=(latest.sequence + 1) if latest is not None else 1,
            contact_notified=contact_notified,
            notification_results=notification_results,
        )
        await self.ride_repo.save_emergency_event(event)
        # Ticket 481: say plainly whether the support was reached by at least one automatic channel.
        support_notified = _support_was_notified(notification_results)
        return {
            "ride_id": str(ride.id),
            "status": "open",
            "requested_at": iso_utc(ride.emergency_requested_at),
            "support_notified": support_notified,
            "notifications": notification_results,
            "event_id": str(event.id),
            "sequence": event.sequence,
        }

    async def _driver_profile_id_for_user(self, user_id: UUID) -> UUID | None:
        if self.driver_repo is None:
            return None
        profile = await self.driver_repo.find_by_user_id(user_id)
        return profile.id if profile is not None else None

    async def _is_assigned_driver(self, ride: Ride, user_id: UUID) -> bool:
        if ride.driver_id is None:
            return False
        return ride.driver_id == await self._driver_profile_id_for_user(user_id)

    async def _rating_role_for_actor(self, ride: Ride, user_id: UUID, token_role: str) -> str | None:
        if ride.passenger_user_id == user_id:
            return "passenger"
        if token_role == "admin":
            return None
        if await self._is_assigned_driver(ride, user_id):
            return "driver"
        return None

    async def _apply_actual_pricing_if_possible(self, ride: Ride) -> None:
        points = await self.ride_repo.list_route_points(ride.id)
        if not points:
            ride.trace_analysis_status = "no_samples"
            ride.trace_analysis_error_code = None
            logger.info("ride_actual_pricing_skipped ride_id=%s reason=no_route_samples", ride.id)
            return

        await self._ensure_map_trace_started(ride)
        if ride.map_trace_id is None:
            logger.error("ride_actual_pricing_failed ride_id=%s reason=missing_map_trace_id", ride.id)
            raise ApiError(502, "DIDDIMAP_INVALID_RESPONSE", "Trace DiddiMap absente.")

        traces = self.trace_provider or self.routing
        await traces.append_trace_positions(ride.map_trace_id, points)  # type: ignore[attr-defined]
        await traces.finish_trace(ride.map_trace_id, finished_at=datetime.now(UTC))  # type: ignore[attr-defined]
        analysis = await traces.analyze_trace(ride.map_trace_id)  # type: ignore[attr-defined]
        ride.trace_recommendation = analysis.recommendation
        ride.trace_quality_label = analysis.quality_label
        ride.trace_quality_score = analysis.quality_score
        ride.trace_points_count = analysis.points_count
        ride.trace_usable_points_count = analysis.usable_points_count

        if not analysis.usable_for_scoring:
            ride.trace_analysis_status = "ignored"
            ride.trace_analysis_error_code = None
            logger.warning(
                "ride_actual_pricing_skipped ride_id=%s map_trace_id=%s reason=diddimap_trace_not_usable "
                "recommendation=%s quality_label=%s points_count=%s usable_points_count=%s",
                ride.id,
                ride.map_trace_id,
                analysis.recommendation,
                analysis.quality_label,
                analysis.points_count,
                analysis.usable_points_count,
            )
            log_event(
                "ride.actual_pricing.skipped",
                level="warning",
                ride_id=ride.id,
                map_trace_id=ride.map_trace_id,
                reason="diddimap_trace_not_usable",
                recommendation=analysis.recommendation,
                quality_label=analysis.quality_label,
                quality_score=analysis.quality_score,
                points_count=analysis.points_count,
                usable_points_count=analysis.usable_points_count,
                final_fare=ride.final_fare or ride.estimated_fare,
            )
            return

        if analysis.actual_distance_km is None or analysis.actual_duration_seconds is None:
            raise ApiError(502, "DIDDIMAP_INVALID_RESPONSE", "Metriques DiddiMap absentes.")
        actual_distance_km = Decimal(str(analysis.actual_distance_km))
        actual_duration_seconds = int(analysis.actual_duration_seconds)
        pricing = self._breakdown_for_ride(ride, actual_distance_km, actual_duration_seconds)
        locked_fare = ride.final_fare or ride.estimated_fare
        ride.actual_distance_km = actual_distance_km
        ride.actual_duration_seconds = actual_duration_seconds
        ride.actual_pricing_fare = pricing["total_fare"]
        ride.pricing_delta = pricing["total_fare"] - locked_fare if locked_fare is not None else None
        ride.trace_analysis_status = "applied"
        ride.trace_analysis_error_code = None
        if locked_fare is not None:
            ride.final_fare = xof(locked_fare)
        logger.info(
            "ride_actual_pricing_applied ride_id=%s map_trace_id=%s actual_distance_km=%s "
            "actual_duration_seconds=%s final_fare=%s actual_pricing_fare=%s pricing_delta=%s",
            ride.id,
            ride.map_trace_id,
            ride.actual_distance_km,
            ride.actual_duration_seconds,
            ride.final_fare,
            ride.actual_pricing_fare,
            ride.pricing_delta,
        )
        log_event(
            "ride.actual_pricing.applied",
            ride_id=ride.id,
            map_trace_id=ride.map_trace_id,
            actual_distance_km=ride.actual_distance_km,
            actual_duration_seconds=ride.actual_duration_seconds,
            final_fare=ride.final_fare,
            actual_pricing_fare=ride.actual_pricing_fare,
            pricing_delta=ride.pricing_delta,
        )

    async def _ensure_map_trace_started(self, ride: Ride) -> None:
        if ride.map_trace_id:
            return
        if ride.pickup_location is None or ride.dropoff_location is None:
            logger.error("ride_map_trace_failed ride_id=%s reason=missing_pickup_or_dropoff", ride.id)
            raise ApiError(502, "DIDDIMAP_INVALID_RESPONSE", "Coordonnees course incompletes.")
        traces = self.trace_provider or self.routing
        ride.map_trace_id = await traces.start_trace(  # type: ignore[attr-defined]
            start=ride.pickup_location,
            end=ride.dropoff_location,
            planned_distance_km=ride.distance_km,
            planned_duration_seconds=ride.duration_seconds,
            profile="palh_vtc",
            source_ride_id=str(ride.id),
        )
        logger.info("ride_map_trace_started ride_id=%s map_trace_id=%s", ride.id, ride.map_trace_id)
        log_event("ride.map_trace.started", ride_id=ride.id, map_trace_id=ride.map_trace_id)


def ride_creation_payload(ride: Ride) -> dict:
    return {
        "ride_id": str(ride.id),
        "status": ride.status.value,
        "estimated_fare": xof_int(ride.estimated_fare) if ride.estimated_fare is not None else None,
        "currency": ride.currency,
        "payment_method": ride.payment_method.value,
        "requested_at": iso_utc(ride.requested_at),
    }


def _ride_summary_payload(ride: Ride) -> dict:
    return {
        "id": str(ride.id),
        "status": ride.status.value,
        "completion_reason": ride.completion_reason,
        "final_fare": xof_int(ride.final_fare) if ride.final_fare is not None else None,
        "requested_at": iso_utc(ride.requested_at),
        "completed_at": iso_utc(ride.completed_at),
        "cancelled_at": iso_utc(ride.cancelled_at),
        "pickup_address": _clean_address(ride.pickup_address),
        "dropoff_address": _clean_address(ride.dropoff_address),
        "pickup": _point_payload(ride.pickup_location, ride.pickup_address),
        "currency": ride.currency,
        "planned_distance_km": float(ride.distance_km) if ride.distance_km is not None else None,
        "actual_distance_km": float(ride.actual_distance_km) if ride.actual_distance_km is not None else None,
        "trace_analysis_status": ride.trace_analysis_status,
        "dropoff": _point_payload(ride.dropoff_location, ride.dropoff_address),
    }


def _paginated_rides(rides: list[Ride], total: int, *, page: int, page_size: int) -> dict:
    total_pages = max(1, (total + page_size - 1) // page_size)
    return {
        "data": [_ride_summary_payload(r) for r in rides],
        "pagination": {"page": page, "page_size": page_size, "total_items": total, "total_pages": total_pages},
    }


def _normalise_actor_role(role: str) -> str:
    return "passenger" if role in {"user", "passenger"} else role


def _json_default(value: object) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _early_stop_measured(ride: Ride) -> bool:
    return ride.completion_reason == "early_stop" and ride.actual_distance_km is not None


def _shown_distance_km(ride: Ride) -> float | None:
    """After an early stop the distance driven is shown, not the planned one (ticket 455)."""
    value = ride.actual_distance_km if _early_stop_measured(ride) else ride.distance_km
    return float(value) if value is not None else None


def _shown_duration_seconds(ride: Ride) -> int | None:
    if _early_stop_measured(ride) and ride.actual_duration_seconds is not None:
        return ride.actual_duration_seconds
    return ride.duration_seconds


# A ride the driver is working on: from the moment a driver is assigned until the trip ends.
_LIVE_RIDE_STATUSES = frozenset({
    RideStatus.MATCHED, RideStatus.DRIVER_EN_ROUTE, RideStatus.ARRIVED, RideStatus.IN_PROGRESS, RideStatus.WAITING,
})


def _price_preview(ride: Ride, estimate: dict) -> dict:
    """What a stop or a new destination would cost, next to the price now (nothing saved)."""
    current = xof_int(ride.estimated_fare) if ride.estimated_fare is not None else None
    new = int(estimate["estimated_fare"])
    return {
        "ride_id": str(ride.id),
        "current_fare": current,
        "new_fare": new,
        "difference": new - current if current is not None else None,
        "currency": ride.currency,
        "surge_amount": int(estimate["surge_amount"]),
        "distance_km": estimate["distance_km"],
        "duration_seconds": estimate["duration_seconds"],
    }


def _ride_surge_amount(ride: Ride, minimum_fare: Decimal | None) -> int:
    """The share of the trip price due to the surge, for the receipt line. Same rule as the quote
    (`_pricing_response`): nothing when the multiplier is 1 or when the minimum fare decided the price."""
    fare = ride.estimated_fare
    if fare is None or ride.surge_multiplier <= 1:
        return 0
    if minimum_fare is not None and fare <= minimum_fare:
        return 0
    return xof_int(fare - xof(fare / ride.surge_multiplier))


def _support_was_notified(notification_results: list[dict]) -> bool:
    """Ticket 481: the support was reached by at least one automatic channel."""
    return any(item.get("target") == "support" and item.get("status") == "sent" for item in notification_results)


def _ride_detail_payload(ride: Ride, driver: dict | None, *, viewer_role: str) -> dict:
    money_visible = _money_visible(ride, viewer_role)
    analytics_visible = viewer_role == "admin"
    gross_amount = ride.final_fare or ride.estimated_fare
    discount_amount = xof_int(ride.rewards_discount_amount or 0) if money_visible else 0
    client_payable_amount = max(xof_int(gross_amount or 0) - discount_amount, 0) if money_visible else None
    return {
        "id": str(ride.id),
        "status": ride.status.value,
        "completion_reason": ride.completion_reason,
        "passenger": {"id": str(ride.passenger_user_id), "full_name": None, "phone": None},  # filled by _detail_payload
        "driver": driver,
        "pickup": _point_payload(ride.pickup_location, ride.pickup_address),
        "dropoff": _point_payload(ride.dropoff_location, ride.dropoff_address),
        "vehicle_category": ride.vehicle_category.value,
        "comfort_level": ride.comfort_level.value,
        "estimated_fare": xof_int(ride.estimated_fare) if money_visible and ride.estimated_fare is not None else None,
        "final_fare": xof_int(ride.final_fare) if money_visible and ride.final_fare is not None else None,
        "rewards": {
            "campaign_id": ride.rewards_campaign_id,
            "discount_amount_minor": discount_amount,
            "client_payable_amount": client_payable_amount,
            "status": ride.rewards_status,
            # The customer's offer is not shown to the driver.
            "offer": ride.rewards_offer if viewer_role in {"admin", "passenger"} else None,
        },
        "currency": ride.currency,
        "distance_km": _shown_distance_km(ride),
        "duration_seconds": _shown_duration_seconds(ride),
        "pricing": {
            "base_fare": xof_int(ride.base_fare) if money_visible and ride.base_fare is not None else None,
            "distance_fare": xof_int(ride.distance_fare) if money_visible and ride.distance_fare is not None else None,
            "duration_fare": xof_int(ride.duration_fare) if money_visible and ride.duration_fare is not None else None,
            "surge_multiplier": float(ride.surge_multiplier),
            "surge_amount": None,  # filled by _detail_payload (needs the minimum fare of the policy)
            "surge_cap": float(ride.surge_cap),
            "commission_rate": float(ride.commission_rate),
            "comfort_multiplier": float(_comfort_multiplier(ride.comfort_level)),
            "platform_commission": xof_int(ride.platform_commission)
            if money_visible and ride.platform_commission is not None
            else None,
            "driver_payout_estimate": xof_int(ride.driver_payout_estimate)
            if money_visible and ride.driver_payout_estimate is not None
            else None,
            "actual_distance_km": float(ride.actual_distance_km) if ride.actual_distance_km is not None else None,
            "actual_duration_seconds": ride.actual_duration_seconds,
            "actual_pricing_fare": xof_int(ride.actual_pricing_fare)
            if analytics_visible and ride.actual_pricing_fare is not None
            else None,
            "pricing_delta": int(ride.pricing_delta) if analytics_visible and ride.pricing_delta is not None else None,
            "waiting_fee": xof_int(ride.waiting_fee) if money_visible else None,
            "waiting_rate_per_minute": int(ride.waiting_rate_per_minute)
            if money_visible and ride.waiting_rate_per_minute is not None
            else None,
        },
        "trace_analysis": {
            "status": ride.trace_analysis_status
            or ("legacy_not_analyzed" if ride.status is RideStatus.COMPLETED else "pending"),
            "error_code": ride.trace_analysis_error_code if analytics_visible else None,
            "recommendation": ride.trace_recommendation,
            "quality_label": ride.trace_quality_label,
            "quality_score": float(ride.trace_quality_score) if ride.trace_quality_score is not None else None,
            "points_count": ride.trace_points_count,
            "usable_points_count": ride.trace_usable_points_count,
        },
        "waiting": {
            "active": ride.status is RideStatus.WAITING,
            "started_at": iso_utc(ride.waiting_started_at),
            "duration_seconds": ride.waiting_duration_seconds,
            "fee": xof_int(ride.waiting_fee) if money_visible else None,
            "rate_per_minute": int(ride.waiting_rate_per_minute)
            if money_visible and ride.waiting_rate_per_minute is not None
            else None,
        },
        "payment": {
            "method": ride.payment_method.value,
            "transaction_id": str(ride.payment_transaction_id) if ride.payment_transaction_id else None,
            "ready": ride.status is RideStatus.COMPLETED and ride.final_fare is not None and ride.final_fare > 0,
        },
        "quote_id": str(ride.quote_id) if ride.quote_id else None,
        "early_stop": {
            "requested_at": iso_utc(ride.early_stop_requested_at),
            "expires_at": iso_utc(ride.early_stop_expires_at),
            "confirmed_at": iso_utc(ride.early_stop_confirmed_at),
        },
        "arrival": {
            "arrived_at": iso_utc(ride.arrived_at),
            "waiting_started_at": iso_utc(ride.pre_ride_wait_started_at),
            "waiting_seconds": ride.pre_ride_wait_seconds,
            "waiting_fee": xof_int(ride.pre_ride_wait_fee) if money_visible else None,
            "free_seconds": settings.pre_ride_wait_free_seconds,
            "price_per_minute_xof": settings.pre_ride_wait_price_per_minute_xof,
            "no_show_after_seconds": settings.pre_ride_no_show_seconds,
        },
        "start_authorization": {
            "code": _ride_start_code(ride.id)
            if viewer_role == "passenger" and ride.start_code_hash and ride.start_code_used_at is None
            else None,
            "qr_payload": f"diddigo://rides/{ride.id}/start?code={_ride_start_code(ride.id)}"
            if viewer_role == "passenger" and ride.start_code_hash and ride.start_code_used_at is None
            else None,
            "attempts": ride.start_code_attempts if viewer_role == "admin" else None,
            "blocked": ride.start_code_blocked_at is not None,
            "used_at": iso_utc(ride.start_code_used_at),
        },
        "emergency": {
            "status": ride.emergency_status,
            "requested_at": iso_utc(ride.emergency_requested_at),
        },
        "requested_at": iso_utc(ride.requested_at),
        "matched_at": iso_utc(ride.matched_at),
        "started_at": iso_utc(ride.started_at),
        "completed_at": iso_utc(ride.completed_at),
    }


def _stop_payload(stop: RideStop) -> dict:
    return {
        "id": str(stop.id),
        "ride_id": str(stop.ride_id),
        "sequence": stop.sequence,
        "latitude": float(stop.latitude),
        "longitude": float(stop.longitude),
        "address": _clean_address(stop.address),
        "note": stop.note,
        "created_at": iso_utc(stop.created_at) if stop.created_at else None,
    }


def _supplement_payload(supplement: RideSupplement) -> dict:
    return {
        "id": str(supplement.id),
        "ride_id": str(supplement.ride_id),
        "amount": xof_int(supplement.amount),
        "reason": supplement.reason,
        "type": supplement.reason,
        "custom_label": supplement.custom_label,
        "source": supplement.source,
        "status": supplement.status,
        "created_by_user_id": str(supplement.created_by_user_id) if supplement.created_by_user_id else None,
        "created_at": iso_utc(supplement.created_at) if supplement.created_at else None,
        "decided_by_user_id": str(supplement.decided_by_user_id) if supplement.decided_by_user_id else None,
        "decided_at": iso_utc(supplement.decided_at) if supplement.decided_at else None,
    }


def _early_stop_payload(ride: Ride, *, amount: Decimal, provisional: bool) -> dict:
    return {
        "ride_id": str(ride.id),
        "status": ride.status.value,
        "completion_reason": ride.completion_reason,
        "requested_at": iso_utc(ride.early_stop_requested_at),
        "expires_at": iso_utc(ride.early_stop_expires_at),
        "confirmed_at": iso_utc(ride.early_stop_confirmed_at),
        "provisional": provisional,
        "amount": xof_int(amount),
        "currency": ride.currency,
    }


def _supplement_amount(
    supplement_type: str, requested_amount: Decimal | None, *, toll_amount: Decimal | None = None,
) -> Decimal:
    if requested_amount is not None and not is_whole_francs(requested_amount):
        # An amount typed by a user is refused, not rounded (decision 2026-11-30).
        raise ApiError(
            422,
            "INVALID_SUPPLEMENT_AMOUNT",
            "Le montant doit etre un nombre entier de francs.",
            {"field": "amount", "reason": "not_whole_francs"},
        )
    fixed = _SUPPLEMENT_FIXED_AMOUNTS.get(supplement_type)
    if supplement_type == "toll" and toll_amount is not None:
        fixed = toll_amount  # ticket 408: PRICING_TOLL_FIXED_XOF
    if fixed is not None:
        if requested_amount is not None and requested_amount != fixed:
            raise ApiError(
                422,
                "INVALID_SUPPLEMENT_AMOUNT",
                "Le montant ne correspond pas au tarif du supplement.",
                {"type": supplement_type, "expected_amount": int(fixed)},
            )
        return fixed
    if supplement_type != "other":
        raise ApiError(
            422,
            "INVALID_SUPPLEMENT_TYPE",
            "Type de supplement inconnu.",
            {"allowed": [*_SUPPLEMENT_FIXED_AMOUNTS, "other"]},
        )
    if requested_amount is None or requested_amount <= 0 or requested_amount > _SUPPLEMENT_OTHER_MAX:
        raise ApiError(
            422,
            "INVALID_SUPPLEMENT_AMOUNT",
            "Le montant autre frais doit etre compris entre 1 et 1000 XOF.",
            {"minimum_amount": 1, "maximum_amount": int(_SUPPLEMENT_OTHER_MAX)},
        )
    return requested_amount


def _waiting_payload(ride: Ride) -> dict:
    return {
        "ride_id": str(ride.id),
        "status": ride.status.value,
        "waiting": {
            "active": ride.status is RideStatus.WAITING,
            "started_at": iso_utc(ride.waiting_started_at),
            "duration_seconds": ride.waiting_duration_seconds,
            "fee": xof_int(ride.waiting_fee),
            "rate_per_minute": int(ride.waiting_rate_per_minute) if ride.waiting_rate_per_minute is not None else None,
        },
    }


def _clean_address(address: str | None) -> str | None:
    return (address.strip() or None) if address is not None else None


def _required_uuid(payload: dict, field: str) -> UUID:
    value = payload.get(field)
    try:
        return UUID(str(value))
    except (TypeError, ValueError) as exc:
        raise ApiError(502, "REWARDS_INVALID_RESPONSE", f"DiddiRewards n'a pas fourni {field}.") from exc


def _frozen_offer(offer: dict | None) -> dict | None:
    """The offer as stored on the ride: every field untouched except `history`.

    `history` lists the customer's other discounted orders; it belongs to "my offers",
    not to this ride's receipt.
    """
    if not isinstance(offer, dict):
        return None
    return {key: value for key, value in offer.items() if key != "history"}


def _rewards_refusal_code(exc: ApiError) -> str | None:
    """Stable code of a Rewards refusal: body `{"detail": {"code": ...}}` (contract 061)."""
    details = exc.details if isinstance(exc.details, dict) else {}
    detail = details.get("detail")
    if isinstance(detail, dict):
        code = detail.get("code")
        return str(code) if code else None
    return None


def _optional_uuid(payload: dict, field: str) -> UUID | None:
    value = payload.get(field)
    if value is None:
        return None
    try:
        return UUID(str(value))
    except (TypeError, ValueError) as exc:
        raise ApiError(502, "REWARDS_INVALID_RESPONSE", f"DiddiRewards a fourni {field} invalide.") from exc


def _money_value(payload: dict, field: str) -> Decimal | None:
    value = payload.get(field)
    if value is None:
        return None
    try:
        amount = Decimal(str(value))
    except Exception as exc:
        raise ApiError(502, "REWARDS_INVALID_RESPONSE", f"DiddiRewards a fourni {field} invalide.") from exc
    if amount < 0:
        raise ApiError(502, "REWARDS_INVALID_RESPONSE", f"DiddiRewards a fourni {field} negatif.")
    return xof(amount)


def _point_payload(point: GeoPoint | None, address: str | None) -> dict:
    return {
        "lat": point.lat if point else None,
        "lng": point.lng if point else None,
        "address": _clean_address(address),
    }


_STOP_REACHED_METERS = 100.0


def _stop_reached(stop: RideStop, trace: list) -> bool:
    """A stop is behind the driver once a GPS point recorded after it was added is within 100 m of it."""
    place = GeoPoint(lat=stop.latitude, lng=stop.longitude)
    return any(
        (stop.created_at is None or point.recorded_at >= stop.created_at)
        and _distance_meters(point.location, place) <= _STOP_REACHED_METERS
        for point in trace
    )


def _commission(gross_fare: Decimal, rate: Decimal, commission_free: Decimal) -> Decimal:
    """Commission of a fare, whole francs. `commission_free` (toll, parking) is not in the base."""
    base = max(xof(gross_fare) - xof(commission_free), Decimal("0"))
    return xof(base * rate)


def _settle_fare(ride: Ride, gross_fare: Decimal, *, commission_free: Decimal = Decimal("0")) -> None:
    """Final fare, commission and driver share of a finished ride, in whole francs.

    The driver share is the fare minus the commission, so the three always add up.
    Toll and parking supplements (`commission_free`) are paid out without commission (ticket 315).
    """
    ride.final_fare = xof(gross_fare)
    ride.platform_commission = _commission(ride.final_fare, ride.commission_rate, commission_free)
    ride.driver_payout_estimate = ride.final_fare - ride.platform_commission


def _pricing_breakdown(
    *,
    distance_km: Decimal,
    duration_seconds: int,
    base_fare: Decimal,
    price_per_km: Decimal,
    price_per_min: Decimal,
    surge_multiplier: Decimal,
    comfort_multiplier: Decimal,
) -> dict[str, Decimal]:
    duration_minutes = Decimal(duration_seconds) / Decimal(60)
    distance_fare = distance_km * price_per_km
    duration_fare = duration_minutes * price_per_min
    total_fare = (base_fare + distance_fare + duration_fare) * comfort_multiplier * surge_multiplier
    # Whole francs, nearest, halves up (core/money.py). The driver share is the fare minus the
    # commission, so the two always add up to the fare.
    rounded_total = xof(total_fare)
    commission_rate = Decimal(str(settings.diddigo_commission_rate))
    platform_commission = xof(rounded_total * commission_rate)
    return {
        "base_fare": xof(base_fare),
        "distance_fare": xof(distance_fare),
        "duration_fare": xof(duration_fare),
        "total_fare": rounded_total,
        "platform_commission": platform_commission,
        "driver_payout_estimate": rounded_total - platform_commission,
    }


def _pricing_response(
    distance_km: Decimal,
    duration_seconds: int,
    pricing: dict[str, Decimal],
    surge_multiplier: Decimal,
    comfort: ComfortLevel,
    *,
    surge_cap: Decimal = _SURGE_CAP,
    comfort_multiplier: Decimal | None = None,
    extras: dict | None = None,
) -> dict:
    total = pricing["total_fare"]
    # Ticket 474: the parts are shown before the surge, so the apps need the surge as its own line.
    # Nothing to show when the minimum fare decided the total or the multiplier is 1.
    surge_amount = 0
    if surge_multiplier > 1 and not (extras or {}).get("minimum_fare_applied"):
        surge_amount = xof_int(total - xof(total / surge_multiplier))
    return {
        **(extras or {}),
        "estimated_fare": xof_int(total),
        "surge_amount": surge_amount,
        "currency": "XOF",
        "distance_km": float(distance_km),
        "duration_seconds": duration_seconds,
        "surge_multiplier": float(surge_multiplier),
        "surge_cap": float(surge_cap),
        "comfort_multiplier": float(
            comfort_multiplier if comfort_multiplier is not None else _comfort_multiplier(comfort)
        ),
        "base_fare": xof_int(pricing["base_fare"]),
        "distance_fare": xof_int(pricing["distance_fare"]),
        "duration_fare": xof_int(pricing["duration_fare"]),
        "commission_rate": settings.diddigo_commission_rate,
        "platform_commission": xof_int(pricing["platform_commission"]),
        "driver_payout_estimate": xof_int(pricing["driver_payout_estimate"]),
    }


def _pre_ride_payload(ride: Ride) -> dict:
    return {
        "ride_id": str(ride.id),
        "status": ride.status.value,
        "arrived_at": iso_utc(ride.arrived_at),
        "waiting_started_at": iso_utc(ride.pre_ride_wait_started_at),
        "free_seconds": settings.pre_ride_wait_free_seconds,
        "no_show_after_seconds": settings.pre_ride_no_show_seconds,
        "price_per_minute_xof": settings.pre_ride_wait_price_per_minute_xof,
    }


def _ride_start_code(ride_id: UUID) -> str:
    digest = hmac.new(
        settings.ride_start_code_secret.encode("utf-8"),
        str(ride_id).encode("ascii"),
        hashlib.sha256,
    ).digest()
    return f"{int.from_bytes(digest[:8], 'big') % 1_000_000:06d}"


def _hash_start_code(ride_id: UUID, code: str) -> str:
    value = f"{ride_id}:{code}:{settings.ride_start_code_secret}"
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _distance_meters(first: GeoPoint, second: GeoPoint) -> float:
    radius = 6_371_000.0
    lat1, lat2 = math.radians(first.lat), math.radians(second.lat)
    delta_lat = math.radians(second.lat - first.lat)
    delta_lng = math.radians(second.lng - first.lng)
    a = math.sin(delta_lat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(delta_lng / 2) ** 2
    return radius * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _tariff_version(policy: PricingPolicy | None = None) -> str:
    if policy is not None:
        return policy.version()
    return (
        f"env-v1:{settings.diddigo_commission_rate}:"
        f"{_DEFAULT_BASE_FARE}:{_DEFAULT_PRICE_PER_KM}:{_DEFAULT_PRICE_PER_MIN}:{_SURGE_CAP}"
    )


def _vehicle_category(value: str) -> VehicleCategory:
    try:
        return VehicleCategory(value)
    except ValueError as exc:
        raise ApiError(422, "INVALID_VEHICLE_CATEGORY", "Categorie de vehicule invalide.") from exc


def _comfort_level(value: str) -> ComfortLevel:
    try:
        return ComfortLevel(value)
    except ValueError as exc:
        raise ApiError(422, "INVALID_COMFORT_LEVEL", "Niveau de confort invalide.") from exc


def _comfort_multiplier(value: ComfortLevel) -> Decimal:
    return {
        ComfortLevel.STANDARD: Decimal("1.00"),
        ComfortLevel.COMFORT: Decimal("1.15"),
        ComfortLevel.PREMIUM: Decimal("1.30"),
    }[value]


def _payment_method(value: str) -> PaymentMethod:
    try:
        return PaymentMethod(value)
    except ValueError as exc:
        raise ApiError(422, "INVALID_PAYMENT_METHOD", "Methode de paiement invalide.") from exc


def _money_visible(ride: Ride, viewer_role: str) -> bool:
    if viewer_role in {"admin", "passenger"}:
        return True
    if viewer_role == "driver":
        return ride.status in {RideStatus.IN_PROGRESS, RideStatus.COMPLETED}
    return False


def _infer_price_per_km(ride: Ride) -> Decimal:
    if ride.distance_fare is not None and ride.distance_km is not None and ride.distance_km > 0:
        return ride.distance_fare / ride.distance_km
    return _DEFAULT_PRICE_PER_KM


def _infer_price_per_min(ride: Ride) -> Decimal:
    if ride.duration_fare is not None and ride.duration_seconds is not None and ride.duration_seconds > 0:
        duration_minutes = Decimal(ride.duration_seconds) / Decimal(60)
        if duration_minutes > 0:
            return ride.duration_fare / duration_minutes
    return _DEFAULT_PRICE_PER_MIN


def _coerce_decimal(value: object) -> Decimal:
    if isinstance(value, Decimal):
        return value
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, int):
        return Decimal(value)
    return Decimal("0")
