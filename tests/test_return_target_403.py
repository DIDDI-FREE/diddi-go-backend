"""Ticket 403: DiddiPay return_target + return_context instead of callback_url."""

from __future__ import annotations

from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app_base.modules.payment.application.return_contexts import return_fields
from app_base.modules.payment.application.services import PaymentService
from app_base.modules.payment.application.wallet_service import DriverWalletService
from tests.test_diddipay_integration import (
    FakeDiddiPay,
    FakeDriverRepo,
    FakePaymentRepo,
    FakeReturnContexts,
    FakeRideRepo,
    make_completed_ride,
)


def test_return_fields_with_target_sends_target_and_context_not_callback_url() -> None:
    assert return_fields("app", "https://x.test/r", "tok") == {"return_target": "app", "return_context": "tok"}


def test_return_fields_without_target_keeps_legacy_callback_url() -> None:
    assert return_fields(None, "https://x.test/r?context=tok", "tok") == {"callback_url": "https://x.test/r?context=tok"}


def test_return_fields_token_fits_diddipay_charset() -> None:
    import re
    import secrets

    token = secrets.token_urlsafe(32)
    assert re.fullmatch(r"[A-Za-z0-9._-]{1,128}", token)


@pytest.mark.asyncio
async def test_ride_payment_uses_return_target_when_configured(monkeypatch) -> None:
    monkeypatch.setattr(
        "app_base.modules.payment.application.services.settings.diddigo_consumer_return_target", "app"
    )
    monkeypatch.setattr(
        "app_base.modules.payment.application.services.settings.diddigo_consumer_return_url",
        "https://go.test/payments/return",
    )
    ride = make_completed_ride()
    gateway = FakeDiddiPay(uuid4())
    contexts = FakeReturnContexts()
    service = PaymentService(
        payment_repo=FakePaymentRepo(),
        ride_repo=FakeRideRepo(ride),
        diddipay=gateway,
        return_contexts=contexts,  # type: ignore[arg-type]
    )
    await service.prepare_payment(
        ride.id,
        "mobile_money",
        payer_user_id=ride.passenger_user_id,
        customer_email="client@example.com",
        customer_phone="+2250700000000",
        mobile_money_network="wave",
    )
    assert gateway.last_payload["return_target"] == "app"
    assert gateway.last_payload["return_context"] == "opaque-context"
    assert "callback_url" not in gateway.last_payload
    assert contexts.bound is not None


@pytest.mark.asyncio
async def test_topup_uses_pro_return_target_when_configured(monkeypatch) -> None:
    monkeypatch.setattr(
        "app_base.modules.payment.application.wallet_service.settings.diddigo_pro_return_target", "app"
    )
    user_id, driver_id = uuid4(), uuid4()
    gateway = FakeDiddiPay(uuid4())
    contexts = FakeReturnContexts()
    service = DriverWalletService(
        payment_repo=FakePaymentRepo(),
        driver_repo=FakeDriverRepo(driver_id=driver_id, user_id=user_id),
        diddipay=gateway,
        return_contexts=contexts,  # type: ignore[arg-type]
    )
    from decimal import Decimal

    await service.create_topup(
        driver_user_id=user_id,
        amount=Decimal("5000"),
        method="wave",
        customer_email="driver@example.com",
        customer_phone="+2250707000000",
    )
    assert gateway.last_payload["return_target"] == "app"
    assert gateway.last_payload["return_context"] == "opaque-context"
    assert "callback_url" not in gateway.last_payload


class _Contexts:
    def __init__(self) -> None:
        self.consumed: list[tuple[str, str]] = []

    async def consume(self, token: str, *, expected_surface: str):
        self.consumed.append((token, expected_surface))
        return object()


def _client(contexts: _Contexts) -> TestClient:
    from app_base.core.deps import payment_return_context_store
    from app_base.modules.payment.presentation.router import return_router

    app = FastAPI()
    app.include_router(return_router)
    app.dependency_overrides[payment_return_context_store] = lambda: contexts
    return TestClient(app)


def test_browser_return_reads_return_context_and_legacy_context() -> None:
    contexts = _Contexts()
    client = _client(contexts)
    assert client.get("/payments/return?return_context=new").status_code == 200
    assert client.get("/wallet/return?context=old").status_code == 200
    assert contexts.consumed == [("new", "consumer"), ("old", "pro")]
