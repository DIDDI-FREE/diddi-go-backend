"""Ticket 229 (DiddiPay contract change): E.164 numbers, and a late success is never lost."""

from __future__ import annotations

from decimal import Decimal
from uuid import uuid4

import pytest

from app_base.core.errors import ApiError
from app_base.modules.payment.application.phone import e164_phone
from app_base.modules.payment.application.services import PaymentService
from app_base.modules.payment.application.wallet_service import DriverWalletService
from app_base.modules.payment.domain.entities import PaymentMethod, PaymentStatus, Transaction
from tests.test_diddipay_integration import (
    FakeDiddiPay,
    FakeDriverRepo,
    FakePaymentRepo,
    FakeRideRepo,
    _send,
    make_completed_ride,
)

pytestmark = pytest.mark.unit

SERVICES = "app_base.modules.payment.application.services"


@pytest.mark.parametrize(
    "typed",
    ["0700000000", "07 00 00 00 00", "07-00-00-00-00", "2250700000000", "002250700000000", "+225 07 00 00 00 00"],
)
def test_typed_ivorian_numbers_become_e164(typed: str) -> None:
    assert e164_phone(typed) == "+2250700000000"


@pytest.mark.parametrize("typed", ["12345", "0700", "+0700000000", "abc0700000000", "+22507000000001234"])
def test_other_numbers_are_refused_with_422(typed: str) -> None:
    with pytest.raises(ApiError) as excinfo:
        e164_phone(typed)
    assert excinfo.value.status_code == 422 and excinfo.value.code == "INVALID_PHONE_FORMAT"


@pytest.mark.asyncio
async def test_ride_payment_sends_network_and_e164_phone() -> None:
    ride = make_completed_ride()
    gateway = FakeDiddiPay(uuid4())
    service = PaymentService(payment_repo=FakePaymentRepo(), ride_repo=FakeRideRepo(ride), diddipay=gateway)
    await service.prepare_payment(
        ride.id, "mobile_money", payer_user_id=ride.passenger_user_id,
        mobile_money_network="orange", customer_phone="07 00 00 00 00",
    )
    assert gateway.last_payload["network"] == "orange"
    assert gateway.last_payload["customer_phone"] == "+2250700000000"


@pytest.mark.asyncio
async def test_bad_number_is_refused_before_any_intent() -> None:
    ride = make_completed_ride()
    gateway = FakeDiddiPay(uuid4())
    repo = FakePaymentRepo()
    service = PaymentService(payment_repo=repo, ride_repo=FakeRideRepo(ride), diddipay=gateway)
    with pytest.raises(ApiError) as excinfo:
        await service.prepare_payment(
            ride.id, "mobile_money", payer_user_id=ride.passenger_user_id,
            mobile_money_network="mtn", customer_phone="12345",
        )
    assert excinfo.value.code == "INVALID_PHONE_FORMAT"
    assert repo.payment is None and getattr(gateway, "last_payload", None) is None


@pytest.mark.asyncio
async def test_topup_sends_an_e164_phone() -> None:
    user_id = uuid4()
    gateway = FakeDiddiPay(uuid4())
    wallet = DriverWalletService(
        payment_repo=FakePaymentRepo(), driver_repo=FakeDriverRepo(driver_id=uuid4(), user_id=user_id), diddipay=gateway
    )
    await wallet.create_topup(
        driver_user_id=user_id, amount=Decimal("15000"), method="mobile_money",
        customer_email="driver@example.com", mobile_money_network="mtn", customer_phone="05 05 00 00 00",
    )
    assert gateway.last_payload["network"] == "mtn"
    assert gateway.last_payload["customer_phone"] == "+2250505000000"


def _payment(ride, *, intent_id, status, method=PaymentMethod.MOBILE_MONEY) -> Transaction:
    return Transaction(
        id=uuid4(),
        ride_id=ride.id,
        amount=ride.final_fare,
        method=method,
        status=status,
        payment_intent_id=intent_id,
        business_reference=f"diddigo:ride:{ride.id}" if intent_id else None,
        provider_status=status.value,
    )


def _succeeded(ride, intent_id) -> dict:
    return {
        "payment_intent_id": str(intent_id), "business_reference": f"diddigo:ride:{ride.id}",
        "amount": 3100, "currency": "XOF", "status": "succeeded",
    }


@pytest.mark.asyncio
async def test_late_success_of_a_replaced_intent_pays_the_ride(monkeypatch) -> None:
    """Failed, retried with a new intent still unpaid, then the OLD page is paid."""
    monkeypatch.setattr(f"{SERVICES}.settings.diddipay_callback_secret", "secret")
    ride = make_completed_ride()
    old_intent, new_intent = uuid4(), uuid4()
    repo = FakePaymentRepo()
    repo.payment = _payment(ride, intent_id=new_intent, status=PaymentStatus.REQUIRES_ACTION)
    service = PaymentService(payment_repo=repo, ride_repo=FakeRideRepo(ride), diddipay=FakeDiddiPay(new_intent))

    result = await _send(service, "evt_late_1", "payment.succeeded", _succeeded(ride, old_intent))

    assert result["status"] == "processed"
    assert repo.payment.status is PaymentStatus.SUCCEEDED
    assert repo.payment.payment_intent_id == old_intent
    assert repo.payment.paid_at is not None


@pytest.mark.asyncio
async def test_late_success_after_a_switch_to_cash_not_collected_pays_the_ride(monkeypatch) -> None:
    monkeypatch.setattr(f"{SERVICES}.settings.diddipay_callback_secret", "secret")
    ride = make_completed_ride()
    old_intent = uuid4()
    repo = FakePaymentRepo()
    repo.payment = _payment(ride, intent_id=None, status=PaymentStatus.PENDING, method=PaymentMethod.CASH)
    service = PaymentService(payment_repo=repo, ride_repo=FakeRideRepo(ride), diddipay=FakeDiddiPay(uuid4()))

    result = await _send(service, "evt_late_2", "payment.succeeded", _succeeded(ride, old_intent))

    assert result["status"] == "processed"
    assert repo.payment.status is PaymentStatus.SUCCEEDED
    assert repo.payment.method is PaymentMethod.MOBILE_MONEY
    assert repo.payment.business_reference == f"diddigo:ride:{ride.id}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "method"),
    [(PaymentStatus.SUCCEEDED, PaymentMethod.MOBILE_MONEY), (PaymentStatus.COLLECTED, PaymentMethod.CASH)],
)
async def test_late_success_on_a_paid_ride_is_flagged_for_refund(monkeypatch, caplog, status, method) -> None:
    monkeypatch.setattr(f"{SERVICES}.settings.diddipay_callback_secret", "secret")
    ride = make_completed_ride()
    current = uuid4() if method is PaymentMethod.MOBILE_MONEY else None
    repo = FakePaymentRepo()
    repo.payment = _payment(ride, intent_id=current, status=status, method=method)
    service = PaymentService(payment_repo=repo, ride_repo=FakeRideRepo(ride), diddipay=FakeDiddiPay(uuid4()))

    with caplog.at_level("INFO", logger="diddigo"):
        result = await _send(service, "evt_late_3", "payment.succeeded", _succeeded(ride, uuid4()))

    assert result["status"] == "needs_refund"
    assert repo.payment.status is status and repo.payment.payment_intent_id == current
    assert "payment.late_success.needs_refund" in caplog.text


@pytest.mark.asyncio
async def test_other_status_of_a_replaced_intent_changes_nothing(monkeypatch) -> None:
    monkeypatch.setattr(f"{SERVICES}.settings.diddipay_callback_secret", "secret")
    ride = make_completed_ride()
    current = uuid4()
    repo = FakePaymentRepo()
    repo.payment = _payment(ride, intent_id=current, status=PaymentStatus.REQUIRES_ACTION)
    service = PaymentService(payment_repo=repo, ride_repo=FakeRideRepo(ride), diddipay=FakeDiddiPay(current))

    data = {**_succeeded(ride, uuid4()), "status": "failed"}
    result = await _send(service, "evt_old_failed", "payment.failed", data)

    assert result["status"] == "ignored"
    assert repo.payment.status is PaymentStatus.REQUIRES_ACTION and repo.payment.payment_intent_id == current


@pytest.mark.asyncio
async def test_late_failed_never_undoes_a_paid_ride(monkeypatch) -> None:
    monkeypatch.setattr(f"{SERVICES}.settings.diddipay_callback_secret", "secret")
    ride = make_completed_ride()
    intent = uuid4()
    repo = FakePaymentRepo()
    repo.payment = _payment(ride, intent_id=intent, status=PaymentStatus.SUCCEEDED)
    service = PaymentService(payment_repo=repo, ride_repo=FakeRideRepo(ride), diddipay=FakeDiddiPay(intent))

    data = {**_succeeded(ride, intent), "status": "failed"}
    result = await _send(service, "evt_out_of_order", "payment.failed", data)

    assert result["status"] == "ignored"
    assert repo.payment.status is PaymentStatus.SUCCEEDED


@pytest.mark.asyncio
async def test_success_after_failed_on_the_same_intent_pays_the_ride(monkeypatch) -> None:
    """DiddiPay 022/226: `payment.succeeded` may follow `payment.failed` / `payment.cancelled`."""
    monkeypatch.setattr(f"{SERVICES}.settings.diddipay_callback_secret", "secret")
    ride = make_completed_ride()
    intent = uuid4()
    repo = FakePaymentRepo()
    repo.payment = _payment(ride, intent_id=intent, status=PaymentStatus.CANCELLED)
    service = PaymentService(payment_repo=repo, ride_repo=FakeRideRepo(ride), diddipay=FakeDiddiPay(intent))

    result = await _send(service, "evt_after_cancel", "payment.succeeded", _succeeded(ride, intent))

    assert result["status"] == "processed" and repo.payment.status is PaymentStatus.SUCCEEDED
