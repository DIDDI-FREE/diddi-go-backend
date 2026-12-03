"""Offers and referral codes of the signed-in customer (ticket 040).

Names accepted by the PM (ticket 073): `GET /v1/me/offers`, `GET /v1/me/offers/{offer_id}`,
`POST /v1/me/referral/code`, `GET /v1/me/referral`, and `POST /v1/me/promo-code` (ticket 130).
Pure relays to DiddiRewards.
"""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request
from pydantic import BaseModel, Field

from app_base.core.auth_deps import get_current_active_user
from app_base.core.deps import driver_profile_repo
from app_base.core.errors import ApiError
from app_base.core.observability.context import get_request_id, new_request_id
from app_base.modules.auth.infra.models import UserModel
from app_base.modules.ride.application.rewards_offers import RewardsOffersService
from app_base.modules.ride.infra.repositories import SqlAlchemyDriverProfileRepository

router = APIRouter(prefix="/me", tags=["me-offers"])
driver_bonuses_router = APIRouter(prefix="/drivers/me", tags=["driver-bonuses"])


class ReferralCodeApplyRequest(BaseModel):
    code: str = Field(min_length=1, max_length=80)


def rewards_offers_service(request: Request) -> RewardsOffersService:
    return RewardsOffersService(diddirewards=getattr(request.app.state, "diddirewards", None))


def _request_id() -> str:
    """The request id bound by the middleware (P1/P2); the app's X-Request-ID is read there."""
    return get_request_id() or new_request_id()


@router.get("/offers")
async def list_my_offers(
    service: RewardsOffersService = Depends(rewards_offers_service),
    current_user: UserModel = Depends(get_current_active_user),
) -> dict:
    """Every offer of the customer valid on rides, all states, history included, newest first."""
    return await service.list_offers(current_user.id, request_id=_request_id())


@router.get("/offers/{offer_id}")
async def get_my_offer(
    offer_id: UUID,
    service: RewardsOffersService = Depends(rewards_offers_service),
    current_user: UserModel = Depends(get_current_active_user),
) -> dict:
    """One offer of the list. 404 `REWARDS_OFFER_NOT_FOUND` if the customer has no such offer."""
    return await service.get_offer(current_user.id, offer_id, request_id=_request_id())


@router.post("/referral/code")
async def apply_referral_code(
    payload: ReferralCodeApplyRequest,
    service: RewardsOffersService = Depends(rewards_offers_service),
    current_user: UserModel = Depends(get_current_active_user),
    idempotency_key: str = Header(alias="Idempotency-Key", min_length=8, max_length=100),
) -> dict:
    """A code typed by the customer. 200 with `accepted`, or `refused` and a reason of the fixed list.

    On 503 `REWARDS_UNAVAILABLE`, send the same request again with the same `Idempotency-Key`.
    """
    return await service.apply_referral_code(
        current_user.id,
        code=payload.code,
        idempotency_key=idempotency_key,
        request_id=_request_id(),
    )


@router.post("/promo-code")
async def apply_promo_code(
    payload: ReferralCodeApplyRequest,
    service: RewardsOffersService = Depends(rewards_offers_service),
    current_user: UserModel = Depends(get_current_active_user),
    idempotency_key: str = Header(alias="Idempotency-Key", min_length=8, max_length=100),
) -> dict:
    """The one "Enter a code" field (ticket 130): a promo code (e.g. NOEL2026) or a referral code,
    any case. The server finds which one it is.

    200 with `accepted` (the offer then applies by itself at the next estimate), or `refused` and a
    reason: `code_unknown`, `own_code` (the customer's own referral code), `expired`,
    `not_eligible`, `already_used`, `budget_exhausted`. `code_type`: `promo_code`, `referral`, or
    `null` when no code matches. `duplicate: true`: the customer already had this offer.
    On 503 `REWARDS_UNAVAILABLE`, send the same request again with the same `Idempotency-Key`.
    """
    return await service.apply_promo_code(
        current_user.id,
        code=payload.code,
        idempotency_key=idempotency_key,
        request_id=_request_id(),
    )


@router.get("/referral")
async def get_my_referral(
    service: RewardsOffersService = Depends(rewards_offers_service),
    current_user: UserModel = Depends(get_current_active_user),
) -> dict:
    """My referral code, the link to share (null for now), the limits and the friends count."""
    return await service.my_referral(current_user.id, request_id=_request_id())


@driver_bonuses_router.get("/bonuses")
async def get_my_driver_bonuses(
    service: RewardsOffersService = Depends(rewards_offers_service),
    current_user: UserModel = Depends(get_current_active_user),
    drivers: SqlAlchemyDriverProfileRepository = Depends(driver_profile_repo),
) -> dict:
    """The driver's bonuses and progress (ticket 049): locked, unlocked, paying, paid, deadline, state.

    Any driver profile, active or not: a driver waiting for validation can see what is coming.
    Paid bonuses are also wallet lines of type `rewards_bonus` (`GET /v1/drivers/me/wallet/ledger`).
    """
    if await drivers.find_by_user_id(current_user.id) is None:
        raise ApiError(404, "DRIVER_PROFILE_NOT_FOUND", "Aucun profil chauffeur pour ce compte.")
    return await service.driver_bonuses(current_user.id, request_id=_request_id())
