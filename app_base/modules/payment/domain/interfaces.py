"""Payment domain interfaces."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Protocol
from uuid import UUID

from app_base.modules.payment.domain.entities import (
    KEEP,
    DriverEarningsBucket,
    DriverLedgerEntry,
    DriverTopup,
    DriverWallet,
    DriverWithdrawal,
    DriverWithdrawalQuote,
    DriverWithdrawalVerification,
    PassengerDebt,
    Transaction,
)


class PaymentRepository(Protocol):
    async def commit(self) -> None: ...

    async def save(self, transaction: Transaction) -> Transaction: ...

    async def find_by_ride_id(self, ride_id: UUID) -> Transaction | None: ...

    async def find_by_payment_intent_id(self, payment_intent_id: UUID) -> Transaction | None: ...

    async def find_open_debt_for_passenger(self, passenger_user_id: UUID) -> PassengerDebt | None: ...

    async def find_debt_by_id(self, debt_id: UUID) -> PassengerDebt | None: ...

    async def find_debt_by_ride_id(self, ride_id: UUID) -> PassengerDebt | None: ...

    async def list_debts_for_passenger(
        self, passenger_user_id: UUID, *, page: int = 1, page_size: int = 20
    ) -> tuple[list[PassengerDebt], int]: ...

    async def save_debt(self, debt: PassengerDebt) -> PassengerDebt: ...

    async def update_debt_status(
        self,
        debt_id: UUID,
        *,
        status: object,
        settled_at: object | None = None,
        settled_by: UUID | None = None,
    ) -> PassengerDebt: ...

    async def update_collected(
        self,
        transaction_id: UUID,
        collected_by: UUID,
        amount: object,
        collected_at: object,
    ) -> Transaction: ...

    async def prepare_cash_payment(self, transaction_id: UUID) -> Transaction: ...

    async def mark_external_status(
        self,
        transaction_id: UUID,
        status: object,
        provider_status: str | None,
        paid_at: object | None,
        next_action: Any = KEEP,
    ) -> Transaction: ...

    async def replace_external_intent(
        self,
        transaction_id: UUID,
        *,
        payment_intent_id: UUID,
        idempotency_key: str,
        method: object,
        status: object,
        provider_status: str,
        next_action: dict[str, Any] | None,
        business_reference: str | None = None,
    ) -> Transaction: ...

    async def list_stale_transactions(
        self,
        *,
        created_before: datetime,
        created_after: datetime,
        limit: int,
    ) -> list[Transaction]:
        """Provider-backed transactions still awaiting a final DiddiPay callback."""
        ...

    async def record_webhook_event(
        self,
        *,
        event_id: str,
        payment_intent_id: UUID | None,
        event_type: str,
        business_reference: str | None,
        payload: str,
    ) -> bool:
        """Return False when the event has already been processed."""
        ...

    async def get_or_create_wallet(self, driver_id: UUID, *, currency: str = "XOF") -> DriverWallet: ...

    async def withdrawal_reserved_total(self, driver_id: UUID) -> object: ...

    async def find_withdrawal_by_quote_id(self, quote_id: UUID) -> DriverWithdrawal | None: ...

    async def save_withdrawal_verification(
        self, verification: DriverWithdrawalVerification
    ) -> DriverWithdrawalVerification: ...

    async def find_latest_withdrawal_verification(
        self, driver_id: UUID
    ) -> DriverWithdrawalVerification | None: ...

    async def consume_withdrawal_verification(
        self,
        verification_id: UUID,
        *,
        driver_id: UUID,
        beneficiary_destination: dict[str, Any],
        code_hash: str,
        max_attempts: int,
        now: datetime,
    ) -> DriverWithdrawalVerification: ...

    async def list_ledger_entries(
        self,
        driver_id: UUID,
        *,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[DriverLedgerEntry], int]: ...

    async def summarize_driver_earnings(
        self,
        driver_id: UUID,
        *,
        period: str,
        start: datetime,
        end: datetime,
    ) -> list[DriverEarningsBucket]: ...

    async def record_ledger_entry_once(self, entry: DriverLedgerEntry) -> DriverLedgerEntry | None:
        """Return None when the same entry was already recorded."""
        ...

    async def save_topup(self, topup: DriverTopup) -> DriverTopup: ...

    async def find_topup_by_id(self, topup_id: UUID) -> DriverTopup | None: ...

    async def find_topup_by_payment_intent_id(self, payment_intent_id: UUID) -> DriverTopup | None: ...

    async def mark_topup_status(
        self,
        topup_id: UUID,
        status: object,
        provider_status: str | None,
        paid_at: object | None,
        next_action: Any = KEEP,
    ) -> DriverTopup: ...

    async def list_stale_topups(
        self,
        *,
        created_before: datetime,
        created_after: datetime,
        limit: int,
    ) -> list[DriverTopup]:
        """Topups still awaiting a final DiddiPay callback."""
        ...

    async def save_withdrawal_quote(self, quote: DriverWithdrawalQuote) -> DriverWithdrawalQuote: ...

    async def reserve_withdrawal_from_quote(
        self, withdrawal: DriverWithdrawal, *, now: datetime
    ) -> DriverWithdrawal: ...

    async def find_withdrawal_by_id(self, withdrawal_id: UUID) -> DriverWithdrawal | None: ...

    async def find_withdrawal_by_payout_id(self, payout_id: UUID) -> DriverWithdrawal | None: ...

    async def find_withdrawal_by_business_reference(self, business_reference: str) -> DriverWithdrawal | None: ...

    async def list_withdrawals(
        self, driver_id: UUID, *, page: int = 1, page_size: int = 20
    ) -> tuple[list[DriverWithdrawal], int]: ...

    async def list_stale_withdrawals(self, *, updated_before: datetime, limit: int) -> list[DriverWithdrawal]: ...

    async def mark_withdrawal_provider_state(
        self,
        withdrawal_id: UUID,
        *,
        status: object,
        payout_id: UUID | None,
        provider_status: str | None,
        failure_code: str | None = None,
        failure_message: str | None = None,
        now: datetime,
    ) -> DriverWithdrawal: ...
