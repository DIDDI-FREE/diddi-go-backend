"""Driver wallet use cases for DiddiGo commercial V1."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from hashlib import sha256
from secrets import randbelow
from uuid import UUID

from app_base.core.error_codes import ErrorCode
from app_base.core.errors import ApiError
from app_base.core.money import xof, xof_down, xof_int
from app_base.core.observability import log_event
from app_base.core.settings import settings
from app_base.modules.payment.application.phone import e164_phone
from app_base.modules.payment.application.return_contexts import PaymentReturnContextStore, return_fields
from app_base.modules.payment.domain.entities import (
    DriverLedgerEntry,
    DriverTopup,
    DriverWithdrawal,
    DriverWithdrawalQuote,
    DriverWithdrawalVerification,
    PaymentMethod,
    PaymentStatus,
    TopupStatus,
    WalletEntryDirection,
    WalletEntryStatus,
    WalletEntryType,
    WithdrawalStatus,
)
from app_base.modules.payment.domain.interfaces import PaymentRepository
from app_base.modules.payment.infra.diddipay_client import DiddiPayClient
from app_base.modules.ride.domain.entities import Ride
from app_base.modules.ride.domain.interfaces import DriverProfileRepository
from app_base.shared_kernel.contracts.sms import SmsProvider

MOBILE_MONEY_NETWORKS = ("orange", "wave", "mtn", "moov")


@dataclass
class DriverWalletService:
    payment_repo: PaymentRepository
    driver_repo: DriverProfileRepository
    diddipay: DiddiPayClient | None = None
    return_contexts: PaymentReturnContextStore | None = None
    sms: SmsProvider | None = None

    async def get_wallet(self, *, driver_user_id: UUID) -> dict:
        driver_id = await self._driver_id_for_user(driver_user_id)
        wallet = await self.payment_repo.get_or_create_wallet(driver_id)
        reserved = await self._withdrawal_reserved_total(driver_id)
        return _wallet_payload(
            wallet, min_balance=Decimal(settings.driver_min_balance), reserved=Decimal(reserved)
        )

    async def get_ledger(self, *, driver_user_id: UUID, page: int = 1, page_size: int = 20) -> dict:
        driver_id = await self._driver_id_for_user(driver_user_id)
        await self.payment_repo.get_or_create_wallet(driver_id)
        entries, total = await self.payment_repo.list_ledger_entries(driver_id, page=page, page_size=page_size)
        return {
            "data": [_ledger_payload(entry) for entry in entries],
            "pagination": {"page": page, "page_size": page_size, "total": total},
        }

    async def get_earnings(
        self,
        *,
        driver_user_id: UUID,
        period: str,
        from_date: date,
        to_date: date,
    ) -> dict:
        if period not in {"day", "week", "month"}:
            raise ApiError(422, "INVALID_EARNINGS_PERIOD", "La granularite demandee est invalide.")
        if from_date > to_date:
            raise ApiError(422, "INVALID_EARNINGS_PERIOD", "La date de debut doit preceder la date de fin.")
        if (to_date - from_date).days > 365:
            raise ApiError(422, "INVALID_EARNINGS_PERIOD", "La periode ne peut pas depasser 366 jours.")

        driver_id = await self._driver_id_for_user(driver_user_id)
        rows = await self.payment_repo.summarize_driver_earnings(
            driver_id,
            period=period,
            start=_abidjan_start(from_date),
            end=_abidjan_start(to_date + timedelta(days=1)),
        )
        wallet = await self.payment_repo.get_or_create_wallet(driver_id)
        buckets = [_earnings_bucket_payload(row) for row in rows]
        return {
            "timezone": "Africa/Abidjan",
            "period": period,
            "from_date": from_date,
            "to_date": to_date,
            "currency": wallet.currency,
            "summary": {
                "ride_earnings_xof": sum(row["ride_earnings_xof"] for row in buckets),
                "platform_commissions_xof": sum(row["platform_commissions_xof"] for row in buckets),
                "withdrawals_succeeded_xof": sum(row["withdrawals_succeeded_xof"] for row in buckets),
                "pending_or_disputed_xof": sum(row["pending_or_disputed_xof"] for row in buckets),
                "bonuses_xof": sum(row["bonuses_xof"] for row in buckets),
                "available_balance_xof": int(xof_down(wallet.balance)),
            },
            "buckets": buckets,
        }

    async def admin_get_wallet(self, driver_id: UUID) -> dict:
        await self._require_driver(driver_id)
        wallet = await self.payment_repo.get_or_create_wallet(driver_id)
        reserved = await self._withdrawal_reserved_total(driver_id)
        return _wallet_payload(
            wallet, min_balance=Decimal(settings.driver_min_balance), reserved=Decimal(reserved)
        )

    async def admin_get_ledger(self, driver_id: UUID, *, page: int = 1, page_size: int = 20) -> dict:
        await self._require_driver(driver_id)
        await self.payment_repo.get_or_create_wallet(driver_id)
        entries, total = await self.payment_repo.list_ledger_entries(driver_id, page=page, page_size=page_size)
        return {
            "driver_id": str(driver_id),
            "data": [_ledger_payload(entry) for entry in entries],
            "pagination": {"page": page, "page_size": page_size, "total": total},
        }

    async def ensure_driver_can_go_online(self, driver_id: UUID) -> None:
        eligibility = await self.get_online_eligibility(driver_id)
        if not eligibility["eligible"]:
            raise ApiError(
                403,
                ErrorCode.DRIVER_BALANCE_TOO_LOW,
                "Solde chauffeur insuffisant pour passer en ligne.",
                {
                    "balance": eligibility["balance"],
                    "min_balance": eligibility["min_balance"],
                    "currency": eligibility["currency"],
                },
            )

    async def get_online_eligibility(self, driver_id: UUID) -> dict:
        min_balance = Decimal(settings.driver_min_balance)
        wallet = await self.payment_repo.get_or_create_wallet(driver_id)
        return {
            "eligible": wallet.balance >= min_balance,
            "balance": xof_int(wallet.balance),
            "min_balance": xof_int(min_balance),
            "currency": wallet.currency,
        }

    async def create_topup(
        self,
        *,
        driver_user_id: UUID,
        amount: Decimal,
        method: str,
        customer_email: str,
        customer_phone: str | None = None,
        mobile_money_network: str | None = None,
    ) -> dict:
        driver_id = await self._driver_id_for_user(driver_user_id)
        if amount <= 0:
            raise ApiError(422, ErrorCode.INVALID_TOPUP_AMOUNT, "Le montant de recharge doit etre positif.")
        try:
            payment_method = PaymentMethod(method)
        except ValueError as exc:
            raise ApiError(422, ErrorCode.INVALID_PAYMENT_METHOD, "Methode de paiement invalide.") from exc
        if payment_method is PaymentMethod.CASH:
            raise ApiError(422, ErrorCode.INVALID_PAYMENT_METHOD, "La recharge cash n'est pas supportee.")
        if not customer_email:
            raise ApiError(
                422,
                ErrorCode.PAYMENT_EMAIL_REQUIRED,
                "Un email client est requis pour initialiser une recharge DiddiPay/Paystack.",
                {"field": "customer_email"},
            )
        # The operator to charge, as for ride payments. The old method "wave" implies "wave".
        # Checked before anything is created: a top-up without it fails at the processor.
        network = "wave" if payment_method is PaymentMethod.WAVE else mobile_money_network
        if network not in MOBILE_MONEY_NETWORKS:
            raise ApiError(
                422,
                ErrorCode.INVALID_PAYMENT_METHOD,
                "Un reseau mobile money valide est requis pour la recharge.",
                {"field": "mobile_money_network", "allowed": list(MOBILE_MONEY_NETWORKS)},
            )
        # The mobile money number to charge: the one the app sends, else the account phone.
        # Without it the processor cannot charge (PawaPay: "customer_phone is required").
        # Without a number, the driver types it on PawaPay's page for orange / mtn / moov
        # (DiddiPay ticket 108); Wave still needs it.
        customer_phone = (customer_phone or "").strip() or None
        if customer_phone is not None and customer_phone.startswith("+000"):
            customer_phone = None  # placeholder phone of an account without one (shadow user)
        if customer_phone is not None:
            customer_phone = e164_phone(customer_phone)  # DiddiPay requires E.164 (ticket 229)
        if customer_phone is None and network not in {"orange", "mtn", "moov"}:
            raise ApiError(
                422,
                ErrorCode.INVALID_PAYMENT_METHOD,
                "Le numero mobile money a debiter est requis pour la recharge.",
                {"field": "customer_phone"},
            )

        topup_id = DriverTopup.new_id()
        idempotency_key = f"diddigo:driver_topup:{topup_id}:v1"
        business_reference = f"diddigo:driver_topup:{topup_id}"
        return_token = None
        return_target = settings.diddigo_pro_return_target or None
        callback_url = None if return_target else _pro_return_url()
        if self.return_contexts:
            return_token = await self.return_contexts.create(
                flow="driver_topup",
                surface="pro",
                user_id=driver_user_id,
                resource_id=topup_id,
            )
            if not return_target:
                callback_url = self.return_contexts.callback_url(callback_url, return_token)
        intent = await (self.diddipay or DiddiPayClient()).create_payment_intent(
            {
                "business_reference": business_reference,
                "amount": xof_int(amount),
                "currency": "XOF",
                "payer_user_id": str(driver_user_id),
                "payee_user_id": None,
                "channel": "mobile_money",
                "network": network,
                "customer_email": customer_email,
                "customer_phone": customer_phone,
                **return_fields(return_target, callback_url, return_token),
                "description": f"Recharge compte chauffeur DiddiGo {driver_id}",
                "metadata": {"driver_id": str(driver_id), "topup_id": str(topup_id)},
            },
            idempotency_key=idempotency_key,
        )
        status = _topup_status_from_payment_status(_payment_status_from_diddipay(str(intent.get("status") or "")))
        payment_intent_id = UUID(str(intent["id"]))
        if self.return_contexts and return_token:
            await self.return_contexts.bind_payment_intent(return_token, payment_intent_id)
        next_action = _next_action_from_intent(intent)
        topup = DriverTopup(
            id=topup_id,
            driver_id=driver_id,
            amount=xof(intent.get("amount") or amount),
            currency=str(intent.get("currency") or "XOF"),
            method=payment_method,
            status=status,
            payment_intent_id=payment_intent_id,
            business_reference=business_reference,
            idempotency_key=idempotency_key,
            provider_status=str(intent.get("status") or status.value),
            provider_next_action=next_action,
            created_at=datetime.now(UTC),
            paid_at=datetime.now(UTC) if status is TopupStatus.SUCCEEDED else None,
        )
        await self.payment_repo.save_topup(topup)
        if status is TopupStatus.SUCCEEDED:
            await self.credit_topup(topup)
        return _topup_payload(topup, next_action=next_action)

    async def quote_withdrawal(self, *, driver_user_id: UUID, amount: Decimal) -> dict:
        driver_id = await self._driver_id_for_user(driver_user_id)
        minimum = Decimal(settings.driver_withdrawal_min_amount_xof)
        fees = Decimal(settings.driver_withdrawal_fee_xof)
        if amount != amount.to_integral_value() or amount < minimum:
            raise ApiError(
                422,
                "INVALID_WITHDRAWAL_AMOUNT",
                f"Le montant doit être un entier en XOF, supérieur ou égal au minimum de {xof_int(minimum)} XOF.",
                {"minimum_amount": xof_int(minimum), "currency": "XOF"},
            )
        if amount <= fees:
            raise ApiError(422, "INVALID_WITHDRAWAL_AMOUNT", "Le montant doit etre superieur aux frais.")
        wallet = await self.payment_repo.get_or_create_wallet(driver_id)
        if xof_down(wallet.balance) < amount:  # what can be withdrawn is rounded down
            raise ApiError(
                409,
                "WITHDRAWAL_BALANCE_INSUFFICIENT",
                "Solde disponible insuffisant.",
                {"available_balance": int(xof_down(wallet.balance)), "requested_amount": xof_int(amount)},
            )
        now = datetime.now(UTC)
        quote = DriverWithdrawalQuote(
            id=DriverWithdrawalQuote.new_id(),
            driver_id=driver_id,
            amount=amount,
            fees=fees,
            net_amount=amount - fees,
            expires_at=now + timedelta(seconds=settings.driver_withdrawal_quote_ttl_seconds),
            created_at=now,
        )
        await self.payment_repo.save_withdrawal_quote(quote)
        await self.payment_repo.commit()
        return {
            "quote_id": str(quote.id),
            "amount": xof_int(quote.amount),
            "fees": xof_int(quote.fees),
            "net_amount": xof_int(quote.net_amount),
            "currency": quote.currency,
            "expires_at": quote.expires_at.isoformat(),
        }

    async def request_withdrawal(
        self,
        *,
        driver_user_id: UUID,
        quote_id: UUID,
        beneficiary_reference: str,
        beneficiary_destination: dict,
        verification_id: UUID,
        verification_code: str,
        profile_phone: str,
    ) -> dict:
        driver_id = await self._driver_id_for_user(driver_user_id)
        if not beneficiary_reference.strip():
            raise ApiError(422, "WITHDRAWAL_BENEFICIARY_REQUIRED", "Le beneficiaire est requis.")
        if not profile_phone:
            raise ApiError(
                409,
                "WITHDRAWAL_PROFILE_PHONE_REQUIRED",
                "Un numero de profil verifie est requis pour confirmer le retrait.",
            )
        existing = await self.payment_repo.find_withdrawal_by_quote_id(quote_id)
        if existing is not None:
            if existing.driver_id != driver_id or existing.beneficiary_destination != beneficiary_destination:
                raise ApiError(409, "WITHDRAWAL_QUOTE_ALREADY_USED", "Ce devis de retrait est deja utilise.")
            return _withdrawal_payload(existing)
        now = datetime.now(UTC)
        try:
            await self.payment_repo.consume_withdrawal_verification(
                verification_id,
                driver_id=driver_id,
                beneficiary_destination=beneficiary_destination,
                code_hash=_otp_hash(verification_code),
                max_attempts=settings.driver_withdrawal_otp_max_attempts,
                now=now,
            )
        except LookupError as exc:
            code = str(exc)
            status = 400
            if code == "WITHDRAWAL_VERIFICATION_NOT_FOUND":
                status = 404
            elif code == "WITHDRAWAL_VERIFICATION_USED":
                status = 409
            elif code == "WITHDRAWAL_VERIFICATION_EXPIRED":
                status = 410
            elif code == "WITHDRAWAL_VERIFICATION_LOCKED":
                status = 429
            raise ApiError(status, code, "Verification du retrait impossible.") from exc
        withdrawal_id = DriverWithdrawal.new_id()
        withdrawal = DriverWithdrawal(
            id=withdrawal_id,
            driver_id=driver_id,
            quote_id=quote_id,
            amount=Decimal("0"),
            fees=Decimal("0"),
            net_amount=Decimal("0"),
            beneficiary_reference=beneficiary_reference.strip(),
            beneficiary_destination=beneficiary_destination,
            business_reference=f"diddigo:driver_withdrawal:{withdrawal_id}",
            idempotency_key=f"diddigo:driver_withdrawal:{withdrawal_id}:v1",
            reserved_at=now,
            created_at=now,
            updated_at=now,
        )
        # The repository owns the locked quote values; load them through the
        # atomic reservation result rather than trusting amounts from a client.
        try:
            withdrawal = await self.payment_repo.reserve_withdrawal_from_quote(withdrawal, now=now)
        except LookupError as exc:
            code = str(exc)
            status = 409 if code in {"WITHDRAWAL_QUOTE_ALREADY_USED", "WITHDRAWAL_BALANCE_INSUFFICIENT"} else 422
            if code == "WITHDRAWAL_QUOTE_NOT_FOUND":
                status = 404
            raise ApiError(status, code, "Impossible de reserver ce retrait.") from exc
        await self.payment_repo.commit()

        try:
            payout = await (self.diddipay or DiddiPayClient()).create_payout(
                {
                    "business_reference": withdrawal.business_reference,
                    "beneficiary_reference": withdrawal.beneficiary_reference,
                    "beneficiary_destination": withdrawal.beneficiary_destination,
                    "amount": xof_int(withdrawal.net_amount),
                    "currency": withdrawal.currency,
                    "metadata": {
                        "driver_id": str(driver_id),
                        "withdrawal_id": str(withdrawal.id),
                        "quote_id": str(withdrawal.quote_id),
                        "fees_xof": xof_int(withdrawal.fees),
                    },
                },
                idempotency_key=withdrawal.idempotency_key or "",
            )
        except ApiError as exc:
            if exc.status_code < 500:
                withdrawal = await self.payment_repo.mark_withdrawal_provider_state(
                    withdrawal.id,
                    status=WithdrawalStatus.FAILED,
                    payout_id=None,
                    provider_status="rejected",
                    failure_code=exc.code,
                    failure_message=exc.message,
                    now=datetime.now(UTC),
                )
                await self.payment_repo.commit()
            raise
        withdrawal = await self.apply_withdrawal_provider_payload(withdrawal, payout)
        await self.payment_repo.commit()
        return _withdrawal_payload(withdrawal)

    async def request_withdrawal_verification(
        self,
        *,
        driver_user_id: UUID,
        profile_phone: str,
        beneficiary_destination: dict,
    ) -> dict:
        """Send a payout-specific OTP to the verified identity phone."""
        driver_id = await self._driver_id_for_user(driver_user_id)
        normalized_phone = profile_phone.strip()
        if not normalized_phone:
            raise ApiError(
                409,
                "WITHDRAWAL_PROFILE_PHONE_REQUIRED",
                "Un numero de profil verifie est requis pour confirmer le retrait.",
            )
        now = datetime.now(UTC)
        latest = await self.payment_repo.find_latest_withdrawal_verification(driver_id)
        if (
            latest is not None
            and latest.consumed_at is None
            and latest.expires_at > now
            and latest.created_at is not None
            and (now - latest.created_at).total_seconds() < settings.driver_withdrawal_otp_retry_seconds
        ):
            raise ApiError(
                429,
                "WITHDRAWAL_VERIFICATION_RATE_LIMITED",
                "Veuillez attendre avant de demander un nouveau code de retrait.",
                {"retry_after_seconds": settings.driver_withdrawal_otp_retry_seconds},
            )
        if self.sms is None:
            raise ApiError(503, "SMS_NOT_CONFIGURED", "La confirmation SMS des retraits est indisponible.")
        code = f"{randbelow(1_000_000):06d}"
        verification = DriverWithdrawalVerification(
            id=DriverWithdrawalVerification.new_id(),
            driver_id=driver_id,
            beneficiary_destination=beneficiary_destination,
            recipient_phone=normalized_phone,
            code_hash=_otp_hash(code),
            expires_at=now + timedelta(seconds=settings.driver_withdrawal_otp_ttl_seconds),
            created_at=now,
        )
        await self.payment_repo.save_withdrawal_verification(verification)
        await self.payment_repo.commit()
        try:
            delivery = await self.sms.send(
                recipient=normalized_phone,
                message=f"DiddiGo: votre code de confirmation de retrait est {code}. Il expire dans 5 minutes.",
                idempotency_key=f"diddigo:withdrawal-verification:{verification.id}",
            )
        except Exception as exc:
            log_event(
                "withdrawal_otp.delivery_failed",
                level="warning",
                verification_id=verification.id,
                driver_id=driver_id,
                provider=settings.sms_provider,
                error_type=type(exc).__name__,
            )
            raise ApiError(
                503,
                "WITHDRAWAL_VERIFICATION_DELIVERY_FAILED",
                "Le code de retrait n'a pas pu etre envoye.",
            ) from exc
        log_event(
            "withdrawal_otp.delivery_accepted",
            verification_id=verification.id,
            driver_id=driver_id,
            provider=delivery.provider,
            provider_status=delivery.status,
            provider_message_id=delivery.message_id,
            recipient_phone_masked=_mask_phone(normalized_phone),
            otp_code=code if settings.can_log_withdrawal_otp_code else None,
            otp_code_logged=settings.can_log_withdrawal_otp_code,
        )
        return {
            "verification_id": str(verification.id),
            "expires_at": verification.expires_at.isoformat(),
            "recipient_phone_masked": _mask_phone(normalized_phone),
            "retry_after_seconds": settings.driver_withdrawal_otp_retry_seconds,
        }

    async def get_withdrawal(self, *, driver_user_id: UUID, withdrawal_id: UUID) -> dict:
        driver_id = await self._driver_id_for_user(driver_user_id)
        withdrawal = await self.payment_repo.find_withdrawal_by_id(withdrawal_id)
        if withdrawal is None or withdrawal.driver_id != driver_id:
            raise ApiError(404, "WITHDRAWAL_NOT_FOUND", "Retrait chauffeur introuvable.")
        return _withdrawal_payload(withdrawal)

    async def list_withdrawals(self, *, driver_user_id: UUID, page: int = 1, page_size: int = 20) -> dict:
        driver_id = await self._driver_id_for_user(driver_user_id)
        return await self.admin_list_withdrawals(driver_id, page=page, page_size=page_size)

    async def admin_list_withdrawals(self, driver_id: UUID, *, page: int = 1, page_size: int = 20) -> dict:
        await self._require_driver(driver_id)
        rows, total = await self.payment_repo.list_withdrawals(driver_id, page=page, page_size=page_size)
        return {
            "driver_id": str(driver_id),
            "data": [_withdrawal_payload(row) for row in rows],
            "pagination": {"page": page, "page_size": page_size, "total": total},
        }

    async def admin_get_withdrawal(self, withdrawal_id: UUID) -> dict:
        withdrawal = await self.payment_repo.find_withdrawal_by_id(withdrawal_id)
        if withdrawal is None:
            raise ApiError(404, "WITHDRAWAL_NOT_FOUND", "Retrait chauffeur introuvable.")
        return _withdrawal_payload(withdrawal)

    async def reconcile_withdrawal(self, withdrawal_id: UUID) -> dict:
        withdrawal = await self.payment_repo.find_withdrawal_by_id(withdrawal_id)
        if withdrawal is None:
            raise ApiError(404, "WITHDRAWAL_NOT_FOUND", "Retrait chauffeur introuvable.")
        client = self.diddipay or DiddiPayClient()
        payout = (
            await client.get_payout(withdrawal.payout_id)
            if withdrawal.payout_id
            else await client.get_payout_by_business_reference(withdrawal.business_reference or "")
        )
        if payout is None:
            return _withdrawal_payload(withdrawal)
        withdrawal = await self.apply_withdrawal_provider_payload(withdrawal, payout)
        await self.payment_repo.commit()
        return _withdrawal_payload(withdrawal)

    async def apply_withdrawal_provider_payload(self, withdrawal: DriverWithdrawal, payout: dict) -> DriverWithdrawal:
        if int(payout.get("amount") or -1) != xof_int(withdrawal.net_amount):
            raise ApiError(409, "WITHDRAWAL_AMOUNT_MISMATCH", "Montant payout DiddiPay incoherent.")
        if payout.get("currency") != withdrawal.currency:
            raise ApiError(409, "WITHDRAWAL_CURRENCY_MISMATCH", "Devise payout DiddiPay incoherente.")
        if payout.get("business_reference") != withdrawal.business_reference:
            raise ApiError(409, "WITHDRAWAL_REFERENCE_MISMATCH", "Reference payout DiddiPay incoherente.")
        provider_status = str(payout.get("status") or "")
        status = _withdrawal_status_from_diddipay(provider_status)
        return await self.payment_repo.mark_withdrawal_provider_state(
            withdrawal.id,
            status=status,
            payout_id=UUID(str(payout["id"])),
            provider_status=provider_status,
            failure_code=payout.get("failure_code"),
            failure_message=payout.get("failure_message"),
            now=datetime.now(UTC),
        )

    async def get_topup(self, *, driver_user_id: UUID, topup_id: UUID) -> dict:
        driver_id = await self._driver_id_for_user(driver_user_id)
        topup = await self.payment_repo.find_topup_by_id(topup_id)
        if topup is None or topup.driver_id != driver_id:
            raise ApiError(404, ErrorCode.TOPUP_NOT_FOUND, "Recharge chauffeur introuvable.")
        return _topup_payload(topup, next_action=topup.provider_next_action)

    async def credit_topup(self, topup: DriverTopup) -> None:
        if topup.status is not TopupStatus.SUCCEEDED:
            return
        await self.payment_repo.record_ledger_entry_once(
            DriverLedgerEntry(
                id=DriverLedgerEntry.new_id(),
                driver_id=topup.driver_id,
                amount=topup.amount,
                currency=topup.currency,
                direction=WalletEntryDirection.CREDIT,
                entry_type=WalletEntryType.TOPUP,
                status=WalletEntryStatus.CONFIRMED,
                reference_type="driver_topup",
                reference_id=topup.id,
                description="Recharge chauffeur confirmee",
                created_at=datetime.now(UTC),
            ),
        )

    async def record_ride_settlement(self, ride: Ride, *, payment_status: PaymentStatus) -> None:
        if ride.driver_id is None:
            return
        fare = ride.final_fare or ride.estimated_fare
        if fare is None:
            return
        commission = ride.platform_commission
        payout = ride.driver_payout_estimate
        if commission is None or payout is None:
            return

        if ride.payment_method.value == PaymentMethod.CASH.value and payment_status is PaymentStatus.COLLECTED:
            await self.payment_repo.record_ledger_entry_once(
                DriverLedgerEntry(
                    id=DriverLedgerEntry.new_id(),
                    driver_id=ride.driver_id,
                    amount=commission,
                    currency=ride.currency,
                    direction=WalletEntryDirection.DEBIT,
                    entry_type=WalletEntryType.PLATFORM_COMMISSION,
                    status=WalletEntryStatus.CONFIRMED,
                    reference_type="ride",
                    reference_id=ride.id,
                    description="Commission DiddiGo sur course cash",
                    created_at=datetime.now(UTC),
                ),
            )
            return

        if ride.payment_method.value in {PaymentMethod.DIDDIPAY.value, PaymentMethod.WAVE.value}:
            if payment_status is not PaymentStatus.SUCCEEDED:
                return
            await self.payment_repo.record_ledger_entry_once(
                DriverLedgerEntry(
                    id=DriverLedgerEntry.new_id(),
                    driver_id=ride.driver_id,
                    amount=payout,
                    currency=ride.currency,
                    direction=WalletEntryDirection.CREDIT,
                    entry_type=WalletEntryType.RIDE_PAYOUT,
                    status=WalletEntryStatus.CONFIRMED,
                    reference_type="ride",
                    reference_id=ride.id,
                    description="Montant net chauffeur sur course digitale",
                    created_at=datetime.now(UTC),
                ),
            )

    async def _driver_id_for_user(self, user_id: UUID) -> UUID:
        profile = await self.driver_repo.find_by_user_id(user_id)
        if profile is None:
            raise ApiError(404, ErrorCode.DRIVER_PROFILE_NOT_FOUND, "Aucun profil chauffeur pour ce compte.")
        return profile.id

    async def _withdrawal_reserved_total(self, driver_id: UUID) -> Decimal:
        loader = getattr(self.payment_repo, "withdrawal_reserved_total", None)
        if loader is None:
            return Decimal("0")
        return Decimal(await loader(driver_id))

    async def _require_driver(self, driver_id: UUID) -> None:
        profile = await self.driver_repo.find_by_id(driver_id)
        if profile is None:
            raise ApiError(404, ErrorCode.DRIVER_PROFILE_NOT_FOUND, "Aucun profil chauffeur pour cet identifiant.")


def _payment_status_from_diddipay(status: str) -> PaymentStatus:
    try:
        return PaymentStatus(status or PaymentStatus.REQUIRES_ACTION.value)
    except ValueError as exc:
        raise ApiError(
            422,
            ErrorCode.PAYMENT_STATUS_INVALID,
            "Statut DiddiPay non reconnu.",
            {"status": status},
        ) from exc


def _topup_status_from_payment_status(status: PaymentStatus) -> TopupStatus:
    mapping = {
        PaymentStatus.PENDING: TopupStatus.PENDING,
        PaymentStatus.REQUIRES_ACTION: TopupStatus.REQUIRES_ACTION,
        PaymentStatus.PROCESSING: TopupStatus.PROCESSING,
        PaymentStatus.SUCCEEDED: TopupStatus.SUCCEEDED,
        PaymentStatus.FAILED: TopupStatus.FAILED,
        PaymentStatus.CANCELLED: TopupStatus.CANCELLED,
    }
    return mapping.get(status, TopupStatus.FAILED)


def _wallet_payload(wallet, *, min_balance: Decimal, reserved: Decimal = Decimal("0")) -> dict:
    return {
        "driver_id": str(wallet.driver_id),
        "balance": xof_int(wallet.balance),
        # What the driver can withdraw: rounded DOWN (decision 2026-11-30).
        "available_balance": int(xof_down(wallet.balance)),
        "reserved_balance": int(reserved),
        "total_balance": xof_int(wallet.balance + reserved),
        "currency": wallet.currency,
        "min_balance": xof_int(min_balance),
        "can_go_online": wallet.balance >= min_balance,
    }


def _ledger_payload(entry: DriverLedgerEntry) -> dict:
    return {
        "id": str(entry.id),
        "driver_id": str(entry.driver_id),
        "amount": xof_int(entry.amount),
        "currency": entry.currency,
        "direction": entry.direction.value,
        "type": entry.entry_type.value,
        "status": entry.status.value,
        "reference_type": entry.reference_type,
        "reference_id": str(entry.reference_id),
        "description": entry.description,
        "created_at": entry.created_at.isoformat() if entry.created_at else None,
    }


def _earnings_bucket_payload(bucket) -> dict:
    return {
        "period_start": bucket.period_start,
        "ride_earnings_xof": xof_int(bucket.ride_earnings),
        "platform_commissions_xof": xof_int(bucket.platform_commissions),
        "withdrawals_succeeded_xof": xof_int(bucket.withdrawals_succeeded),
        "pending_or_disputed_xof": xof_int(bucket.pending_or_disputed),
        "bonuses_xof": int(getattr(bucket, "bonuses", 0) or 0),
    }


def _abidjan_start(value: date) -> datetime:
    # Public dates are calendar dates in the business timezone, never UTC dates.
    from zoneinfo import ZoneInfo

    return datetime.combine(value, time.min, tzinfo=ZoneInfo("Africa/Abidjan")).astimezone(UTC)


def _topup_payload(topup: DriverTopup, *, next_action: dict | None) -> dict:
    return {
        "id": str(topup.id),
        "driver_id": str(topup.driver_id),
        "amount": xof_int(topup.amount),
        "currency": topup.currency,
        "method": topup.method.value,
        "status": topup.status.value,
        "provider": "diddipay",
        "provider_status": topup.provider_status,
        "payment_intent_id": str(topup.payment_intent_id) if topup.payment_intent_id else None,
        "business_reference": topup.business_reference,
        "paid_at": topup.paid_at.isoformat() if topup.paid_at else None,
        "next_action": next_action,
    }


def _withdrawal_payload(withdrawal: DriverWithdrawal) -> dict:
    return {
        "id": str(withdrawal.id),
        "driver_id": str(withdrawal.driver_id),
        "quote_id": str(withdrawal.quote_id),
        "amount": xof_int(withdrawal.amount),
        "fees": xof_int(withdrawal.fees),
        "net_amount": xof_int(withdrawal.net_amount),
        "currency": withdrawal.currency,
        "beneficiary_reference": withdrawal.beneficiary_reference,
        "beneficiary_destination": withdrawal.beneficiary_destination,
        "status": withdrawal.status.value,
        "payout_id": str(withdrawal.payout_id) if withdrawal.payout_id else None,
        "business_reference": withdrawal.business_reference,
        "provider_status": withdrawal.provider_status,
        "failure_code": withdrawal.failure_code,
        "failure_message": withdrawal.failure_message,
        "created_at": withdrawal.created_at.isoformat() if withdrawal.created_at else None,
        "reserved_at": withdrawal.reserved_at.isoformat() if withdrawal.reserved_at else None,
        "succeeded_at": withdrawal.succeeded_at.isoformat() if withdrawal.succeeded_at else None,
        "released_at": withdrawal.released_at.isoformat() if withdrawal.released_at else None,
    }


def _otp_hash(code: str) -> str:
    return sha256(code.encode("utf-8")).hexdigest()


def _mask_phone(phone: str) -> str:
    if len(phone) <= 4:
        return "****"
    return f"{'*' * (len(phone) - 4)}{phone[-4:]}"


def _withdrawal_status_from_diddipay(status: str) -> WithdrawalStatus:
    if status == "succeeded":
        return WithdrawalStatus.SUCCEEDED
    if status in {"failed", "disputed"}:
        return WithdrawalStatus.FAILED
    if status in {"pending", "processing"}:
        return WithdrawalStatus.PROCESSING
    raise ApiError(
        422,
        "WITHDRAWAL_STATUS_INVALID",
        "Statut payout DiddiPay non reconnu.",
        {"status": status},
    )


def _next_action_from_intent(intent: dict) -> dict | None:
    attempts = intent.get("attempts") if isinstance(intent.get("attempts"), list) else []
    if not attempts or not isinstance(attempts[0], dict):
        return None
    next_action = attempts[0].get("next_action")
    return next_action if isinstance(next_action, dict) else None


def _pro_return_url() -> str | None:
    if settings.diddigo_pro_return_url:
        return settings.diddigo_pro_return_url
    fallback = settings.diddigo_payment_callback_url
    if fallback and fallback.endswith("/payments/return"):
        return f"{fallback[: -len('/payments/return')]}/wallet/return"
    return fallback
