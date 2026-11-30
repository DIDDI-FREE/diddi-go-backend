"""Tickets 146 and 149: money rules of 2026-11-30, and a driver paying more than his debt."""

from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest

from app_base.core.errors import ApiError
from app_base.core.money import is_whole_francs, xof_down
from app_base.modules.payment.application import wallet_service as wallet_module
from app_base.modules.payment.application.wallet_service import DriverWalletService
from app_base.modules.payment.domain.entities import (
    DriverLedgerEntry,
    TopupStatus,
    WalletEntryDirection,
    WalletEntryStatus,
    WalletEntryType,
)
from app_base.modules.ride.application.services import _supplement_amount
from tests.test_diddipay_integration import FakeDiddiPay, FakeDriverRepo, FakePaymentRepo

pytestmark = pytest.mark.unit


# --- ticket 146 ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"), [("64202.50", 64202), ("64202.99", 64202), ("64202", 64202), ("0.9", 0)]
)
def test_available_is_rounded_down(value, expected) -> None:
    assert xof_down(value) == Decimal(expected)


def test_a_supplement_typed_with_decimals_is_refused_not_rounded() -> None:
    with pytest.raises(ApiError) as excinfo:
        _supplement_amount("other", Decimal("500.5"))
    assert excinfo.value.code == "INVALID_SUPPLEMENT_AMOUNT"
    assert excinfo.value.details == {"field": "amount", "reason": "not_whole_francs"}
    assert _supplement_amount("other", Decimal("500")) == Decimal("500")
    assert is_whole_francs(Decimal("500.00")) and not is_whole_francs("500.01")


async def _driver_with_balance(balance: str):
    user_id, driver_id = uuid4(), uuid4()
    repo = FakePaymentRepo()
    wallet = await repo.get_or_create_wallet(driver_id)
    wallet.balance = Decimal(balance)
    service = DriverWalletService(
        payment_repo=repo, driver_repo=FakeDriverRepo(driver_id=driver_id, user_id=user_id),
        diddipay=FakeDiddiPay(uuid4()),
    )
    return service, repo, user_id, driver_id


@pytest.mark.asyncio
async def test_wallet_shows_what_can_be_withdrawn_rounded_down() -> None:
    service, _, user_id, _ = await _driver_with_balance("64202.50")  # an old row with decimals
    wallet = await service.get_wallet(driver_user_id=user_id)
    assert wallet["available_balance"] == 64202
    assert wallet["balance"] == 64203  # the balance itself: nearest, halves up


# --- ticket 149 ---------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_driver_who_owes_money_can_pay_more_and_keeps_the_rest(monkeypatch) -> None:
    """Decision 2026-11-28: debt of 3 000, top-up of 10 000 -> +7 000, usable and withdrawable."""
    monkeypatch.setattr(wallet_module.settings, "driver_min_balance", 1000)
    service, repo, user_id, driver_id = await _driver_with_balance("0")
    await repo.record_ledger_entry_once(DriverLedgerEntry(
        id=DriverLedgerEntry.new_id(), driver_id=driver_id, amount=Decimal("3000"), currency="XOF",
        direction=WalletEntryDirection.DEBIT, entry_type=WalletEntryType.PLATFORM_COMMISSION,
        status=WalletEntryStatus.CONFIRMED, reference_type="ride", reference_id=uuid4(),
        description="Commission DiddiGo sur course cash", created_at=datetime.now(UTC),
    ))
    before = await service.get_wallet(driver_user_id=user_id)
    assert before["balance"] == -3000 and before["can_go_online"] is False

    created = await service.create_topup(
        driver_user_id=user_id, amount=Decimal("10000"), method="mobile_money",
        customer_email="driver@example.com", mobile_money_network="orange", customer_phone="+2250707000000",
    )
    topup = repo.topups[next(iter(repo.topups))]
    assert int(topup.amount) == 10000  # no cap at the debt
    topup.status = TopupStatus.SUCCEEDED
    await service.credit_topup(topup)
    await service.credit_topup(topup)  # a replayed callback credits once

    after = await service.get_wallet(driver_user_id=user_id)
    assert after["balance"] == 7000
    assert after["available_balance"] == 7000
    assert after["can_go_online"] is True
    ledger = await service.get_ledger(driver_user_id=user_id)
    types = [(line["type"], line["direction"], line["amount"]) for line in ledger["data"]]
    assert ("platform_commission", "debit", 3000) in types
    assert ("topup", "credit", 10000) in types
    assert created["amount"] == 10000
