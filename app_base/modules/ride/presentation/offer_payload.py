"""The content of a ride offer, the same for the WebSocket `ride.new_request`, the push and
`GET /v1/drivers/me/offers` (ticket 531)."""

from __future__ import annotations

from app_base.modules.ride.domain.entities import Ride
from app_base.modules.ride.infra.offer_store import OFFER_TTL_SECONDS


def offer_payload(ride: Ride, expires_in_seconds: int = OFFER_TTL_SECONDS) -> dict:
    return {
        "ride_id": str(ride.id),
        "pickup": {
            "lat": ride.pickup_location.lat if ride.pickup_location else None,
            "lng": ride.pickup_location.lng if ride.pickup_location else None,
            "address": ride.pickup_address,
        },
        "dropoff_address": ride.dropoff_address,
        "vehicle_category": ride.vehicle_category.value,
        "comfort_level": ride.comfort_level.value,
        "payment_method": ride.payment_method.value,
        "expires_in_seconds": expires_in_seconds,
    }
