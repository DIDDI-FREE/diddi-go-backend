"""GET payment gives the payment page again (ticket 632); the ride detail gives the driver's user id (ticket 637)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app_base.modules.payment.application.services import PaymentService
from app_base.modules.payment.domain.entities import PaymentStatus
from app_base.modules.ride.application.services import RideService
from app_base.modules.ride.presentation.schemas import RideDriverResponse
from tests.test_diddipay_integration import (
    CHECKOUT_ACTION,
    FakeDiddiPay,
    FakePaymentRepo,
    FakeRideRepo,
    make_completed_ride,
)

pytestmark = pytest.mark.unit


async def _prepared():
    ride = make_completed_ride()
    ride_repo = FakeRideRepo(ride)
    driver_user_id = uuid4()
    ride_repo.driver_user_id = AsyncMock(return_value=driver_user_id)
    service = PaymentService(payment_repo=FakePaymentRepo(), ride_repo=ride_repo, diddipay=FakeDiddiPay(uuid4()))
    prepared = await service.prepare_payment(
        ride.id, "mobile_money", payer_user_id=ride.passenger_user_id,
        mobile_money_network="orange", customer_phone="0700000000",
    )
    return service, ride, driver_user_id, prepared


async def test_passenger_gets_the_payment_page_again() -> None:
    service, ride, _, prepared = await _prepared()

    payment = await service.get_payment(ride.id, actor_user_id=ride.passenger_user_id, actor_role="user")

    assert payment["status"] == "requires_action"
    assert payment["next_action"] == prepared["next_action"] == CHECKOUT_ACTION


async def test_driver_reads_the_payment_without_the_link() -> None:
    service, ride, driver_user_id, _ = await _prepared()

    payment = await service.get_payment(ride.id, actor_user_id=driver_user_id, actor_role="driver")

    assert payment["status"] == "requires_action"
    assert payment["next_action"] is None


@pytest.mark.parametrize("status", [s for s in PaymentStatus if s is not PaymentStatus.REQUIRES_ACTION])
async def test_no_link_once_no_action_is_expected(status) -> None:
    service, ride, _, _ = await _prepared()
    service.payment_repo.payment.status = status  # the webhook keeps the stored link

    payment = await service.get_payment(ride.id, actor_user_id=ride.passenger_user_id, actor_role="user")

    assert payment["next_action"] is None


async def test_ride_detail_driver_has_the_profile_id_and_the_user_id() -> None:
    profile = SimpleNamespace(id=uuid4(), user_id=uuid4(), rating_avg=5, rating_count=0, profile_photo_file_id=None)
    service = RideService(
        ride_repo=AsyncMock(), routing=AsyncMock(), pricing_rules=AsyncMock(),
        driver_repo=SimpleNamespace(find_by_id=AsyncMock(return_value=profile)),
    )

    payload = await service._driver_payload(SimpleNamespace(driver_id=profile.id))

    assert payload["id"] == str(profile.id)
    assert payload["user_id"] == str(profile.user_id)
    assert RideDriverResponse.model_validate(payload).user_id == profile.user_id  # the schema keeps it
