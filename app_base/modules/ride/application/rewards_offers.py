"""App routes for offers and referral codes: pure relays to DiddiRewards (ticket 040).

DiddiGo holds no offer data. Each call asks Rewards for the signed-in customer and
passes the answer on, so "my offers" and the referral screens show what Rewards knows.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from app_base.core.errors import ApiError
from app_base.core.observability import log_event
from app_base.core.settings import settings
from app_base.modules.ride.infra.diddirewards_client import DiddiRewardsClient

UNAVAILABLE_MESSAGE = "Les offres sont momentanement indisponibles. Reessayez plus tard."


@dataclass
class RewardsOffersService:
    diddirewards: DiddiRewardsClient | None

    async def list_offers(self, user_id: UUID, *, request_id: str) -> dict[str, Any]:
        answer = await self._call(
            "offers.list", user_id, self._client().consumer_offers(consumer_id=user_id, request_id=request_id)
        )
        offers = answer.get("offers")
        return {"offers": offers if isinstance(offers, list) else []}

    async def get_offer(self, user_id: UUID, offer_id: UUID, *, request_id: str) -> dict[str, Any]:
        # Rewards has no single-offer route: the list is short (one customer, one service).
        for offer in (await self.list_offers(user_id, request_id=request_id))["offers"]:
            if isinstance(offer, dict) and str(offer.get("offer_id")) == str(offer_id):
                return offer
        raise ApiError(404, "REWARDS_OFFER_NOT_FOUND", "Offre introuvable.")

    async def apply_referral_code(
        self, user_id: UUID, *, code: str, idempotency_key: str, request_id: str
    ) -> dict[str, Any]:
        # Scoped per customer so two customers cannot collide on the same key at Rewards.
        key = f"diddigo:user:{user_id}:referral-code:{idempotency_key}"[:180]
        answer = await self._call(
            "referral.apply",
            user_id,
            self._client().apply_referral_code(
                consumer_id=user_id, code=code.strip(), idempotency_key=key, request_id=request_id
            ),
        )
        return _code_answer(answer)

    async def apply_promo_code(
        self, user_id: UUID, *, code: str, idempotency_key: str, request_id: str
    ) -> dict[str, Any]:
        """The one "Enter a code" field (ticket 130, product decision 2026-12-02 point 12).

        The code is tried as a public promo code (e.g. NOEL2026) first. If Rewards knows no
        campaign with it (`code_unknown`), it is tried as a referral code, so `own_code` can come
        back. `code_type` says which one answered: `promo_code`, `referral`, or `null` when
        neither knows the code. An accepted code is a normal offer of the customer: it shows in
        "my offers" and applies by itself at the next estimate.
        """
        key = f"diddigo:user:{user_id}:promo-code:{idempotency_key}"[:180]
        answer = await self._call(
            "promo_code.apply",
            user_id,
            self._client().apply_promo_code(
                consumer_id=user_id, code=code.strip(), idempotency_key=key, request_id=request_id
            ),
        )
        if answer.get("status") != "refused" or answer.get("reason") != "code_unknown":
            return {**_code_answer(answer), "code_type": "promo_code"}
        referral = await self.apply_referral_code(
            user_id, code=code, idempotency_key=idempotency_key, request_id=request_id
        )
        unknown = referral["status"] == "refused" and referral["reason"] == "code_unknown"
        return {**referral, "code_type": None if unknown else "referral"}

    async def my_referral(self, user_id: UUID, *, request_id: str) -> dict[str, Any]:
        return await self._call(
            "referral.read", user_id, self._client().my_referral_code(consumer_id=user_id, request_id=request_id)
        )

    async def driver_bonuses(self, user_id: UUID, *, request_id: str) -> dict[str, Any]:
        """The driver's bonuses and progress (ticket 049 point 4, Rewards contract 057 point 3).

        Relayed untouched. The money of a bonus is in the normal wallet balance once paid
        (`rewards_bonus` lines): there is no blocked balance in DiddiGo (decision point 11).
        """
        answer = await self._call(
            "bonuses.read",
            user_id,
            self._client().professional_bonuses(professional_id=user_id, request_id=request_id),
        )
        bonuses = answer.get("bonuses")
        return {"bonuses": bonuses if isinstance(bonuses, list) else []}

    def _client(self) -> DiddiRewardsClient:
        if not settings.diddi_rewards_enabled or self.diddirewards is None:
            raise ApiError(503, "REWARDS_UNAVAILABLE", UNAVAILABLE_MESSAGE)
        return self.diddirewards

    async def _call(self, operation: str, user_id: UUID, call) -> dict[str, Any]:
        try:
            answer = await call
        except ApiError as exc:
            # Rewards down, scope missing (403) or any refusal: the app can only retry later.
            # The Rewards status stays in the log, not in the answer to the app.
            log_event(
                "rewards.app_relay.failed", level="error", operation=operation, user_id=user_id,
                error_code=exc.code, status_code=exc.status_code,
            )
            raise ApiError(503, "REWARDS_UNAVAILABLE", UNAVAILABLE_MESSAGE) from exc
        return answer if isinstance(answer, dict) else {}


def _code_answer(answer: dict[str, Any]) -> dict[str, Any]:
    """Rewards' answer to a typed code, relayed as is: `duplicate: true` = the customer already had
    this offer."""
    return {
        "status": answer.get("status"),
        "reason": answer.get("reason"),
        "offer_id": answer.get("offer_id"),
        "duplicate": bool(answer.get("duplicate", False)),
    }
