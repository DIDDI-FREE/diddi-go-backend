"""Ticket 617: DiddiPay events for payments that are not DiddiGo's are answered 2xx "ignored", not 404."""

from uuid import uuid4

import pytest

from app_base.core.errors import ApiError
from app_base.modules.payment.application.services import PaymentService
from tests.test_diddipay_integration import FakeDiddiPay, FakePaymentRepo, FakeRideRepo, _send, make_completed_ride

pytestmark = pytest.mark.unit


@pytest.fixture
def service(monkeypatch) -> PaymentService:
    monkeypatch.setattr("app_base.modules.payment.application.services.settings.diddipay_callback_secret", "secret")
    return PaymentService(
        payment_repo=FakePaymentRepo(), ride_repo=FakeRideRepo(make_completed_ride()), diddipay=FakeDiddiPay(uuid4()),
    )


def _failed(reference: str | None) -> dict:
    data = {"payment_intent_id": str(uuid4()), "amount": 100, "currency": "XOF", "status": "failed"}
    if reference is not None:
        data["business_reference"] = reference
    return data


@pytest.mark.parametrize(
    "reference", ["finex-callback-12", "diddi-tests-pay-abc", "diddi-pay-agent-7"],  # the 13 events of ticket 617
)
async def test_another_service_payment_is_ignored_with_a_2xx(service, reference) -> None:
    result = await _send(service, f"evt_{reference}", "payment.failed", _failed(reference))

    assert result["status"] == "ignored"
    assert result["reason"] == "not_a_diddigo_payment"


async def test_a_retry_of_an_ignored_event_is_a_duplicate(service) -> None:
    data = _failed("diddi-tests-pay-abc")
    await _send(service, "evt_x", "payment.failed", data)

    assert (await _send(service, "evt_x", "payment.failed", data))["status"] == "duplicate"


@pytest.mark.parametrize("reference", ["diddigo:driver_topup:123", None, ""])
async def test_an_unknown_diddigo_or_unlabelled_payment_keeps_the_404(service, reference) -> None:
    # may be a real payment whose event came before DiddiGo saved it: DiddiPay's retry must catch it
    with pytest.raises(ApiError) as exc:
        await _send(service, f"evt_{reference}", "payment.failed", _failed(reference))

    assert exc.value.status_code == 404
    assert exc.value.code == "PAYMENT_INTENT_NOT_FOUND"
