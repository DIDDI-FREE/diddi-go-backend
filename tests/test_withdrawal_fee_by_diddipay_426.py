"""Ticket 426: the withdrawal fee can come from DiddiPay (`fee-quote`), behind a switch (off by default)."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import UUID

import pytest

from app_base.core.errors import ApiError
from app_base.core.settings import settings
from app_base.main import app
from app_base.modules.payment.application.withdrawal_fees import payout_amount_matches
from tests.test_driver_withdrawals import PayoutGateway, _credit_wallet, _verified_withdrawal_payload

DESTINATION = {"type": "mobile_money", "phone": "+2250700000000", "network": "mtn"}


class FeeGateway(PayoutGateway):
    """DiddiPay as the new contract describes it: the quote says the fee, the payout keeps the gross `amount`."""

    def __init__(self, *, fee: int = 100, quote_error: ApiError | None = None, payout_error: ApiError | None = None,
                 answer: dict | None = None) -> None:
        super().__init__("succeeded")
        self.fee, self.quote_error, self.payout_error, self.answer = fee, quote_error, payout_error, answer
        self.quoted: list[int] = []

    async def payout_fee_quote(self, amount, currency="XOF"):
        self.quoted.append(amount)
        if self.quote_error:
            raise self.quote_error
        return self.answer or {"amount": amount, "fee": self.fee, "net_amount": amount - self.fee, "currency": currency}

    async def create_payout(self, payload, *, idempotency_key):
        if self.payout_error:
            self.created = payload
            raise self.payout_error
        return await super().create_payout(payload, idempotency_key=idempotency_key)


async def _setup(client, driver, monkeypatch, gateway, *, by_diddipay: bool, own_fee: int = 0) -> UUID:
    monkeypatch.setattr(settings, "driver_withdrawal_fee_by_diddipay", by_diddipay)
    monkeypatch.setattr(settings, "driver_withdrawal_fee_xof", own_fee)
    wallet = (await client.get("/v1/drivers/me/wallet", headers=driver)).json()
    await _credit_wallet(UUID(wallet["driver_id"]), 5_000)
    app.state.diddipay = gateway
    return UUID(wallet["driver_id"])


async def _quote(client, driver, amount: int = 5_000):
    return await client.post("/v1/drivers/me/wallet/withdrawals/quote", json={"amount": amount}, headers=driver)


async def _withdraw(client, driver, quote_id: str):
    return await client.post(
        "/v1/drivers/me/wallet/withdrawals",
        json=await _verified_withdrawal_payload(client, driver, quote_id, DESTINATION),
        headers=driver,
    )


@pytest.mark.asyncio
async def test_switch_off_keeps_the_own_fee_and_sends_the_net_amount(client, driver, monkeypatch) -> None:
    gateway = FeeGateway()
    await _setup(client, driver, monkeypatch, gateway, by_diddipay=False, own_fee=100)

    quote = await _quote(client, driver)
    response = await _withdraw(client, driver, quote.json()["quote_id"])

    assert (quote.json()["fees"], quote.json()["net_amount"]) == (100, 4_900)
    assert response.status_code == 201, response.text
    assert gateway.quoted == []  # DiddiPay is not asked
    assert gateway.created["amount"] == 4_900 and "expected_fee" not in gateway.created


@pytest.mark.asyncio
async def test_switch_on_the_fee_is_diddipays_and_the_payout_sends_the_gross_amount(
    client, driver, monkeypatch,
) -> None:
    gateway = FeeGateway(fee=100)
    await _setup(client, driver, monkeypatch, gateway, by_diddipay=True, own_fee=300)  # own fee is ignored

    quote = await _quote(client, driver)
    response = await _withdraw(client, driver, quote.json()["quote_id"])

    assert (quote.json()["fees"], quote.json()["net_amount"]) == (100, 4_900)
    assert gateway.quoted == [5_000]
    assert response.status_code == 201, response.text
    assert response.json()["status"] == "succeeded"
    assert gateway.created["amount"] == 5_000 and gateway.created["expected_fee"] == 100
    wallet = (await client.get("/v1/drivers/me/wallet", headers=driver)).json()
    assert wallet["balance"] == 0  # the gross amount left the wallet


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "gateway",
    [
        FeeGateway(quote_error=ApiError(404, "NOT_FOUND", "no route")),
        FeeGateway(quote_error=ApiError(503, "PAYMENT_PROVIDER_UNAVAILABLE", "down")),
        FeeGateway(answer={"amount": 5_000}),  # no fee, no net_amount
        FeeGateway(answer={"amount": 5_000, "fee": 100, "net_amount": 4_000}),  # does not add up
        FeeGateway(answer={"amount": 5_000, "fee": -5, "net_amount": 5_005}),
    ],
)
async def test_switch_on_without_a_reliable_fee_there_is_no_quote(client, driver, monkeypatch, gateway) -> None:
    await _setup(client, driver, monkeypatch, gateway, by_diddipay=True)

    quote = await _quote(client, driver)

    assert quote.status_code == 502, quote.text
    assert quote.json()["error"]["code"] == "WITHDRAWAL_FEE_UNAVAILABLE"
    wallet = (await client.get("/v1/drivers/me/wallet", headers=driver)).json()
    assert wallet["balance"] == 5_000


@pytest.mark.asyncio
async def test_switch_on_a_fee_that_eats_the_amount_is_refused(client, driver, monkeypatch) -> None:
    await _setup(client, driver, monkeypatch, FeeGateway(fee=5_000), by_diddipay=True)

    quote = await _quote(client, driver)

    assert quote.status_code == 422, quote.text


@pytest.mark.asyncio
async def test_a_fee_that_changed_since_the_quote_is_refused_and_the_reserve_goes_back(
    client, driver, monkeypatch,
) -> None:
    changed = ApiError(
        409, "PAYOUT_FEE_CHANGED", "refused",
        {"provider": "diddipay", "response": {"error": {"code": "PAYOUT_FEE_CHANGED",
                                                       "details": {"expected_fee": 100, "fee": 150}}}},
    )
    gateway = FeeGateway(fee=100, payout_error=changed)
    await _setup(client, driver, monkeypatch, gateway, by_diddipay=True)

    quote = await _quote(client, driver)
    response = await _withdraw(client, driver, quote.json()["quote_id"])

    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["code"] == "PAYOUT_FEE_CHANGED"
    assert (error["details"]["expected_fee"], error["details"]["fee"]) == (100, 150)
    wallet = (await client.get("/v1/drivers/me/wallet", headers=driver)).json()
    assert wallet["balance"] == 5_000  # nothing was taken


@pytest.mark.unit
@pytest.mark.parametrize(
    ("echoed", "expected"),
    [(4_900, True), (5_000, True), (4_000, False), (None, False)],
)
def test_the_amount_check_accepts_the_net_or_the_gross_amount_only(echoed, expected) -> None:
    withdrawal = SimpleNamespace(net_amount=4_900, amount=5_000)

    assert payout_amount_matches({"amount": echoed}, withdrawal) is expected


@pytest.mark.unit
def test_the_switch_is_off_by_default() -> None:
    from app_base.core.settings import Settings

    assert Settings(_env_file=None).driver_withdrawal_fee_by_diddipay is False
