"""Driver withdrawal fee: DiddiGo's own, or DiddiPay's behind a switch (ticket 426). The settings are passed in
(this layer does not read them).

DiddiPay owns payout fees (rule per S2S client, `fee-quote` route). While `DRIVER_WITHDRAWAL_FEE_BY_DIDDIPAY` is
off (default) nothing here changes today's behaviour: the own fee `DRIVER_WITHDRAWAL_FEE_XOF`, the net amount sent.
Once validated, the own fee and the switch are removed.
"""

from __future__ import annotations

from decimal import Decimal

from app_base.core.errors import ApiError
from app_base.core.money import xof_int
from app_base.core.observability import log_event

# DiddiPay refusals when the fee changed since the quote.
FEE_REFUSAL_CODES = frozenset({"PAYOUT_FEE_CHANGED", "PAYOUT_AMOUNT_BELOW_FEE"})


async def withdrawal_fee(diddipay, amount: Decimal, *, by_diddipay: bool, own_fee: int) -> Decimal:
    """The fee shown on a withdrawal quote: ours (switch off) or DiddiPay's `fee-quote` (switch on).

    With the switch on, no reliable answer means no quote (`502 WITHDRAWAL_FEE_UNAVAILABLE`), never a made-up fee."""
    if not by_diddipay:
        return Decimal(own_fee)
    unavailable = ApiError(
        502,
        "WITHDRAWAL_FEE_UNAVAILABLE",
        "Les frais de retrait ne sont pas disponibles pour le moment, reessayez plus tard.",
    )
    try:
        answer = await diddipay.payout_fee_quote(xof_int(amount), "XOF")
        fee, net = answer["fee"], answer["net_amount"]
    except ApiError as exc:
        log_event("withdrawal.fee_quote.failed", level="error", provider_status=exc.status_code, code=exc.code)
        raise unavailable from exc
    except (KeyError, TypeError, ValueError) as exc:
        log_event("withdrawal.fee_quote.invalid", level="error", reason="missing_fee_or_net_amount")
        raise unavailable from exc
    if not (isinstance(fee, int) and isinstance(net, int)) or fee < 0 or net != xof_int(amount) - fee:
        log_event("withdrawal.fee_quote.invalid", level="error", reason="inconsistent_answer")
        raise unavailable
    return Decimal(fee)


def payout_request(withdrawal, driver_id, *, by_diddipay: bool) -> dict:
    """The body of the DiddiPay payout. Switch on: the gross amount (what leaves the wallet) and the fee the driver
    was shown, DiddiPay sends gross - fee to the beneficiary. Switch off: our net amount, as before."""
    request = {
        "business_reference": withdrawal.business_reference,
        "beneficiary_reference": withdrawal.beneficiary_reference,
        "beneficiary_destination": withdrawal.beneficiary_destination,
        "amount": xof_int(withdrawal.amount if by_diddipay else withdrawal.net_amount),
        "currency": withdrawal.currency,
        "metadata": {
            "driver_id": str(driver_id),
            "withdrawal_id": str(withdrawal.id),
            "quote_id": str(withdrawal.quote_id),
            "fees_xof": xof_int(withdrawal.fees),
        },
    }
    if by_diddipay:
        request["expected_fee"] = xof_int(withdrawal.fees)
    return request


def fee_refusal(exc: ApiError) -> ApiError:
    """DiddiPay refused because the fee changed: a clear message and its `{expected_fee, fee}` details."""
    body = exc.details.get("response") if isinstance(exc.details, dict) else None
    error = body.get("error") if isinstance(body, dict) else None
    return ApiError(
        exc.status_code,
        exc.code,
        "Les frais de retrait ont change : demandez un nouveau devis.",
        error.get("details") if isinstance(error, dict) else None,
    )


def payout_amount_matches(payout: dict, withdrawal) -> bool:
    """The amount DiddiPay echoes is what we sent: our net amount (own fee) or the gross amount (fee by DiddiPay).
    Both are accepted so a payout created before the switch is flipped still reconciles."""
    return int(payout.get("amount") or -1) in {xof_int(withdrawal.net_amount), xof_int(withdrawal.amount)}
