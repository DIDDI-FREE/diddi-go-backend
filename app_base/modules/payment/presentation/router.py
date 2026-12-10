"""Payment router — `/v1/payments/*` endpoints per API contract §3.

`/payments/{ride_id}/confirm-cash` is driver-only — gated via
`require_role("driver")` from the auth dep module.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app_base.core.auth_deps import get_current_user, require_business_driver, require_role
from app_base.core.deps import (
    driver_wallet_service,
    passenger_debt_command_store,
    payment_return_context_store,
    payment_service,
    session_dep,
)
from app_base.core.errors import ApiError
from app_base.core.s2s_command_store import S2SCommandStore
from app_base.modules.auth.infra.models import UserModel
from app_base.modules.payment.application.return_contexts import PaymentReturnContextStore
from app_base.modules.payment.application.services import PaymentService
from app_base.modules.payment.application.wallet_service import DriverWalletService
from app_base.modules.payment.presentation.schemas import (
    CashConfirmationRequest,
    DriverEarningsResponse,
    DriverTopupRequest,
    DriverWithdrawalQuoteRequest,
    DriverWithdrawalQuoteResponse,
    DriverWithdrawalRequest,
    DriverWithdrawalResponse,
    DriverWithdrawalVerificationRequest,
    DriverWithdrawalVerificationResponse,
    PassengerDebtListResponse,
    PassengerDebtPaymentPreparationResponse,
    PassengerDebtResponse,
    PaymentPreparationRequest,
)
from app_base.modules.ride.domain.entities import DriverProfile
from app_base.modules.ride.presentation.websocket import manager

router = APIRouter(prefix="/payments", tags=["payment"])
passenger_debt_router = APIRouter(prefix="/passenger/debts", tags=["passenger-debts"])
wallet_router = APIRouter(prefix="/drivers/me/wallet", tags=["driver-wallet"])
admin_wallet_router = APIRouter(prefix="/admin/drivers", tags=["admin-driver-wallet"])
admin_payment_router = APIRouter(prefix="/admin/payments", tags=["admin-payment"])
internal_router = APIRouter(prefix="/internal/webhooks", tags=["internal-webhooks"])
return_router = APIRouter(tags=["payment-return"])


@router.post("/{ride_id}/prepare")
async def prepare_payment(
    ride_id: UUID,
    payload: PaymentPreparationRequest,
    service: PaymentService = Depends(payment_service),
    current_user: UserModel = Depends(get_current_user),
) -> dict:
    return await service.prepare_payment(
        ride_id,
        payload.method,
        payer_user_id=current_user.id,
        customer_email=payload.customer_email,
        customer_phone=payload.customer_phone or current_user.phone,
        mobile_money_network=payload.mobile_money_network,
    )


@router.post("/{ride_id}/confirm-cash")
async def confirm_cash(
    ride_id: UUID,
    payload: CashConfirmationRequest,
    service: PaymentService = Depends(payment_service),
    current_user: UserModel = Depends(get_current_user),
    driver_profile: DriverProfile | None = Depends(require_business_driver),
) -> dict:
    if driver_profile is None:
        raise ApiError(403, "DRIVER_PROFILE_REQUIRED", "Un profil chauffeur est requis pour encaisser.")
    result = await service.confirm_cash(
        ride_id,
        Decimal(payload.amount_collected),
        collected_by=driver_profile.id,
    )
    await manager.broadcast_wallet_changed(current_user.id, "cash_confirmed")
    return result


@router.get("/{ride_id}")
async def get_payment(
    ride_id: UUID,
    service: PaymentService = Depends(payment_service),
    current_user: UserModel = Depends(get_current_user),
) -> dict:
    return await service.get_payment(ride_id, actor_user_id=current_user.id, actor_role=current_user.role)


@passenger_debt_router.get("", response_model=PassengerDebtListResponse)
async def list_passenger_debts(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    service: PaymentService = Depends(payment_service),
    current_user: UserModel = Depends(get_current_user),
) -> dict:
    return await service.list_passenger_debts(current_user.id, page=page, page_size=page_size)


@passenger_debt_router.get("/{debt_id}", response_model=PassengerDebtResponse)
async def get_passenger_debt(
    debt_id: UUID,
    service: PaymentService = Depends(payment_service),
    current_user: UserModel = Depends(get_current_user),
) -> dict:
    return await service.get_passenger_debt(debt_id, passenger_user_id=current_user.id)


@passenger_debt_router.post("/{debt_id}/mobile-money/prepare", response_model=PassengerDebtPaymentPreparationResponse)
async def prepare_passenger_debt_mobile_money(
    debt_id: UUID,
    payload: PaymentPreparationRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", min_length=8, max_length=160),
    service: PaymentService = Depends(payment_service),
    current_user: UserModel = Depends(get_current_user),
    commands: S2SCommandStore = Depends(passenger_debt_command_store),
) -> dict:
    if payload.method != "mobile_money" or payload.mobile_money_network is None:
        raise ApiError(422, "VALIDATION_ERROR", "Un reseau Mobile Money est requis pour regler une dette.")
    reservation = None
    if idempotency_key:
        reservation = await commands.reserve(
            client_id=f"user:{current_user.id}",
            idempotency_key=idempotency_key,
            payload={
                "action": "mobile_money_prepare",
                "debt_id": str(debt_id),
                "network": payload.mobile_money_network,
            },
        )
        if reservation.cached_response is not None:
            return reservation.cached_response
    try:
        result = await service.prepare_passenger_debt_payment(
            debt_id,
            passenger_user_id=current_user.id,
            customer_email=payload.customer_email,
            customer_phone=payload.customer_phone or current_user.phone,
            mobile_money_network=payload.mobile_money_network,
        )
    except Exception:
        if reservation is not None:
            await commands.release(reservation)
        raise
    if reservation is not None:
        await commands.complete(reservation, result)
    return result


@passenger_debt_router.post("/{debt_id}/cash-request", response_model=PassengerDebtResponse)
async def request_passenger_debt_cash_settlement(
    debt_id: UUID,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", min_length=8, max_length=160),
    service: PaymentService = Depends(payment_service),
    current_user: UserModel = Depends(get_current_user),
    commands: S2SCommandStore = Depends(passenger_debt_command_store),
) -> dict:
    reservation = None
    if idempotency_key:
        reservation = await commands.reserve(
            client_id=f"user:{current_user.id}",
            idempotency_key=idempotency_key,
            payload={"action": "cash_request", "debt_id": str(debt_id)},
        )
        if reservation.cached_response is not None:
            return reservation.cached_response
    try:
        result = await service.request_passenger_debt_cash_settlement(debt_id, passenger_user_id=current_user.id)
    except Exception:
        if reservation is not None:
            await commands.release(reservation)
        raise
    if reservation is not None:
        await commands.complete(reservation, result)
    return result


@passenger_debt_router.post("/{debt_id}/confirm-cash", response_model=PassengerDebtResponse)
async def confirm_passenger_debt_cash_settlement(
    debt_id: UUID,
    service: PaymentService = Depends(payment_service),
    driver_profile: DriverProfile | None = Depends(require_business_driver),
) -> dict:
    if driver_profile is None:
        raise ApiError(403, "DRIVER_PROFILE_REQUIRED", "Un profil chauffeur est requis pour confirmer.")
    return await service.confirm_passenger_debt_cash_settlement(debt_id, driver_id=driver_profile.id)


@wallet_router.get("")
async def get_my_wallet(
    service: DriverWalletService = Depends(driver_wallet_service),
    current_user: UserModel = Depends(get_current_user),
    _driver_profile: DriverProfile | None = Depends(require_business_driver),
) -> dict:
    return await service.get_wallet(driver_user_id=current_user.id)


@wallet_router.get("/ledger")
async def get_my_ledger(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    service: DriverWalletService = Depends(driver_wallet_service),
    current_user: UserModel = Depends(get_current_user),
    _driver_profile: DriverProfile | None = Depends(require_business_driver),
) -> dict:
    return await service.get_ledger(driver_user_id=current_user.id, page=page, page_size=page_size)


@wallet_router.get("/earnings", response_model=DriverEarningsResponse)
async def get_my_earnings(
    period: Literal["day", "week", "month"] = Query(default="day"),
    from_date: date = Query(alias="from"),
    to_date: date = Query(alias="to"),
    service: DriverWalletService = Depends(driver_wallet_service),
    current_user: UserModel = Depends(get_current_user),
    _driver_profile: DriverProfile | None = Depends(require_business_driver),
) -> dict:
    return await service.get_earnings(
        driver_user_id=current_user.id,
        period=period,
        from_date=from_date,
        to_date=to_date,
    )


@wallet_router.post("/topups", status_code=201)
async def create_driver_topup(
    payload: DriverTopupRequest,
    service: DriverWalletService = Depends(driver_wallet_service),
    current_user: UserModel = Depends(get_current_user),
    _driver_profile: DriverProfile | None = Depends(require_business_driver),
) -> dict:
    return await service.create_topup(
        driver_user_id=current_user.id,
        amount=Decimal(payload.amount),
        method=payload.method,
        customer_email=payload.customer_email,
        customer_phone=payload.customer_phone or current_user.phone,
        mobile_money_network=payload.mobile_money_network,
    )


@wallet_router.get("/topups/{topup_id}")
async def get_driver_topup(
    topup_id: UUID,
    service: DriverWalletService = Depends(driver_wallet_service),
    current_user: UserModel = Depends(get_current_user),
    _driver_profile: DriverProfile | None = Depends(require_business_driver),
) -> dict:
    return await service.get_topup(driver_user_id=current_user.id, topup_id=topup_id)


@wallet_router.post("/withdrawals/quote", response_model=DriverWithdrawalQuoteResponse)
async def quote_driver_withdrawal(
    payload: DriverWithdrawalQuoteRequest,
    service: DriverWalletService = Depends(driver_wallet_service),
    current_user: UserModel = Depends(get_current_user),
    _driver_profile: DriverProfile | None = Depends(require_business_driver),
) -> dict:
    return await service.quote_withdrawal(driver_user_id=current_user.id, amount=Decimal(payload.amount))


@wallet_router.post("/withdrawals", status_code=201, response_model=DriverWithdrawalResponse)
async def request_driver_withdrawal(
    payload: DriverWithdrawalRequest,
    service: DriverWalletService = Depends(driver_wallet_service),
    current_user: UserModel = Depends(get_current_user),
    _driver_profile: DriverProfile | None = Depends(require_business_driver),
) -> dict:
    return await service.request_withdrawal(
        driver_user_id=current_user.id,
        quote_id=payload.quote_id,
        beneficiary_reference=payload.beneficiary_reference,
        beneficiary_destination=payload.beneficiary_destination.model_dump(),
        verification_id=payload.verification_id,
        verification_code=payload.verification_code,
        profile_phone=current_user.phone,
    )


@wallet_router.post("/withdrawals/verification/request", response_model=DriverWithdrawalVerificationResponse)
async def request_driver_withdrawal_verification(
    payload: DriverWithdrawalVerificationRequest,
    service: DriverWalletService = Depends(driver_wallet_service),
    current_user: UserModel = Depends(get_current_user),
    _driver_profile: DriverProfile | None = Depends(require_business_driver),
) -> dict:
    """Send a transaction OTP to the driver's identity phone before a payout."""
    return await service.request_withdrawal_verification(
        driver_user_id=current_user.id,
        profile_phone=current_user.phone,
        beneficiary_destination=payload.beneficiary_destination.model_dump(),
    )


@wallet_router.get("/withdrawals", response_model=dict)
async def list_driver_withdrawals(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    service: DriverWalletService = Depends(driver_wallet_service),
    current_user: UserModel = Depends(get_current_user),
    _driver_profile: DriverProfile | None = Depends(require_business_driver),
) -> dict:
    return await service.list_withdrawals(driver_user_id=current_user.id, page=page, page_size=page_size)


@wallet_router.get("/withdrawals/{withdrawal_id}", response_model=DriverWithdrawalResponse)
async def get_driver_withdrawal(
    withdrawal_id: UUID,
    service: DriverWalletService = Depends(driver_wallet_service),
    current_user: UserModel = Depends(get_current_user),
    _driver_profile: DriverProfile | None = Depends(require_business_driver),
) -> dict:
    return await service.get_withdrawal(driver_user_id=current_user.id, withdrawal_id=withdrawal_id)


@admin_wallet_router.get("/{driver_id}/wallet")
async def admin_get_driver_wallet(
    driver_id: UUID,
    service: DriverWalletService = Depends(driver_wallet_service),
    _current_user: UserModel = Depends(require_role("admin")),
) -> dict:
    return await service.admin_get_wallet(driver_id)


@admin_wallet_router.get("/{driver_id}/wallet/ledger")
async def admin_get_driver_ledger(
    driver_id: UUID,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    service: DriverWalletService = Depends(driver_wallet_service),
    _current_user: UserModel = Depends(require_role("admin")),
) -> dict:
    return await service.admin_get_ledger(driver_id, page=page, page_size=page_size)


@admin_wallet_router.get("/{driver_id}/wallet/withdrawals")
async def admin_list_driver_withdrawals(
    driver_id: UUID,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    service: DriverWalletService = Depends(driver_wallet_service),
    _current_user: UserModel = Depends(require_role("admin")),
) -> dict:
    return await service.admin_list_withdrawals(driver_id, page=page, page_size=page_size)


@admin_payment_router.post("/reconcile")
async def reconcile_pending_payments(
    limit: int | None = Query(default=None, ge=1, le=500),
    service: PaymentService = Depends(payment_service),
    session: AsyncSession = Depends(session_dep),
    _current_user: UserModel = Depends(require_role("admin")),
) -> dict:
    """Force a DiddiPay reconciliation sweep instead of waiting for the timer."""
    report = await service.reconcile_pending(limit=limit)
    await session.commit()
    return report.as_dict()


@admin_payment_router.post("/rides/{ride_id}/reconcile")
async def reconcile_ride_payment(
    ride_id: UUID,
    service: PaymentService = Depends(payment_service),
    session: AsyncSession = Depends(session_dep),
    _current_user: UserModel = Depends(require_role("admin")),
) -> dict:
    report = await service.reconcile_transaction(ride_id)
    await session.commit()
    return report.as_dict()


@admin_payment_router.post("/rides/{ride_id}/reconcile-rewards")
async def reconcile_ride_rewards(
    ride_id: UUID,
    service: PaymentService = Depends(payment_service),
    session: AsyncSession = Depends(session_dep),
    _current_user: UserModel = Depends(require_role("admin")),
) -> dict:
    result = await service.reconcile_rewards(ride_id)
    await session.commit()
    return result


@admin_payment_router.post("/topups/{topup_id}/reconcile")
async def reconcile_driver_topup(
    topup_id: UUID,
    service: PaymentService = Depends(payment_service),
    session: AsyncSession = Depends(session_dep),
    _current_user: UserModel = Depends(require_role("admin")),
) -> dict:
    report = await service.reconcile_topup(topup_id)
    await session.commit()
    return report.as_dict()


@admin_payment_router.post("/withdrawals/{withdrawal_id}/reconcile")
async def reconcile_driver_withdrawal(
    withdrawal_id: UUID,
    service: DriverWalletService = Depends(driver_wallet_service),
    _current_user: UserModel = Depends(require_role("admin")),
) -> dict:
    return await service.reconcile_withdrawal(withdrawal_id)


@admin_payment_router.get("/withdrawals/{withdrawal_id}", response_model=DriverWithdrawalResponse)
async def admin_get_driver_withdrawal(
    withdrawal_id: UUID,
    service: DriverWalletService = Depends(driver_wallet_service),
    _current_user: UserModel = Depends(require_role("admin")),
) -> dict:
    return await service.admin_get_withdrawal(withdrawal_id)


@internal_router.post("/diddipay", status_code=204)
async def diddipay_webhook(
    request: Request,
    response: Response,
    service: PaymentService = Depends(payment_service),
    event_id: str | None = Header(default=None, alias="X-DiddiPay-Event-ID"),
    signature: str | None = Header(default=None, alias="X-DiddiPay-Signature"),
) -> Response:
    result = await service.apply_diddipay_webhook(
        raw_body=await request.body(),
        event_id_header=event_id,
        signature=signature,
    )
    # The injected Response starts with no status code; returning it as-is made
    # the request crash after processing (500 sent to DiddiPay, event dead-lettered).
    response.status_code = 200 if result["status"] == "duplicate" else 204
    return response


@return_router.get("/payments/return", response_class=HTMLResponse)
@return_router.get("/wallet/return", response_class=HTMLResponse)
async def payment_browser_return(
    request: Request,
    trxref: str | None = None,
    reference: str | None = None,
    context: str | None = None,
    return_context: str | None = None,
    contexts: PaymentReturnContextStore = Depends(payment_return_context_store),
) -> str:
    """Browser landing page after provider checkout.

    This is deliberately not a payment confirmation endpoint. Paystack/DiddiPay
    may redirect a browser here before the signed server callback is processed,
    so the application must still poll DiddiGo for the authoritative status.
    """
    expected_surface = "pro" if request.url.path == "/wallet/return" else "consumer"
    token = return_context or context  # DiddiPay return_target gives ?return_context=, legacy callback_url ?context=
    verified = await contexts.consume(token, expected_surface=expected_surface) if token else None
    escaped_reference = (reference or trxref or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    title = "Retour paiement DiddiGo" if verified else "Lien de retour invalide"
    message = (
        "Le paiement est en cours de verification."
        if verified
        else "Ce lien est invalide, expire ou a deja ete utilise."
    )
    return f"""<!doctype html>
<html lang="fr">
  <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>DiddiGo - Paiement</title>
    <style>
      body {{ font-family: sans-serif; margin: 0; padding: 32px; background: #f8fafc; color: #0f172a; }}
      main {{
        max-width: 520px; margin: 10vh auto; background: white;
        border-radius: 20px; padding: 28px;
        box-shadow: 0 24px 70px rgba(15, 23, 42, 0.12);
      }}
      h1 {{ margin-top: 0; font-size: 24px; }}
      p {{ line-height: 1.5; }}
      code {{ background: #e2e8f0; padding: 3px 6px; border-radius: 6px; }}
    </style>
  </head>
  <body>
    <main>
      <h1>{title}</h1>
      <p>{message}</p>
      <p>Vous pouvez revenir dans l'application. Elle va relire DiddiGo pour confirmer le statut final.</p>
      <p>Reference: <code>{escaped_reference or "non fournie"}</code></p>
    </main>
  </body>
</html>"""
