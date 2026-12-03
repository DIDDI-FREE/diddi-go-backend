"""Ticket 130: POST /v1/me/promo-code relays a public promo code (NOEL2026) to Rewards."""

import json
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest

from app_base.core.errors import ApiError
from app_base.main import app
from app_base.modules.ride.application import rewards_offers as offers_module
from app_base.modules.ride.application.rewards_offers import RewardsOffersService
from app_base.modules.ride.infra.diddirewards_client import DiddiRewardsClient

pytestmark = pytest.mark.unit


class FakeRewards:
    def __init__(self, answer=None, error: ApiError | None = None, referral=None) -> None:
        self.answer = answer or {"status": "accepted", "reason": None, "offer_id": str(uuid4()), "duplicate": False}
        self.referral = referral or dict(UNKNOWN)
        self.error = error
        self.calls: list[dict] = []
        self.referral_calls: list[dict] = []

    async def apply_promo_code(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return self.answer

    async def apply_referral_code(self, **kwargs):
        self.referral_calls.append(kwargs)
        return self.referral


@pytest.fixture(autouse=True)
def rewards_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(offers_module.settings, "diddi_rewards_enabled", True)


@pytest.mark.asyncio
async def test_client_route_body_and_key() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"status": "accepted"})

    client = DiddiRewardsClient(
        base_url="http://rewards.test", service_token="t", transport=httpx.MockTransport(handler)
    )
    consumer = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
    await client.apply_promo_code(consumer_id=consumer, code="NOEL2026", idempotency_key="k-1", request_id="r")
    assert seen[0].method == "POST"
    assert seen[0].url.path == f"/internal/v1/rewards/integrations/diddigo/consumers/{consumer}/promo-code/apply"
    assert seen[0].headers["Idempotency-Key"] == "k-1"
    assert json.loads(seen[0].content) == {"code": "NOEL2026"}


@pytest.mark.asyncio
async def test_accepted_code_is_relayed_with_a_per_customer_key() -> None:
    rewards = FakeRewards()
    user = uuid4()
    result = await RewardsOffersService(rewards).apply_promo_code(
        user, code=" noel2026 ", idempotency_key="app-key-1", request_id="r"
    )
    assert result["status"] == "accepted" and result["duplicate"] is False
    assert rewards.calls[0]["code"] == "noel2026"
    assert rewards.calls[0]["idempotency_key"] == f"diddigo:user:{user}:promo-code:app-key-1"


@pytest.mark.asyncio
async def test_refused_code_keeps_the_reason() -> None:
    rewards = FakeRewards({"status": "refused", "reason": "budget_exhausted", "offer_id": None, "duplicate": False})
    result = await RewardsOffersService(rewards).apply_promo_code(
        uuid4(), code="X", idempotency_key="k", request_id="r"
    )
    assert result == {
        "status": "refused", "reason": "budget_exhausted", "offer_id": None, "duplicate": False,
        "code_type": "promo_code",
    }
    assert rewards.referral_calls == []


UNKNOWN = {"status": "refused", "reason": "code_unknown", "offer_id": None, "duplicate": False}


@pytest.mark.asyncio
async def test_unknown_promo_code_is_tried_as_a_referral_code() -> None:
    offer = str(uuid4())
    accepted = {"status": "accepted", "reason": None, "offer_id": offer, "duplicate": False}
    rewards = FakeRewards(UNKNOWN, referral=accepted)
    user = uuid4()
    result = await RewardsOffersService(rewards).apply_promo_code(
        user, code=" ab12cd34 ", idempotency_key="app-key-2", request_id="r"
    )
    assert result == {**accepted, "code_type": "referral"}
    assert rewards.referral_calls[0]["code"] == "ab12cd34"
    assert rewards.referral_calls[0]["idempotency_key"] == f"diddigo:user:{user}:referral-code:app-key-2"


@pytest.mark.asyncio
async def test_own_referral_code_is_refused_as_own_code() -> None:
    rewards = FakeRewards(UNKNOWN, referral={**UNKNOWN, "reason": "own_code"})
    result = await RewardsOffersService(rewards).apply_promo_code(
        uuid4(), code="MINE", idempotency_key="k", request_id="r"
    )
    assert result["reason"] == "own_code" and result["code_type"] == "referral"


@pytest.mark.asyncio
async def test_code_unknown_everywhere_has_no_type() -> None:
    rewards = FakeRewards(UNKNOWN)
    result = await RewardsOffersService(rewards).apply_promo_code(
        uuid4(), code="NOPE", idempotency_key="k", request_id="r"
    )
    assert result == {**UNKNOWN, "code_type": None}
    assert len(rewards.referral_calls) == 1


@pytest.mark.asyncio
async def test_rewards_down_or_scope_missing_is_503() -> None:
    service = RewardsOffersService(FakeRewards(error=ApiError(403, "REWARDS_OPERATION_FAILED", "scope")))
    with pytest.raises(ApiError) as excinfo:
        await service.apply_promo_code(uuid4(), code="NOEL2026", idempotency_key="k", request_id="r")
    assert excinfo.value.status_code == 503 and excinfo.value.code == "REWARDS_UNAVAILABLE"


def test_route_through_the_app() -> None:
    from fastapi.testclient import TestClient

    from app_base.core.auth_deps import get_current_active_user
    from app_base.modules.ride.presentation.rewards_router import rewards_offers_service

    user = SimpleNamespace(id=uuid4())
    rewards = FakeRewards()
    app.dependency_overrides[get_current_active_user] = lambda: user
    app.dependency_overrides[rewards_offers_service] = lambda: RewardsOffersService(rewards)
    try:
        ok = TestClient(app).post(
            "/v1/me/promo-code", json={"code": "NOEL2026"}, headers={"Idempotency-Key": "key-0001"}
        )
        no_key = TestClient(app).post("/v1/me/promo-code", json={"code": "NOEL2026"})
    finally:
        app.dependency_overrides.clear()
    assert ok.status_code == 200 and ok.json()["status"] == "accepted"
    assert no_key.status_code == 422
