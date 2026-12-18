"""Payment use cases for DiddiGo.

Cash remains local to DiddiGo. Digital collection goes through DiddiPay's
PaymentIntent contract; DiddiGo stores only its local payment link/status.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from app_base.core.error_codes import ErrorCode
from app_base.core.errors import ApiError
from app_base.core.money import xof, xof_int
from app_base.core.observability import log_event
from app_base.core.settings import settings
from app_base.modules.payment.application.phone import e164_phone
from app_base.modules.payment.application.return_contexts import PaymentReturnContextStore, return_fields
from app_base.modules.payment.application.withdrawal_fees import payout_amount_matches
from app_base.modules.payment.domain.entities import (
    KEEP,
    DriverLedgerEntry,
    DriverTopup,
    DriverWithdrawal,
    PassengerDebt,
    PassengerDebtStatus,
    PaymentMethod,
    PaymentStatus,
    TopupStatus,
    Transaction,
    WalletEntryDirection,
    WalletEntryStatus,
    WalletEntryType,
    WithdrawalStatus,
)
from app_base.modules.payment.domain.interfaces import PaymentRepository
from app_base.modules.payment.infra.diddipay_client import DiddiPayClient
from app_base.modules.ride.application.rewards_release import (
    CLOSED_STATUSES,
    CONFIRMATION_REFUSED,
    is_final_refusal,
    release_reservation,
)
from app_base.modules.ride.domain.entities import PaymentMethod as RidePaymentMethod
from app_base.modules.ride.domain.entities import RideStatus
from app_base.modules.ride.domain.interfaces import RideRepository
from app_base.modules.ride.infra.diddirewards_client import DiddiRewardsClient

logger = logging.getLogger(__name__)

_ABSOLUTE_TOLERANCE = Decimal("200")
_RELATIVE_TOLERANCE = Decimal("0.10")


@dataclass
class ReconciliationReport:
    """Outcome of one reconciliation sweep — logged and returned to admins."""

    checked: int = 0
    updated: int = 0
    unchanged: int = 0
    missing: int = 0
    mismatched: int = 0
    errors: int = 0
    updated_references: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "checked": self.checked,
            "updated": self.updated,
            "unchanged": self.unchanged,
            "missing": self.missing,
            "mismatched": self.mismatched,
            "errors": self.errors,
            "updated_references": self.updated_references,
        }


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _fallback_customer_email(phone: str | None) -> str:
    normalized = "".join(character for character in (phone or "") if character.isdigit())
    if not normalized:
        raise ApiError(422, ErrorCode.PAYMENT_EMAIL_REQUIRED, "Un email ou numero client est requis.")
    return f"{normalized}@diddifree.com"


def _client_payable_amount(ride) -> Decimal:
    gross = xof(ride.final_fare or ride.estimated_fare or Decimal("0"))
    discount = xof(ride.rewards_discount_amount or Decimal("0"))
    return max(Decimal("0"), gross - discount)


# Networks paid through PawaPay's payment page: without a number, the customer types it on
# the page (DiddiPay ticket 108, live 2026-11-28). Wave does not use that page.
NETWORKS_WITH_PAGE_PHONE_ENTRY = frozenset({"orange", "mtn", "moov"})


def _require_mobile_money_phone(customer_phone: str | None, network: str | None) -> str | None:
    """The mobile money number to charge: the one the app sends, else the account phone.

    The `+000...` placeholder of an account without a phone counts as none. Without a number:
    None for orange / mtn / moov (the customer types it on PawaPay's page), 422 for the others.
    A number is sent in E.164 (`e164_phone`).
    """
    phone = (customer_phone or "").strip()
    if phone.startswith("+000"):
        phone = ""
    if phone:
        return e164_phone(phone)
    if network in NETWORKS_WITH_PAGE_PHONE_ENTRY:
        return None
    raise ApiError(
        422,
        ErrorCode.INVALID_PAYMENT_METHOD,
        "Le numero mobile money a debiter est requis.",
        {"field": "customer_phone"},
    )


def _passenger_debt_payload(debt: PassengerDebt | None) -> dict:
    if debt is None:  # Defensive: the caller has just persisted a debt.
        raise RuntimeError("Passenger debt unexpectedly missing")
    return {
        "id": str(debt.id),
        "ride_id": str(debt.ride_id),
        "amount": xof_int(debt.amount),
        "currency": debt.currency,
        "status": debt.status.value,
        "reason": debt.reason,
        "created_at": _iso(debt.created_at),
        "updated_at": _iso(debt.updated_at),
        "settled_at": _iso(debt.settled_at),
    }


@dataclass
class PaymentService:
    payment_repo: PaymentRepository
    ride_repo: RideRepository
    diddipay: DiddiPayClient | None = None
    return_contexts: PaymentReturnContextStore | None = None
    diddirewards: DiddiRewardsClient | None = None

    async def list_passenger_debts(self, passenger_user_id: UUID, *, page: int, page_size: int) -> dict:
        debts, total = await self.payment_repo.list_debts_for_passenger(
            passenger_user_id, page=page, page_size=page_size
        )
        return {
            "data": [_passenger_debt_payload(debt) for debt in debts],
            "pagination": {
                "page": page,
                "page_size": page_size,
                "total_items": total,
                "total_pages": max(1, (total + page_size - 1) // page_size),
            },
        }

    async def get_passenger_debt(self, debt_id: UUID, *, passenger_user_id: UUID) -> dict:
        """Read one debt after a provider return or WebSocket reconnect.

        DiddiPay remains authoritative for provider processing. This route
        exposes DiddiGo's current business eligibility state only.
        """
        debt = await self.payment_repo.find_debt_by_id(debt_id)
        if debt is None:
            raise ApiError(404, ErrorCode.PASSENGER_DEBT_NOT_FOUND, "Dette passager introuvable.")
        if debt.passenger_user_id != passenger_user_id:
            raise ApiError(403, ErrorCode.RIDE_NOT_OWNED_BY_USER, "Cette dette ne vous appartient pas.")
        return _passenger_debt_payload(debt)

    async def prepare_passenger_debt_payment(
        self,
        debt_id: UUID,
        *,
        passenger_user_id: UUID,
        customer_email: str | None,
        customer_phone: str | None,
        mobile_money_network: str,
    ) -> dict:
        debt = await self._owned_open_debt(debt_id, passenger_user_id)
        customer_phone = _require_mobile_money_phone(customer_phone, mobile_money_network)
        payment = await self._prepare_diddipay(
            debt.ride_id,
            PaymentMethod.MOBILE_MONEY,
            payer_user_id=passenger_user_id,
            customer_email=customer_email
            or (None if customer_phone is None and mobile_money_network in NETWORKS_WITH_PAGE_PHONE_ENTRY
                else _fallback_customer_email(customer_phone)),
            customer_phone=customer_phone,
            mobile_money_network=mobile_money_network,
        )
        # The provider owns the expiry. Expose it when supplied, but never
        # manufacture one locally because that would mislead a reconnecting UI.
        next_action = payment.get("next_action") if isinstance(payment.get("next_action"), dict) else None
        payment["mobile_money_network"] = mobile_money_network
        payment["expires_at"] = next_action.get("expires_at") if next_action else None
        await self.payment_repo.update_debt_status(debt.id, status=PassengerDebtStatus.MOBILE_MONEY_PENDING)
        return {
            "debt": _passenger_debt_payload(await self.payment_repo.find_debt_by_id(debt.id)),
            "payment": payment,
        }

    async def request_passenger_debt_cash_settlement(self, debt_id: UUID, *, passenger_user_id: UUID) -> dict:
        debt = await self._owned_open_debt(debt_id, passenger_user_id)
        debt = await self.payment_repo.update_debt_status(debt.id, status=PassengerDebtStatus.CASH_PENDING_CONFIRMATION)
        log_event("passenger_debt.cash_requested", debt_id=debt.id, ride_id=debt.ride_id)
        return _passenger_debt_payload(debt)

    async def confirm_passenger_debt_cash_settlement(self, debt_id: UUID, *, driver_id: UUID) -> dict:
        debt = await self.payment_repo.find_debt_by_id(debt_id)
        if debt is None:
            raise ApiError(404, ErrorCode.PASSENGER_DEBT_NOT_FOUND, "Dette passager introuvable.")
        if debt.status is not PassengerDebtStatus.CASH_PENDING_CONFIRMATION:
            raise ApiError(
                409,
                ErrorCode.PASSENGER_DEBT_SETTLEMENT_INVALID,
                "Cette dette n'attend pas une confirmation d'especes.",
            )
        ride = await self.ride_repo.find_by_id(debt.ride_id)
        if ride is None or ride.driver_id != driver_id:
            raise ApiError(403, ErrorCode.RIDE_NOT_OWNED_BY_USER, "Seul le chauffeur de cette course peut confirmer.")
        debt = await self.payment_repo.update_debt_status(
            debt.id,
            status=PassengerDebtStatus.SETTLED,
            settled_at=datetime.now(UTC),
            settled_by=driver_id,
        )
        log_event("passenger_debt.cash_confirmed", debt_id=debt.id, ride_id=debt.ride_id, driver_id=driver_id)
        return _passenger_debt_payload(debt)

    async def _owned_open_debt(self, debt_id: UUID, passenger_user_id: UUID) -> PassengerDebt:
        debt = await self.payment_repo.find_debt_by_id(debt_id)
        if debt is None:
            raise ApiError(404, ErrorCode.PASSENGER_DEBT_NOT_FOUND, "Dette passager introuvable.")
        if debt.passenger_user_id != passenger_user_id:
            raise ApiError(403, ErrorCode.RIDE_NOT_OWNED_BY_USER, "Cette dette ne vous appartient pas.")
        if debt.status is PassengerDebtStatus.SETTLED:
            raise ApiError(409, ErrorCode.PASSENGER_DEBT_SETTLEMENT_INVALID, "Cette dette est deja reglee.")
        return debt

    async def confirm_cash(
        self,
        ride_id: UUID,
        amount_collected: Decimal,
        *,
        collected_by: UUID,
    ) -> dict:
        ride = await self.ride_repo.find_by_id(ride_id)
        if ride is None:
            raise ApiError(404, ErrorCode.RIDE_NOT_FOUND, "Aucune course trouvee avec cet identifiant.")
        # Checked first: another driver learns nothing about the ride (ticket 299).
        if ride.driver_id != collected_by:
            raise ApiError(403, ErrorCode.RIDE_NOT_OWNED_BY_USER, "Seul le chauffeur de cette course peut encaisser.")
        if ride.status != RideStatus.COMPLETED:
            raise ApiError(409, ErrorCode.RIDE_NOT_COMPLETED, "Impossible de confirmer un paiement avant la fin.")
        amount_collected = xof(amount_collected)  # whole francs, nearest, halves up

        expected = _client_payable_amount(ride)
        if expected is not None:
            tolerance = max(_ABSOLUTE_TOLERANCE, expected * _RELATIVE_TOLERANCE)
            if abs(amount_collected - expected) > tolerance:
                raise ApiError(422, "AMOUNT_MISMATCH", "Le montant encaisse ne correspond pas au montant final.")

        now = datetime.now(UTC)
        payment = await self.payment_repo.find_by_ride_id(ride_id)
        # Ticket 479: an online payment that is not failed or cancelled already settles the ride (or
        # may still land): cash cannot be collected on top of it. Same rule as the switch to cash.
        if (payment is not None and payment.method is not PaymentMethod.CASH
                and payment.status not in {PaymentStatus.FAILED, PaymentStatus.CANCELLED}):
            raise ApiError(
                409,
                ErrorCode.PAYMENT_OPERATION_CONFLICT,
                "Cette course est deja reglee ou en cours de paiement en ligne : l'encaissement especes est refuse.",
            )
        if payment is None:
            payment = Transaction(
                id=Transaction.new_id(),
                ride_id=ride_id,
                amount=amount_collected,
                currency=ride.currency,
                method=PaymentMethod.CASH,
                status=PaymentStatus.PENDING,
                created_at=now,
            )
            await self.payment_repo.save(payment)

        payment = await self.payment_repo.update_collected(
            transaction_id=payment.id,
            collected_by=collected_by,
            amount=amount_collected,
            collected_at=now,
        )
        # Ticket 470: the payment finally made is cash, so the ride is recorded as cash.
        if ride.payment_method is not RidePaymentMethod.CASH:
            ride.payment_method = RidePaymentMethod.CASH
            await self.ride_repo.save(ride)
        await self._record_ride_settlement(ride, payment)
        await self._confirm_rewards_if_needed(ride, payment)
        await self._enqueue_rewards_event(ride, payment)
        log_event(
            "payment.cash.confirmed",
            ride_id=ride_id,
            payment_id=payment.id,
            collected_by=collected_by,
            amount=payment.amount,
            currency=payment.currency,
            status=payment.status.value,
        )
        return {
            "ride_id": str(payment.ride_id),
            "status": payment.status.value,
            "amount": xof_int(payment.amount),
            "currency": payment.currency,
            "collected_at": _iso(payment.collected_at),
        }

    async def get_payment(self, ride_id: UUID, *, actor_user_id: UUID, actor_role: str) -> dict:
        """Payment of a ride, for its passenger, its assigned driver or an admin only."""
        ride = await self.ride_repo.find_by_id(ride_id)
        if ride is None:
            raise ApiError(404, ErrorCode.RIDE_NOT_FOUND, "Aucune course trouvee avec cet identifiant.")
        may_pay = actor_role == "admin" or ride.passenger_user_id == actor_user_id
        if not may_pay:
            driver_user_id = await self.ride_repo.driver_user_id(ride.driver_id) if ride.driver_id else None
            if driver_user_id != actor_user_id:
                raise ApiError(403, ErrorCode.RIDE_NOT_OWNED_BY_USER, "Acces reserve aux participants de la course.")
        payment = await self.payment_repo.find_by_ride_id(ride_id)
        if payment is None:
            method = ride.payment_method.value
            return _with_ride_amounts(
                {"ride_id": str(ride_id), "status": "pending", "method": method, "amount": None, "currency": "XOF"},
                ride,
            )
        payload = {
            "ride_id": str(payment.ride_id),
            "status": payment.status.value,
            "method": payment.method.value,
            "amount": xof_int(payment.amount),
            "currency": payment.currency,
        }
        if payment.payment_intent_id:
            payload.update(
                {
                    "provider": "diddipay",
                    "provider_status": payment.provider_status,
                    "payment_intent_id": str(payment.payment_intent_id),
                    "business_reference": payment.business_reference,
                    "paid_at": _iso(payment.paid_at),
                    # Ticket 632: lets the payer reopen the payment page after a reload. Never given to
                    # the driver, and null once no action is expected (the stored link is then stale).
                    "next_action": payment.provider_next_action
                    if payment.status is PaymentStatus.REQUIRES_ACTION and may_pay else None,
                }
            )
        return _with_ride_amounts(payload, ride)

    async def prepare_payment(
        self,
        ride_id: UUID,
        method: str,
        *,
        payer_user_id: UUID,
        customer_email: str | None = None,
        customer_phone: str | None = None,
        mobile_money_network: str | None = None,
    ) -> dict:
        ride = await self.ride_repo.find_by_id(ride_id)
        if ride is None:
            raise ApiError(404, ErrorCode.RIDE_NOT_FOUND, "Aucune course trouvee avec cet identifiant.")
        if ride.passenger_user_id != payer_user_id:
            raise ApiError(403, ErrorCode.RIDE_NOT_OWNED_BY_USER, "Cette course ne vous appartient pas.")
        if ride.status is not RideStatus.COMPLETED:
            raise ApiError(
                409,
                ErrorCode.RIDE_NOT_COMPLETED,
                "Le paiement ne peut etre prepare qu'apres la fin de la course.",
                {"ride_status": ride.status.value},
            )
        if ride.final_fare is None or ride.final_fare <= 0:
            raise ApiError(
                409,
                ErrorCode.PAYMENT_OPERATION_CONFLICT,
                "Le montant final de la course est indisponible.",
            )
        try:
            payment_method = PaymentMethod(method)
        except ValueError as exc:
            raise ApiError(422, ErrorCode.INVALID_PAYMENT_METHOD, "Methode de paiement invalide.") from exc

        log_event("payment.prepare.started", ride_id=ride_id, payer_user_id=payer_user_id, method=payment_method.value)
        if payment_method is PaymentMethod.CASH:
            return await self._prepare_cash(ride_id)

        if ride.payment_method.value != payment_method.value:
            raise ApiError(
                409,
                ErrorCode.PAYMENT_OPERATION_CONFLICT,
                "La methode de paiement doit correspondre au choix effectue lors de la creation de la course.",
            )
        if payment_method is PaymentMethod.MOBILE_MONEY and mobile_money_network not in {
            "orange",
            "wave",
            "mtn",
            "moov",
        }:
            raise ApiError(
                422,
                ErrorCode.INVALID_PAYMENT_METHOD,
                "Un reseau mobile money valide est requis.",
                {"field": "mobile_money_network", "allowed": ["orange", "wave", "mtn", "moov"]},
            )
        if payment_method is PaymentMethod.MOBILE_MONEY:
            customer_phone = _require_mobile_money_phone(customer_phone, mobile_money_network)
        if not customer_email and customer_phone:
            normalized_phone = "".join(character for character in customer_phone if character.isdigit())
            customer_email = f"{normalized_phone}@diddifree.com"
        # Only Paystack needs an email. PawaPay networks (orange / mtn / moov) do not, and a
        # customer without phone nor email must still reach PawaPay's page (DiddiPay 108).
        pawapay_network = (
            payment_method is PaymentMethod.MOBILE_MONEY and mobile_money_network in NETWORKS_WITH_PAGE_PHONE_ENTRY
        )
        if not customer_email and not pawapay_network:
            raise ApiError(
                422,
                ErrorCode.PAYMENT_EMAIL_REQUIRED,
                "Un email client est requis pour initialiser un paiement DiddiPay/Paystack.",
                {"field": "customer_email"},
            )
        return await self._prepare_diddipay(
            ride_id,
            payment_method,
            payer_user_id=payer_user_id,
            customer_email=customer_email,
            customer_phone=customer_phone,
            mobile_money_network=mobile_money_network,
        )

    async def apply_diddipay_webhook(
        self,
        *,
        raw_body: bytes,
        event_id_header: str | None,
        signature: str | None,
    ) -> dict:
        if not settings.diddipay_callback_secret:
            raise ApiError(503, ErrorCode.PAYMENT_CONFIGURATION_MISSING, "Secret callback DiddiPay non configure.")
        expected = hmac.new(settings.diddipay_callback_secret.encode(), raw_body, hashlib.sha256).hexdigest()
        if not signature or not hmac.compare_digest(signature, expected):
            raise ApiError(401, ErrorCode.PAYMENT_CALLBACK_INVALID, "Signature callback DiddiPay invalide.")

        try:
            payload = json.loads(raw_body)
        except json.JSONDecodeError as exc:
            raise ApiError(422, ErrorCode.PAYMENT_CALLBACK_INVALID, "Payload callback DiddiPay invalide.") from exc

        event_id = str(payload.get("id") or "")
        if not event_id or event_id_header != event_id:
            raise ApiError(422, ErrorCode.PAYMENT_CALLBACK_INVALID, "Event ID DiddiPay invalide.")
        data = payload.get("data")
        if not isinstance(data, dict):
            raise ApiError(422, ErrorCode.PAYMENT_CALLBACK_INVALID, "Donnees callback DiddiPay manquantes.")

        intent_id = UUID(str(data["payment_intent_id"])) if data.get("payment_intent_id") else None
        stored = await self.payment_repo.record_webhook_event(
            event_id=event_id,
            payment_intent_id=intent_id,
            event_type=str(payload.get("type") or ""),
            business_reference=data.get("business_reference"),
            payload=raw_body.decode("utf-8"),
        )
        if not stored:
            log_event("payment.webhook.duplicate", event_id=event_id, payment_intent_id=intent_id)
            return {"status": "duplicate"}
        event_type = str(payload.get("type") or "")
        if event_type.startswith("diddipay.refund.") or data.get("refund_id"):
            # A refund event carries the REFUND status and amount, not the payment's (ticket 115).
            return await self._apply_refund_event(
                event_id=event_id, event_type=event_type, data=data, intent_id=intent_id
            )
        payout_id = UUID(str(data["payout_id"])) if data.get("payout_id") else None
        if payout_id is not None:
            withdrawal = await self.payment_repo.find_withdrawal_by_payout_id(payout_id)
            if withdrawal is None and data.get("business_reference"):
                withdrawal = await self.payment_repo.find_withdrawal_by_business_reference(
                    str(data["business_reference"])
                )
            if withdrawal is None:
                raise ApiError(404, "WITHDRAWAL_NOT_FOUND", "Retrait chauffeur introuvable.")
            if data.get("business_reference") != withdrawal.business_reference:
                raise ApiError(409, "WITHDRAWAL_REFERENCE_MISMATCH", "Reference payout DiddiPay incoherente.")
            provider_status = str(data.get("status") or "")
            if provider_status == "succeeded":
                target = WithdrawalStatus.SUCCEEDED
            elif provider_status in {"failed", "disputed"}:
                target = WithdrawalStatus.FAILED
            elif provider_status in {"pending", "processing"}:
                target = WithdrawalStatus.PROCESSING
            else:
                raise ApiError(422, "WITHDRAWAL_STATUS_INVALID", "Statut payout DiddiPay invalide.")
            updated = await self.payment_repo.mark_withdrawal_provider_state(
                withdrawal.id,
                status=target,
                payout_id=payout_id,
                provider_status=provider_status,
                failure_code=data.get("failure_code"),
                failure_message=data.get("failure_message"),
                now=datetime.now(UTC),
            )
            log_event(
                "payment.webhook.processed",
                event_id=event_id,
                payout_id=payout_id,
                reference_type="driver_withdrawal",
                status=updated.status.value,
            )
            return {
                "status": "processed",
                "payout_id": str(payout_id),
                "reference_type": "driver_withdrawal",
            }
        if intent_id is None:
            raise ApiError(422, ErrorCode.PAYMENT_CALLBACK_INVALID, "PaymentIntent ID manquant.")

        status = _payment_status_from_diddipay(str(data.get("status") or ""))
        paid_at = datetime.now(UTC) if status is PaymentStatus.SUCCEEDED else None
        payment = await self.payment_repo.find_by_payment_intent_id(intent_id)
        if payment is not None:
            if xof_int(data.get("amount") or -1) != xof_int(payment.amount) or data.get("currency") != payment.currency:
                raise ApiError(409, ErrorCode.PAYMENT_OPERATION_CONFLICT, "Montant ou devise DiddiPay incoherent.")
            if data.get("business_reference") != payment.business_reference:
                raise ApiError(409, ErrorCode.PAYMENT_OPERATION_CONFLICT, "Reference metier DiddiPay incoherente.")
            if payment.status is PaymentStatus.SUCCEEDED and status in {PaymentStatus.FAILED, PaymentStatus.CANCELLED}:
                # Out of order: a paid ride is never turned back to failed (ticket 229).
                log_event(
                    "payment.webhook.stale_status_ignored",
                    level="warning",
                    event_id=event_id,
                    payment_intent_id=intent_id,
                    status=status.value,
                )
                return {"status": "ignored", "payment_intent_id": str(intent_id), "reference_type": "ride"}

            await self._apply_transaction_status(
                payment,
                status=status,
                provider_status=str(data.get("status") or ""),
                paid_at=paid_at,
            )
            log_event(
                "payment.webhook.processed",
                event_id=event_id,
                payment_intent_id=intent_id,
                reference_type="ride",
                status=status.value,
            )
            return {"status": "processed", "payment_intent_id": str(intent_id), "reference_type": "ride"}

        business_reference = str(data.get("business_reference") or "")
        if business_reference.startswith("diddigo:ride:"):
            # An older intent of the ride: replaced by a retry or by cash (ticket 229).
            return await self._apply_superseded_ride_intent(
                event_id=event_id, intent_id=intent_id, status=status, data=data
            )

        topup = await self.payment_repo.find_topup_by_payment_intent_id(intent_id)
        if topup is None:
            if business_reference and not business_reference.startswith("diddigo:"):
                # Ticket 617: another service's payment (DiddiPay tests, Finex...). Not ours: say so with
                # a 2xx so DiddiPay stops retrying. A `diddigo:` reference keeps the 404 below: it may be a
                # real payment whose event came before DiddiGo saved it, and the retry will catch it.
                log_event(
                    "payment.webhook.foreign_reference_ignored", level="warning", event_id=event_id,
                    payment_intent_id=intent_id, business_reference=business_reference, event_type=event_type,
                )
                return {
                    "status": "ignored",
                    "payment_intent_id": str(intent_id),
                    "reason": "not_a_diddigo_payment",
                }
            raise ApiError(404, ErrorCode.PAYMENT_INTENT_NOT_FOUND, "Paiement DiddiGo introuvable.")
        if xof_int(data.get("amount") or -1) != xof_int(topup.amount) or data.get("currency") != topup.currency:
            raise ApiError(409, ErrorCode.PAYMENT_OPERATION_CONFLICT, "Montant ou devise DiddiPay incoherent.")
        if data.get("business_reference") != topup.business_reference:
            raise ApiError(409, ErrorCode.PAYMENT_OPERATION_CONFLICT, "Reference metier DiddiPay incoherente.")

        await self._apply_topup_status(
            topup,
            status=_topup_status_from_payment_status(status),
            provider_status=str(data.get("status") or ""),
            paid_at=paid_at,
        )
        log_event(
            "payment.webhook.processed",
            event_id=event_id,
            payment_intent_id=intent_id,
            reference_type="driver_topup",
            status=status.value,
        )
        return {"status": "processed", "payment_intent_id": str(intent_id), "reference_type": "driver_topup"}

    async def _apply_superseded_ride_intent(
        self, *, event_id: str, intent_id: UUID, status: PaymentStatus, data: dict
    ) -> dict:
        """An event for a ride intent that is no longer the ride's current one (ticket 229).

        A retry after a failure, or the switch to cash, replaces the intent, but the customer may
        still pay on the old page: DiddiPay then sends `payment.succeeded` for the old intent.
        That money is real and is never ignored:
        - the ride is not paid yet: the old intent becomes the ride's payment again, paid;
        - the ride is already paid (other intent or cash): the customer paid twice. Logged as an
          error `payment.late_success.needs_refund` for a refund through DiddiPay; the event stays
          stored in `payment.webhook_events`.
        Any other status of an old intent changes nothing.
        """
        reference = str(data.get("business_reference"))
        try:
            ride_id = UUID(reference.removeprefix("diddigo:ride:"))
        except ValueError as exc:
            raise ApiError(404, ErrorCode.PAYMENT_INTENT_NOT_FOUND, "Paiement DiddiGo introuvable.") from exc
        payment = await self.payment_repo.find_by_ride_id(ride_id)
        if status is not PaymentStatus.SUCCEEDED:
            log_event(
                "payment.webhook.superseded_intent_ignored",
                event_id=event_id,
                ride_id=ride_id,
                payment_intent_id=intent_id,
                status=status.value,
            )
            return {"status": "ignored", "payment_intent_id": str(intent_id), "reference_type": "ride"}
        if payment is None:
            raise ApiError(404, ErrorCode.PAYMENT_INTENT_NOT_FOUND, "Paiement DiddiGo introuvable.")
        if xof_int(data.get("amount") or -1) != xof_int(payment.amount) or data.get("currency") != payment.currency:
            raise ApiError(409, ErrorCode.PAYMENT_OPERATION_CONFLICT, "Montant ou devise DiddiPay incoherent.")
        if payment.status in {PaymentStatus.SUCCEEDED, PaymentStatus.COLLECTED}:
            log_event(
                "payment.late_success.needs_refund",
                level="error",
                event_id=event_id,
                ride_id=ride_id,
                payment_id=payment.id,
                payment_intent_id=intent_id,
                current_payment_intent_id=payment.payment_intent_id,
                current_method=payment.method.value,
                amount=xof_int(payment.amount),
            )
            return {"status": "needs_refund", "payment_intent_id": str(intent_id), "reference_type": "ride"}
        previous_intent_id = payment.payment_intent_id
        payment = await self.payment_repo.replace_external_intent(
            payment.id,
            payment_intent_id=intent_id,
            idempotency_key=str(data.get("idempotency_key") or f"diddigo:ride:{ride_id}:late:{intent_id}"),
            method=payment.method if payment.method is not PaymentMethod.CASH else PaymentMethod.MOBILE_MONEY,
            status=PaymentStatus.PROCESSING,
            provider_status=str(data.get("status") or ""),
            next_action=None,
            business_reference=reference,
        )
        await self._apply_transaction_status(
            payment,
            status=PaymentStatus.SUCCEEDED,
            provider_status=str(data.get("status") or ""),
            paid_at=datetime.now(UTC),
        )
        log_event(
            "payment.late_success.adopted",
            level="warning",
            event_id=event_id,
            ride_id=ride_id,
            payment_id=payment.id,
            payment_intent_id=intent_id,
            previous_payment_intent_id=previous_intent_id,
        )
        return {"status": "processed", "payment_intent_id": str(intent_id), "reference_type": "ride"}

    async def _apply_refund_event(self, *, event_id: str, event_type: str, data: dict, intent_id: UUID | None) -> dict:
        """Apply a `diddipay.refund.*` event to the ride (tickets 115 and 125).

        The event's `status` and `amount` are the refund's, so DiddiGo re-reads the payment intent
        (DiddiPay is the source of truth) and applies its status, `refunded` or
        `partially_refunded`. That gives the Rewards discount back and reports the refund.
        The driver keeps his earnings unless the refund says `recover_from_payee: true`
        (human, 2026-11-28): then his share of the refunded part is debited once.
        """
        if intent_id is None:
            raise ApiError(422, ErrorCode.PAYMENT_CALLBACK_INVALID, "PaymentIntent ID manquant.")
        payment = await self.payment_repo.find_by_payment_intent_id(intent_id)
        if payment is None:
            # A refund of something else than a ride (a top-up): not handled, answered 2xx.
            log_event("payment.refund.ignored", level="warning", event_id=event_id, payment_intent_id=intent_id)
            return {"status": "ignored", "payment_intent_id": str(intent_id), "reason": "not_a_ride_payment"}
        if data.get("business_reference") and data.get("business_reference") != payment.business_reference:
            raise ApiError(409, ErrorCode.PAYMENT_OPERATION_CONFLICT, "Reference metier DiddiPay incoherente.")
        intent = await (self.diddipay or DiddiPayClient()).get_payment_intent(intent_id)
        if intent is None:
            raise ApiError(404, ErrorCode.PAYMENT_INTENT_NOT_FOUND, "PaymentIntent DiddiPay introuvable.")
        status = _payment_status_from_diddipay(str(intent.get("status") or ""))
        if status not in {PaymentStatus.REFUNDED, PaymentStatus.PARTIALLY_REFUNDED}:
            # Refund still pending or failed: nothing changes yet; a later event or re-read applies it.
            log_event(
                "payment.refund.not_applied", event_id=event_id, payment_intent_id=intent_id,
                event_type=event_type, refund_status=data.get("status"), intent_status=status.value,
            )
            return {"status": "processed", "payment_intent_id": str(intent_id), "reference_type": "ride_refund"}
        await self._apply_transaction_status(
            payment, status=status, provider_status=str(intent.get("status") or ""), paid_at=None,
        )
        recovered = None
        if data.get("recover_from_payee") is True and str(data.get("status") or "") == "succeeded":
            recovered = await self._recover_refund_from_driver(payment, data)
        log_event(
            "payment.refund.applied", event_id=event_id, payment_intent_id=intent_id, status=status.value,
            refunded_amount=intent.get("refunded_amount"), recover_from_payee=data.get("recover_from_payee"),
            recovered_from_driver=recovered,
        )
        return {"status": "processed", "payment_intent_id": str(intent_id), "reference_type": "ride_refund"}

    async def _recover_refund_from_driver(self, payment, data: dict) -> int | None:
        """Debit the driver his share of the refunded part, once per refund (ticket 125).

        Share = what he got for the ride x refunded amount / amount paid. Example: paid 988,
        driver got 1 012, 494 refunded -> 506 debited. Full refund -> all of it.
        """
        ride = await self.ride_repo.find_by_id(payment.ride_id)
        if ride is None or ride.driver_id is None or ride.driver_payout_estimate is None:
            return None
        try:
            refund_id = UUID(str(data.get("refund_id")))
            refunded = Decimal(str(data.get("amount")))
        except (ValueError, ArithmeticError, TypeError):
            log_event("payment.refund.recovery_skipped", level="error", reason="invalid_refund", ride_id=ride.id)
            return None
        paid = Decimal(str(payment.amount))
        if paid <= 0 or refunded <= 0:
            return None
        share = xof(Decimal(str(ride.driver_payout_estimate)) * min(refunded, paid) / paid)
        if share <= 0:
            return None
        entry = await self.payment_repo.record_ledger_entry_once(
            DriverLedgerEntry(
                id=DriverLedgerEntry.new_id(),
                driver_id=ride.driver_id,
                amount=share,
                currency=ride.currency,
                direction=WalletEntryDirection.DEBIT,
                entry_type=WalletEntryType.REFUND,
                status=WalletEntryStatus.CONFIRMED,
                reference_type="diddipay_refund",
                reference_id=refund_id,
                description="Remboursement client repris au chauffeur (decision admin)",
                created_at=datetime.now(UTC),
            )
        )
        return int(share) if entry is not None else None

    # --- reconciliation ----------------------------------------------------
    #
    # Callbacks get lost: DiddiGo can be redeploying when DiddiPay fires, the
    # HMAC secret can be rotated mid-flight, the network can drop the POST. The
    # sweep below re-reads GET /payment-intents/{id} — DiddiPay is the source of
    # truth — and replays the exact same state transition the webhook would
    # have. Every effect it triggers (wallet credit, driver settlement) is
    # guarded by the ledger's uniqueness constraint, so a payment already
    # settled by its callback is a no-op here.

    async def reconcile_pending(
        self,
        *,
        limit: int | None = None,
        min_age_seconds: int | None = None,
        max_age_seconds: int | None = None,
    ) -> ReconciliationReport:
        """Re-read every intent still awaiting a callback and apply its state.

        `min_age_seconds` leaves freshly created intents alone — the passenger
        may still be on the checkout page and the callback is simply not due
        yet. `max_age_seconds` stops the job from chasing intents so old that
        DiddiPay has already expired them.
        """
        limit = limit if limit is not None else settings.payment_reconciliation_batch_size
        min_age = min_age_seconds if min_age_seconds is not None else settings.payment_reconciliation_min_age_seconds
        max_age = max_age_seconds if max_age_seconds is not None else settings.payment_reconciliation_max_age_seconds

        now = datetime.now(UTC)
        created_before = now - timedelta(seconds=min_age)
        created_after = now - timedelta(seconds=max_age)
        report = ReconciliationReport()

        transactions = await self.payment_repo.list_stale_transactions(
            created_before=created_before,
            created_after=created_after,
            limit=limit,
        )
        for payment in transactions:
            await self._reconcile_transaction(payment, report)

        topups = await self.payment_repo.list_stale_topups(
            created_before=created_before,
            created_after=created_after,
            limit=limit,
        )
        for topup in topups:
            await self._reconcile_topup(topup, report)

        list_stale_withdrawals = getattr(self.payment_repo, "list_stale_withdrawals", None)
        if list_stale_withdrawals is not None:
            withdrawals = await list_stale_withdrawals(updated_before=created_before, limit=limit)
            for withdrawal in withdrawals:
                await self._reconcile_withdrawal(withdrawal, report)

        return report

    async def reconcile_transaction(self, ride_id: UUID) -> ReconciliationReport:
        """Reconcile a single ride payment on demand (admin repair path)."""
        report = ReconciliationReport()
        payment = await self.payment_repo.find_by_ride_id(ride_id)
        if payment is None or payment.payment_intent_id is None:
            raise ApiError(404, ErrorCode.PAYMENT_INTENT_NOT_FOUND, "Aucun paiement DiddiPay pour cette course.")
        await self._reconcile_transaction(payment, report)
        return report

    async def reconcile_rewards(self, ride_id: UUID) -> dict:
        """Retry the Rewards confirmation/correction and report its state."""
        ride = await self.ride_repo.find_by_id(ride_id)
        payment = await self.payment_repo.find_by_ride_id(ride_id)
        if ride is None or payment is None:
            raise ApiError(404, ErrorCode.RIDE_NOT_FOUND, "Course ou paiement introuvable.")
        await self._confirm_rewards_if_needed(ride, payment)
        await self._correct_rewards_if_needed(ride, payment)
        ride = await self.ride_repo.find_by_id(ride_id)
        if ride is None:
            raise ApiError(404, ErrorCode.RIDE_NOT_FOUND, "Course introuvable.")
        if self.diddirewards is not None and ride.rewards_consumption_id is not None:
            result = await self.diddirewards.reconciliation(
                consumption_id=ride.rewards_consumption_id,
                confirmed_discount_minor=xof_int(ride.rewards_discount_amount or 0),
                external_reference=str(ride.id),
                details={"payment_status": payment.status.value, "payment_amount": xof_int(payment.amount)},
                idempotency_key=f"diddigo:ride:{ride.id}:rewards-reconciliation:v1",
                request_id=str(ride.id),
            )
            return {"ride_id": str(ride.id), "rewards_status": ride.rewards_status, "reconciliation": result}
        return {"ride_id": str(ride.id), "rewards_status": ride.rewards_status, "reconciliation": None}

    async def reconcile_topup(self, topup_id: UUID) -> ReconciliationReport:
        """Reconcile a single driver topup on demand (admin repair path)."""
        report = ReconciliationReport()
        topup = await self.payment_repo.find_topup_by_id(topup_id)
        if topup is None or topup.payment_intent_id is None:
            raise ApiError(404, ErrorCode.PAYMENT_INTENT_NOT_FOUND, "Aucune recharge DiddiPay pour cet identifiant.")
        await self._reconcile_topup(topup, report)
        return report

    async def _reconcile_withdrawal(self, withdrawal: DriverWithdrawal, report: ReconciliationReport) -> None:
        report.checked += 1
        try:
            client = self.diddipay or DiddiPayClient()
            payout = (
                await client.get_payout(withdrawal.payout_id)
                if withdrawal.payout_id
                else await client.get_payout_by_business_reference(withdrawal.business_reference or "")
            )
        except ApiError:
            report.errors += 1
            logger.exception("withdrawal reconciliation provider failure id=%s", withdrawal.id)
            return
        if payout is None:
            report.missing += 1
            return
        if (
            not payout_amount_matches(payout, withdrawal)
            or payout.get("currency") != withdrawal.currency
            or payout.get("business_reference") != withdrawal.business_reference
        ):
            report.mismatched += 1
            return
        provider_status = str(payout.get("status") or "")
        if provider_status == "succeeded":
            target = WithdrawalStatus.SUCCEEDED
        elif provider_status in {"failed", "disputed"}:
            target = WithdrawalStatus.FAILED
        elif provider_status in {"pending", "processing"}:
            target = WithdrawalStatus.PROCESSING
        else:
            report.errors += 1
            return
        previous = withdrawal.status
        updated = await self.payment_repo.mark_withdrawal_provider_state(
            withdrawal.id,
            status=target,
            payout_id=UUID(str(payout["id"])),
            provider_status=provider_status,
            failure_code=payout.get("failure_code"),
            failure_message=payout.get("failure_message"),
            now=datetime.now(UTC),
        )
        if updated.status is previous:
            report.unchanged += 1
        else:
            report.updated += 1
            report.updated_references.append(withdrawal.business_reference or str(withdrawal.id))

    async def _reconcile_transaction(self, payment: Transaction, report: ReconciliationReport) -> None:
        reference = payment.business_reference or f"diddigo:ride:{payment.ride_id}"
        report.checked += 1
        intent = await self._read_intent(payment.payment_intent_id, reference, report)
        if intent is None:
            return

        mismatch = _intent_mismatch_reason(
            intent,
            amount=payment.amount,
            currency=payment.currency,
            business_reference=payment.business_reference,
        )
        if mismatch is not None:
            report.mismatched += 1
            logger.error(
                "reconciliation refused %s (%s) intent=%s local=%s%s provider=%s%s",
                reference,
                mismatch,
                payment.payment_intent_id,
                xof_int(payment.amount),
                payment.currency,
                intent.get("amount"),
                intent.get("currency"),
            )
            return

        provider_status = str(intent.get("status") or "")
        try:
            status = _payment_status_from_diddipay(provider_status)
        except ApiError:
            report.errors += 1
            logger.exception("reconciliation got an unknown DiddiPay status reference=%s", reference)
            return

        next_action = _next_action_from_intent(intent)
        if status is payment.status and next_action == payment.provider_next_action:
            report.unchanged += 1
            return

        await self._apply_transaction_status(
            payment,
            status=status,
            provider_status=provider_status,
            paid_at=datetime.now(UTC) if status is PaymentStatus.SUCCEEDED else None,
            next_action=next_action,
        )
        report.updated += 1
        report.updated_references.append(reference)
        logger.info(
            "reconciliation repaired reference=%s intent=%s %s -> %s",
            reference,
            payment.payment_intent_id,
            payment.status.value,
            status.value,
        )

    async def _reconcile_topup(self, topup: DriverTopup, report: ReconciliationReport) -> None:
        reference = topup.business_reference or f"diddigo:driver_topup:{topup.id}"
        report.checked += 1
        intent = await self._read_intent(topup.payment_intent_id, reference, report)
        if intent is None:
            return

        mismatch = _intent_mismatch_reason(
            intent,
            amount=topup.amount,
            currency=topup.currency,
            business_reference=topup.business_reference,
        )
        if mismatch is not None:
            report.mismatched += 1
            logger.error(
                "reconciliation refused %s (%s) intent=%s local=%s%s provider=%s%s",
                reference,
                mismatch,
                topup.payment_intent_id,
                xof_int(topup.amount),
                topup.currency,
                intent.get("amount"),
                intent.get("currency"),
            )
            return

        provider_status = str(intent.get("status") or "")
        try:
            status = _topup_status_from_payment_status(_payment_status_from_diddipay(provider_status))
        except ApiError:
            report.errors += 1
            logger.exception("reconciliation got an unknown DiddiPay status reference=%s", reference)
            return

        next_action = _next_action_from_intent(intent)
        if status is topup.status and next_action == topup.provider_next_action:
            report.unchanged += 1
            return

        await self._apply_topup_status(
            topup,
            status=status,
            provider_status=provider_status,
            paid_at=datetime.now(UTC) if status is TopupStatus.SUCCEEDED else None,
            next_action=next_action,
        )
        report.updated += 1
        report.updated_references.append(reference)
        logger.info(
            "reconciliation repaired reference=%s intent=%s %s -> %s",
            reference,
            topup.payment_intent_id,
            topup.status.value,
            status.value,
        )

    async def _read_intent(
        self,
        payment_intent_id: UUID | None,
        reference: str,
        report: ReconciliationReport,
    ) -> dict | None:
        """Fetch one intent, converting any failure into a counted outcome.

        A sweep must survive a single bad row: one 5xx from DiddiPay cannot be
        allowed to abandon the rest of the batch.
        """
        if payment_intent_id is None:
            report.missing += 1
            return None
        try:
            intent = await (self.diddipay or DiddiPayClient()).get_payment_intent(payment_intent_id)
        except Exception:
            report.errors += 1
            logger.exception(
                "reconciliation could not read intent reference=%s intent=%s",
                reference,
                payment_intent_id,
            )
            return None
        if intent is None:
            report.missing += 1
            logger.error(
                "reconciliation found no DiddiPay intent reference=%s intent=%s",
                reference,
                payment_intent_id,
            )
        return intent

    async def _apply_transaction_status(
        self,
        payment: Transaction,
        *,
        status: PaymentStatus,
        provider_status: str,
        paid_at: datetime | None,
        next_action: object = KEEP,
    ) -> Transaction:
        payment = await self.payment_repo.mark_external_status(
            payment.id,
            status,
            provider_status=provider_status,
            paid_at=paid_at,
            next_action=next_action,
        )
        ride = await self.ride_repo.find_by_id(payment.ride_id)
        if ride is not None:
            await self._record_ride_settlement(ride, payment)
            await self._confirm_rewards_if_needed(ride, payment)
            await self._correct_rewards_if_needed(ride, payment)
            await self._reconcile_rewards_if_needed(ride, payment)
            await self._enqueue_rewards_event(ride, payment)
        return payment

    async def retry_rewards_confirmation(self, ride, payment) -> None:
        """Retry a confirm that failed on the request path (rewards-reservations sweep)."""
        await self._confirm_rewards_if_needed(ride, payment)

    async def _confirm_rewards_if_needed(self, ride, payment) -> None:
        if (
            self.diddirewards is None
            # Closed, or waiting for a release retry: never confirm (ticket 014).
            or ride.rewards_status in CLOSED_STATUSES
            or ride.rewards_status == "release_deferred"
            or ride.rewards_reservation_id is None
            or ride.rewards_discount_amount is None
            # Nothing was reserved (reservation already released at ride creation): nothing to confirm.
            or ride.rewards_discount_amount <= 0
            or payment.status not in {PaymentStatus.COLLECTED, PaymentStatus.SUCCEEDED}
        ):
            return
        try:
            result = await self.diddirewards.confirm(
                reservation_id=ride.rewards_reservation_id,
                ride_id=ride.id,
                applied_discount_minor=xof_int(ride.rewards_discount_amount),
                client_paid_minor=xof_int(payment.amount),
                driver_payout_minor=xof_int(ride.driver_payout_estimate or 0),
                diddi_contribution_minor=xof_int(ride.rewards_discount_amount),
                payment_reference=str(payment.payment_intent_id or payment.business_reference or payment.id),
                idempotency_key=f"diddigo:ride:{ride.id}:rewards-confirm:v1",
                request_id=str(ride.id),
            )
        except Exception as exc:
            if is_final_refusal(exc):
                # Rewards will never accept this confirm. The reservation must not stay open:
                # release it. The passenger keeps the discount already applied to the payment.
                logger.exception("rewards confirmation refused ride_id=%s", ride.id)
                log_event(
                    "rewards.confirmation.refused",
                    level="error",
                    ride_id=ride.id,
                    status_code=exc.status_code,
                    discount=xof_int(ride.rewards_discount_amount),
                )
                await release_reservation(self.diddirewards, self.ride_repo, ride, reason=CONFIRMATION_REFUSED)
                return
            logger.exception("rewards confirmation deferred ride_id=%s", ride.id)
            log_event("rewards.confirmation.deferred", level="error", ride_id=ride.id)
            return
        if not result.get("consumption_id"):
            log_event("rewards.confirmation.deferred", level="error", ride_id=ride.id, reason="missing_consumption_id")
            return
        ride.rewards_consumption_id = UUID(str(result["consumption_id"]))
        ride.rewards_status = "confirmed"
        await self.ride_repo.save(ride)

    async def _correct_rewards_if_needed(self, ride, payment) -> None:
        if (
            self.diddirewards is None
            or ride.rewards_status not in {"confirmed", "correction_deferred"}
            or ride.rewards_consumption_id is None
            or payment.status not in {PaymentStatus.REFUNDED, PaymentStatus.PARTIALLY_REFUNDED, PaymentStatus.CANCELLED}
        ):
            return
        try:
            result = await self.diddirewards.correct(
                consumption_id=ride.rewards_consumption_id,
                amount_minor=xof_int(ride.rewards_discount_amount or 0),
                reason=payment.status.value,
                payment_reference=str(payment.payment_intent_id or payment.business_reference or payment.id),
                idempotency_key=f"diddigo:ride:{ride.id}:rewards-correct:v1",
                request_id=str(ride.id),
            )
        except Exception:
            logger.exception("rewards correction deferred ride_id=%s", ride.id)
            ride.rewards_status = "correction_deferred"
            await self.ride_repo.save(ride)
            log_event("rewards.correction.deferred", level="error", ride_id=ride.id)
            return
        if not result.get("correction_id"):
            log_event("rewards.correction.deferred", level="error", ride_id=ride.id, reason="missing_correction_id")
            return
        ride.rewards_status = "corrected"
        await self.ride_repo.save(ride)

    async def _reconcile_rewards_if_needed(self, ride, payment) -> None:
        """Ask Rewards to reconcile after a payment transition.

        The call is idempotent and deliberately best-effort: the durable
        payment/rewards event remains available for a later retry when Rewards
        is unavailable.
        """
        if (
            self.diddirewards is None
            or ride.rewards_consumption_id is None
            or payment.status
            not in {
                PaymentStatus.COLLECTED,
                PaymentStatus.SUCCEEDED,
                PaymentStatus.REFUNDED,
                PaymentStatus.PARTIALLY_REFUNDED,
                PaymentStatus.CANCELLED,
            }
        ):
            return
        reconciliation = getattr(self.diddirewards, "reconciliation", None)
        if reconciliation is None:
            return
        try:
            await reconciliation(
                consumption_id=ride.rewards_consumption_id,
                confirmed_discount_minor=xof_int(ride.rewards_discount_amount or 0),
                external_reference=str(ride.id),
                details={"payment_status": payment.status.value, "payment_amount": xof_int(payment.amount)},
                idempotency_key=f"diddigo:ride:{ride.id}:rewards-reconciliation:v1",
                request_id=str(ride.id),
            )
            log_event("rewards.reconciliation.completed", ride_id=ride.id, payment_status=payment.status.value)
        except Exception:
            logger.exception("rewards reconciliation deferred ride_id=%s", ride.id)
            log_event("rewards.reconciliation.deferred", level="error", ride_id=ride.id)

    async def _enqueue_rewards_event(self, ride, payment) -> None:
        """Queue the fact Rewards must hear about this ride (facts protocol v1, Rewards contract 069).

        Every paid ride is reported, with or without a discount: Rewards decides what it is worth
        (referral qualification, ticket 066; driver bonuses, ticket 049). The fact is built now
        and sent unchanged by the `rewards-events` worker until Rewards accepts it.
        """
        fact = await self._rewards_fact(ride, payment)
        if fact is None:
            return
        enqueue = getattr(self.payment_repo, "enqueue_rewards_event", None)
        if enqueue is None:
            return
        await enqueue(event_type=fact["type"], ride_id=ride.id, payload=fact)

    async def _rewards_fact(self, ride, payment) -> dict | None:
        now = datetime.now(UTC)
        common = {
            "schema_version": "1",
            "order_id": str(ride.id),
            "customer_id": str(ride.passenger_user_id),
        }
        if payment.status in {PaymentStatus.COLLECTED, PaymentStatus.SUCCEEDED}:
            occurred_at = _aware(payment.collected_at or payment.paid_at) or now
            driver_user_id = None
            if ride.driver_id is not None:
                lookup = getattr(self.ride_repo, "driver_user_id", None)
                driver_user_id = await lookup(ride.driver_id) if lookup is not None else None
            return {
                **common,
                "fact_id": f"diddigo:order.paid:{ride.id}",
                "type": "order.paid",
                "occurred_at": _iso_utc(min(occurred_at, now)),
                # Total before any Rewards discount, and the discount the customer got.
                "amount_minor": xof_int(ride.final_fare or ride.estimated_fare or 0),
                "discount_minor": xof_int(ride.rewards_discount_amount or 0),
                "currency": ride.currency,
                "payment_method": "cash" if payment.method is PaymentMethod.CASH else "online",
                "professional_id": str(driver_user_id) if driver_user_id else None,
                "parent": None,
                "rewards_reservation_id": str(ride.rewards_reservation_id) if ride.rewards_reservation_id else None,
            }
        if payment.status is PaymentStatus.REFUNDED:
            return {
                **common,
                "fact_id": f"diddigo:order.refunded:{ride.id}",
                "type": "order.refunded",
                "occurred_at": _iso_utc(now),
                "refunded_amount_minor": xof_int(payment.amount),
                "currency": payment.currency,
                "full": True,
            }
        if payment.status is PaymentStatus.PARTIALLY_REFUNDED:
            # DiddiGo does not record how much was given back, and a partial refund changes no
            # count in Rewards (facts decision, amendment 3): nothing is reported.
            log_event("rewards.fact.partial_refund_not_reported", level="warning", ride_id=ride.id)
            return None
        if payment.status is PaymentStatus.CANCELLED:
            return {
                **common,
                "fact_id": f"diddigo:order.cancelled:{ride.id}",
                "type": "order.cancelled",
                "occurred_at": _iso_utc(now),
            }
        return None

    async def _apply_topup_status(
        self,
        topup: DriverTopup,
        *,
        status: TopupStatus,
        provider_status: str,
        paid_at: datetime | None,
        next_action: object = KEEP,
    ) -> DriverTopup:
        topup = await self.payment_repo.mark_topup_status(
            topup.id,
            status,
            provider_status=provider_status,
            paid_at=paid_at,
            next_action=next_action,
        )
        if topup.status is TopupStatus.SUCCEEDED:
            await self._credit_driver_topup(topup)
        return topup

    async def _prepare_cash(self, ride_id: UUID) -> dict:
        ride = await self.ride_repo.find_by_id(ride_id)
        payment = await self.payment_repo.find_by_ride_id(ride_id)
        if payment is None:
            if ride is None:
                raise ApiError(404, ErrorCode.RIDE_NOT_FOUND, "Aucune course trouvee avec cet identifiant.")
            payment = Transaction(
                id=Transaction.new_id(),
                ride_id=ride_id,
                amount=_client_payable_amount(ride),
                currency=ride.currency,
                method=PaymentMethod.CASH,
                status=PaymentStatus.PENDING,
                created_at=datetime.now(UTC),
            )
            await self.payment_repo.save(payment)
        elif payment.method is not PaymentMethod.CASH:
            if payment.status not in {PaymentStatus.FAILED, PaymentStatus.CANCELLED}:
                raise ApiError(
                    409,
                    ErrorCode.PAYMENT_OPERATION_CONFLICT,
                    "Le paiement Mobile Money en cours doit etre finalise ou echouer avant le choix especes.",
                )
            payment = await self.payment_repo.prepare_cash_payment(payment.id)
        return {
            "ride_id": str(payment.ride_id),
            "status": payment.status.value,
            "method": payment.method.value,
            "amount": xof_int(payment.amount),
            "currency": payment.currency,
            "provider": "cash",
            "provider_status": "local",
            "gross_amount": xof_int(ride.final_fare or ride.estimated_fare or 0),
            "discount_amount_minor": xof_int(ride.rewards_discount_amount or 0),
            "client_payable_amount": xof_int(payment.amount),
        }

    async def _prepare_diddipay(
        self,
        ride_id: UUID,
        payment_method: PaymentMethod,
        *,
        payer_user_id: UUID,
        customer_email: str | None,
        customer_phone: str | None,
        mobile_money_network: str | None,
    ) -> dict:
        ride = await self.ride_repo.find_by_id(ride_id)
        if ride is None:
            raise ApiError(404, ErrorCode.RIDE_NOT_FOUND, "Aucune course trouvee avec cet identifiant.")
        amount = _client_payable_amount(ride)
        if amount is None or amount <= 0:
            raise ApiError(409, ErrorCode.PAYMENT_OPERATION_CONFLICT, "Montant de course indisponible.")

        existing = await self.payment_repo.find_by_ride_id(ride_id)
        retrying_terminal_payment = bool(
            existing
            and existing.payment_intent_id
            and existing.status in {PaymentStatus.FAILED, PaymentStatus.CANCELLED}
        )
        if existing and existing.payment_intent_id and not retrying_terminal_payment:
            log_event(
                "payment.prepare.reused",
                ride_id=ride_id,
                payment_id=existing.id,
                payment_intent_id=existing.payment_intent_id,
                status=existing.status.value,
            )
            return _external_payment_payload(existing, next_action=existing.provider_next_action, ride=ride)
        if existing and not retrying_terminal_payment:
            raise ApiError(
                409,
                ErrorCode.PAYMENT_OPERATION_CONFLICT,
                "Une transaction locale existe deja pour cette course.",
            )

        idempotency_key = (
            f"diddigo:ride:{ride_id}:collection:retry:{existing.payment_intent_id}"
            if retrying_terminal_payment and existing is not None
            else f"diddigo:ride:{ride_id}:collection:v1"
        )
        business_reference = f"diddigo:ride:{ride_id}"
        return_token = None
        return_target = _consumer_return_target()
        callback_url = None if return_target else _consumer_return_url()
        if self.return_contexts:
            return_token = await self.return_contexts.create(
                flow="ride_payment",
                surface="consumer",
                user_id=payer_user_id,
                resource_id=ride_id,
            )
            if not return_target:
                callback_url = self.return_contexts.callback_url(callback_url, return_token)
        intent = await (self.diddipay or DiddiPayClient()).create_payment_intent(
            {
                "business_reference": business_reference,
                "amount": xof_int(amount),
                "currency": ride.currency,
                "payer_user_id": str(payer_user_id),
                "payee_user_id": str(ride.driver_id) if ride.driver_id else None,
                "channel": "mobile_money",
                "network": mobile_money_network,
                "customer_email": customer_email,
                "customer_phone": customer_phone,
                **return_fields(return_target, callback_url, return_token),
                "description": f"Course DiddiGo {ride_id}",
                "metadata": {"ride_id": str(ride_id)},
            },
            idempotency_key=idempotency_key,
        )
        status = _payment_status_from_diddipay(str(intent.get("status") or "requires_action"))
        payment_intent_id = UUID(str(intent["id"]))
        if self.return_contexts and return_token:
            await self.return_contexts.bind_payment_intent(return_token, payment_intent_id)
        next_action = _next_action_from_intent(intent)
        provider_status = str(intent.get("status") or status.value)
        if retrying_terminal_payment and existing is not None:
            payment = await self.payment_repo.replace_external_intent(
                existing.id,
                payment_intent_id=payment_intent_id,
                idempotency_key=idempotency_key,
                method=payment_method,
                status=status,
                provider_status=provider_status,
                next_action=next_action,
            )
            log_event(
                "payment.prepare.retried",
                ride_id=ride_id,
                payment_id=payment.id,
                previous_payment_intent_id=existing.payment_intent_id,
                payment_intent_id=payment_intent_id,
            )
        else:
            payment = Transaction(
                id=Transaction.new_id(),
                ride_id=ride_id,
                amount=xof(intent.get("amount") or amount),
                currency=str(intent.get("currency") or ride.currency),
                method=payment_method,
                status=status,
                created_at=datetime.now(UTC),
                payment_intent_id=payment_intent_id,
                business_reference=business_reference,
                idempotency_key=idempotency_key,
                provider_status=provider_status,
                provider_next_action=next_action,
                paid_at=datetime.now(UTC) if status is PaymentStatus.SUCCEEDED else None,
            )
            await self.payment_repo.save(payment)
        log_event(
            "payment.prepare.created",
            ride_id=ride_id,
            payment_id=payment.id,
            payment_intent_id=payment.payment_intent_id,
            method=payment_method.value,
            amount=payment.amount,
            currency=payment.currency,
            provider_status=payment.provider_status,
            has_next_action=next_action is not None,
        )
        return _external_payment_payload(payment, next_action=next_action, ride=ride)

    async def _record_ride_settlement(self, ride, payment) -> None:
        # The method actually collected decides, not the one chosen at ordering: a mobile money
        # ride finally paid in cash still owes its commission (ticket 470).
        payment_status = payment.status
        if ride.driver_id is None:
            return
        if ride.platform_commission is None or ride.driver_payout_estimate is None:
            return
        if payment.method is PaymentMethod.CASH and payment_status is PaymentStatus.COLLECTED:
            await self.payment_repo.record_ledger_entry_once(
                DriverLedgerEntry(
                    id=DriverLedgerEntry.new_id(),
                    driver_id=ride.driver_id,
                    amount=ride.platform_commission,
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
            # DiddiFree pays the discount, the driver gets the full price (decision D6, ticket 039).
            # In cash the driver only collected the discounted amount, so the discount is credited
            # to his wallet. Its own entry type makes it idempotent per ride, like the commission.
            discount = ride.rewards_discount_amount or Decimal("0")
            if discount > 0:
                credited = await self.payment_repo.record_ledger_entry_once(
                    DriverLedgerEntry(
                        id=DriverLedgerEntry.new_id(),
                        driver_id=ride.driver_id,
                        amount=discount,
                        currency=ride.currency,
                        direction=WalletEntryDirection.CREDIT,
                        entry_type=WalletEntryType.REWARDS_DISCOUNT,
                        status=WalletEntryStatus.CONFIRMED,
                        reference_type="ride",
                        reference_id=ride.id,
                        description="Remise DIDDI rendue au chauffeur sur course cash",
                        created_at=datetime.now(UTC),
                    ),
                )
                if credited is not None:
                    log_event(
                        "payment.cash.rewards_discount_credited",
                        ride_id=ride.id,
                        driver_id=ride.driver_id,
                        amount=discount,
                        rewards_reservation_id=ride.rewards_reservation_id,
                        rewards_campaign_id=ride.rewards_campaign_id,
                    )
            return
        is_digital_payment = payment.method is PaymentMethod.MOBILE_MONEY
        if is_digital_payment and payment_status is PaymentStatus.SUCCEEDED:
            await self.payment_repo.record_ledger_entry_once(
                DriverLedgerEntry(
                    id=DriverLedgerEntry.new_id(),
                    driver_id=ride.driver_id,
                    amount=ride.driver_payout_estimate,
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

    async def _credit_driver_topup(self, topup) -> None:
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


def _payment_status_from_diddipay(status: str) -> PaymentStatus:
    normalized = status.strip().lower()
    if normalized in {"expired", "abandoned"}:
        return PaymentStatus.CANCELLED
    try:
        return PaymentStatus(normalized)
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


def _external_payment_payload(payment: Transaction, *, next_action: dict | None, ride=None) -> dict:
    return _with_ride_amounts(
        {
            "ride_id": str(payment.ride_id),
            "status": payment.status.value,
            "method": payment.method.value,
            "amount": xof_int(payment.amount),
            "currency": payment.currency,
            "provider": "diddipay",
            "provider_status": payment.provider_status,
            "payment_intent_id": str(payment.payment_intent_id) if payment.payment_intent_id else None,
            "business_reference": payment.business_reference,
            "next_action": next_action,
        },
        ride,
    )


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _iso_utc(value: datetime) -> str:
    # Rewards refuses an occurred_at more than 5 minutes in the future: callers never pass one.
    return _aware(value).astimezone(UTC).isoformat().replace("+00:00", "Z")


def _with_ride_amounts(payload: dict, ride) -> dict:
    if ride is None:
        return payload
    gross_amount = ride.final_fare or ride.estimated_fare
    discount_amount = ride.rewards_discount_amount or Decimal("0")
    payload.update(
        {
            "gross_amount": xof_int(gross_amount) if gross_amount is not None else None,
            "discount_amount_minor": xof_int(discount_amount),
            "client_payable_amount": xof_int(_client_payable_amount(ride)),
        }
    )
    return payload


def _intent_mismatch_reason(
    intent: dict,
    *,
    amount: Decimal,
    currency: str,
    business_reference: str | None,
) -> str | None:
    """Refuse to move a local row unless the intent is unambiguously the same money.

    An absent field is reported separately from a differing one: the first
    means DiddiPay's read model doesn't carry what we compare on (a contract
    problem to fix), the second means the intent genuinely isn't ours.
    """
    if intent.get("amount") is None or intent.get("currency") is None:
        return "provider response carries no amount/currency to verify against"
    try:
        provider_amount = xof_int(intent["amount"])
    except (TypeError, ValueError):
        return "provider amount is not a number"
    if provider_amount != xof_int(amount) or str(intent["currency"]) != currency:
        return "provider amount/currency differs from the local record"
    if business_reference and intent.get("business_reference") not in {None, business_reference}:
        return "provider business_reference differs from the local record"
    return None


def _next_action_from_intent(intent: dict) -> dict | None:
    attempts = intent.get("attempts") if isinstance(intent.get("attempts"), list) else []
    if not attempts or not isinstance(attempts[0], dict):
        return None
    next_action = attempts[0].get("next_action")
    return next_action if isinstance(next_action, dict) else None


def _consumer_return_target() -> str | None:
    return settings.diddigo_consumer_return_target or None


def _consumer_return_url() -> str | None:
    return settings.diddigo_consumer_return_url or settings.diddigo_payment_callback_url
