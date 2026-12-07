"""FISSA operator entry point (DGTTC price comparison), ticket 281.

`GET /v1/estimate`: read-only, own Bearer token (not a user login), 10 requests/second.
Answers a JSON array, one entry per range (Standard, Confort, Premium). `price_with_toll` is not
sent: DiddiGo has no route-based toll price (the toll is a flat extra added by the driver).
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from app_base.core.deps import fissa_estimate_service
from app_base.core.observability import log_event
from app_base.core.operator_token_auth import enforce_fissa_rate_limit
from app_base.modules.ride.application.fissa_estimate import FissaEstimateService
from app_base.shared_kernel.types import GeoPoint

router = APIRouter(tags=["fissa"], dependencies=[Depends(enforce_fissa_rate_limit)])


@router.get("/estimate")
async def fissa_estimate(
    from_lat: float = Query(ge=-90, le=90),
    from_lng: float = Query(ge=-180, le=180),
    to_lat: float = Query(ge=-90, le=90),
    to_lng: float = Query(ge=-180, le=180),
    category: str = Query(default="vtc", max_length=20),
    toll: bool = Query(default=False),  # accepted for the FISSA format, ignored: no route-based toll price
    service: FissaEstimateService = Depends(fissa_estimate_service),
) -> list[dict]:
    offers = await service.estimate(
        pickup=GeoPoint(lat=from_lat, lng=from_lng),
        dropoff=GeoPoint(lat=to_lat, lng=to_lng),
        category=category.strip().lower(),
    )
    # No coordinates in the log: they are a customer's position.
    log_event("fissa.estimate.served", category=category, offers=len(offers), toll_requested=toll)
    return offers
