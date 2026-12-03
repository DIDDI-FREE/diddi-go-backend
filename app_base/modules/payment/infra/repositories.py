"""SQLAlchemy-backed payment repository — replaces the stub that always
returned None from `get_by_ride_id`.

Maps between `payment.domain.entities.Transaction` and the ORM
`TransactionModel` in `payment.infra.models`.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import case, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app_base.core.money import xof
from app_base.core.observability.async_context import CONTEXT_KEY, capture_context
from app_base.modules.payment.domain.entities import (
    KEEP,
    PENDING_PAYMENT_STATUSES,
    PENDING_TOPUP_STATUSES,
    DriverEarningsBucket,
    DriverLedgerEntry,
    DriverTopup,
    DriverWallet,
    DriverWithdrawal,
    DriverWithdrawalQuote,
    DriverWithdrawalVerification,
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
from app_base.modules.payment.infra import models as orm
from app_base.modules.ride.infra.models import RideModel


def _withdrawal_verification_to_domain(
    row: orm.DriverWithdrawalVerificationModel,
) -> DriverWithdrawalVerification:
    return DriverWithdrawalVerification(
        id=row.id,
        driver_id=row.driver_id,
        beneficiary_destination=row.beneficiary_destination,
        recipient_phone=row.recipient_phone,
        code_hash=row.code_hash,
        expires_at=row.expires_at,
        attempt_count=row.attempt_count,
        consumed_at=row.consumed_at,
        created_at=row.created_at,
    )


class SqlAlchemyPaymentRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def commit(self) -> None:
        await self._session.commit()

    async def save(self, transaction: Transaction) -> Transaction:
        row = orm.TransactionModel(
            id=transaction.id,
            ride_id=transaction.ride_id,
            amount=xof(transaction.amount),
            currency=transaction.currency,
            method=transaction.method.value,
            status=transaction.status.value,
            collected_by=transaction.collected_by,
            collected_at=transaction.collected_at,
            created_at=transaction.created_at or datetime.utcnow(),
            payment_intent_id=transaction.payment_intent_id,
            business_reference=transaction.business_reference,
            idempotency_key=transaction.idempotency_key,
            provider_status=transaction.provider_status,
            provider_next_action=transaction.provider_next_action,
            paid_at=transaction.paid_at,
        )
        self._session.add(row)
        await self._session.flush()
        return transaction

    async def find_by_ride_id(self, ride_id: UUID) -> Transaction | None:
        result = await self._session.execute(
            select(orm.TransactionModel).where(orm.TransactionModel.ride_id == ride_id),
        )
        row = result.scalar_one_or_none()
        if row is None:
            return None
        return self._to_domain(row)

    async def find_by_payment_intent_id(self, payment_intent_id: UUID) -> Transaction | None:
        result = await self._session.execute(
            select(orm.TransactionModel).where(orm.TransactionModel.payment_intent_id == payment_intent_id),
        )
        row = result.scalar_one_or_none()
        if row is None:
            return None
        return self._to_domain(row)

    async def update_collected(
        self,
        transaction_id: UUID,
        collected_by: UUID,
        amount: Any,
        collected_at: Any,
    ) -> Transaction:
        row = await self._session.get(orm.TransactionModel, transaction_id)
        if row is None:
            raise LookupError(f"No transaction with id={transaction_id}")
        row.collected_by = collected_by
        row.amount = xof(amount)
        row.collected_at = collected_at
        row.method = PaymentMethod.CASH.value
        row.status = PaymentStatus.COLLECTED.value
        await self._session.flush()
        return self._to_domain(row)

    async def prepare_cash_payment(self, transaction_id: UUID) -> Transaction:
        """Replace a terminal provider attempt with a local cash collection.

        DiddiPay remains the source of history for the discarded provider
        attempt. DiddiGo keeps one current payment state per ride.
        """
        row = await self._session.get(orm.TransactionModel, transaction_id)
        if row is None:
            raise LookupError(f"No transaction with id={transaction_id}")
        row.method = PaymentMethod.CASH.value
        row.status = PaymentStatus.PENDING.value
        row.payment_intent_id = None
        row.business_reference = None
        row.idempotency_key = None
        row.provider_status = "local"
        row.provider_next_action = None
        row.paid_at = None
        await self._session.flush()
        return self._to_domain(row)

    async def mark_external_status(
        self,
        transaction_id: UUID,
        status: Any,
        provider_status: str | None,
        paid_at: Any | None,
        next_action: Any = KEEP,
    ) -> Transaction:
        row = await self._session.get(orm.TransactionModel, transaction_id)
        if row is None:
            raise LookupError(f"No transaction with id={transaction_id}")
        row.status = status.value if isinstance(status, PaymentStatus) else str(status)
        row.provider_status = provider_status
        if paid_at is not None:
            row.paid_at = paid_at
            row.collected_at = paid_at
        if next_action is not KEEP:
            row.provider_next_action = next_action
        await self._session.flush()
        return self._to_domain(row)

    async def find_open_debt_for_passenger(self, passenger_user_id: UUID) -> PassengerDebt | None:
        result = await self._session.execute(
            select(orm.PassengerDebtModel)
            .where(
                orm.PassengerDebtModel.passenger_user_id == passenger_user_id,
                orm.PassengerDebtModel.status != PassengerDebtStatus.SETTLED.value,
            )
            .order_by(orm.PassengerDebtModel.created_at.asc())
            .limit(1)
        )
        row = result.scalar_one_or_none()
        return self._debt_to_domain(row) if row else None

    async def find_debt_by_id(self, debt_id: UUID) -> PassengerDebt | None:
        row = await self._session.get(orm.PassengerDebtModel, debt_id)
        return self._debt_to_domain(row) if row else None

    async def find_debt_by_ride_id(self, ride_id: UUID) -> PassengerDebt | None:
        result = await self._session.execute(
            select(orm.PassengerDebtModel).where(orm.PassengerDebtModel.ride_id == ride_id)
        )
        row = result.scalar_one_or_none()
        return self._debt_to_domain(row) if row else None

    async def list_debts_for_passenger(
        self, passenger_user_id: UUID, *, page: int = 1, page_size: int = 20
    ) -> tuple[list[PassengerDebt], int]:
        criteria = orm.PassengerDebtModel.passenger_user_id == passenger_user_id
        count = await self._session.execute(select(func.count()).select_from(orm.PassengerDebtModel).where(criteria))
        rows = await self._session.execute(
            select(orm.PassengerDebtModel)
            .where(criteria)
            .order_by(orm.PassengerDebtModel.created_at.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        return [self._debt_to_domain(row) for row in rows.scalars().all()], int(count.scalar_one())

    async def save_debt(self, debt: PassengerDebt) -> PassengerDebt:
        row = orm.PassengerDebtModel(
            id=debt.id,
            passenger_user_id=debt.passenger_user_id,
            ride_id=debt.ride_id,
            amount=xof(debt.amount),
            currency=debt.currency,
            status=debt.status.value,
            reason=debt.reason,
            created_at=debt.created_at or datetime.now(UTC),
            updated_at=debt.updated_at or datetime.now(UTC),
            settled_at=debt.settled_at,
            settled_by=debt.settled_by,
        )
        self._session.add(row)
        await self._session.flush()
        return self._debt_to_domain(row)

    async def update_debt_status(
        self,
        debt_id: UUID,
        *,
        status: object,
        settled_at: object | None = None,
        settled_by: UUID | None = None,
    ) -> PassengerDebt:
        row = await self._session.get(orm.PassengerDebtModel, debt_id)
        if row is None:
            raise LookupError(f"No passenger debt with id={debt_id}")
        target = status.value if isinstance(status, PassengerDebtStatus) else str(status)
        row.status = target
        row.updated_at = datetime.now(UTC)
        if settled_at is not None:
            row.settled_at = settled_at
            row.settled_by = settled_by
        await self._session.flush()
        return self._debt_to_domain(row)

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
    ) -> Transaction:
        row = await self._session.get(orm.TransactionModel, transaction_id)
        if row is None:
            raise LookupError(f"No transaction with id={transaction_id}")
        row.payment_intent_id = payment_intent_id
        if business_reference is not None:  # cleared by a switch to cash (ticket 229)
            row.business_reference = business_reference
        row.idempotency_key = idempotency_key
        row.method = method.value if isinstance(method, PaymentMethod) else str(method)
        row.status = status.value if isinstance(status, PaymentStatus) else str(status)
        row.provider_status = provider_status
        row.provider_next_action = next_action
        row.paid_at = None
        row.collected_at = None
        await self._session.flush()
        return self._to_domain(row)

    async def list_stale_transactions(
        self,
        *,
        created_before: datetime,
        created_after: datetime,
        limit: int,
    ) -> list[Transaction]:
        result = await self._session.execute(
            select(orm.TransactionModel)
            .where(
                orm.TransactionModel.payment_intent_id.is_not(None),
                orm.TransactionModel.status.in_([s.value for s in PENDING_PAYMENT_STATUSES]),
                orm.TransactionModel.created_at <= created_before,
                orm.TransactionModel.created_at >= created_after,
            )
            .order_by(orm.TransactionModel.created_at.asc())
            .limit(limit),
        )
        return [self._to_domain(row) for row in result.scalars().all()]

    async def record_webhook_event(
        self,
        *,
        event_id: str,
        payment_intent_id: UUID | None,
        event_type: str,
        business_reference: str | None,
        payload: str,
    ) -> bool:
        stmt = (
            insert(orm.PaymentWebhookEventModel)
            .values(
                id=event_id,
                payment_intent_id=payment_intent_id,
                event_type=event_type,
                business_reference=business_reference,
                payload=payload,
            )
            .on_conflict_do_nothing(index_elements=[orm.PaymentWebhookEventModel.id])
        )
        result = await self._session.execute(stmt)
        return bool(result.rowcount)

    async def enqueue_rewards_event(self, *, event_type: str, ride_id: UUID, payload: dict) -> str:
        now = datetime.now(UTC)
        # Facts protocol: the outbox key is the fact_id, which is also Rewards' Idempotency-Key.
        event_id = str(payload.get("fact_id") or payload.get("event_id") or f"diddigo:{event_type}:{ride_id}")
        stmt = insert(orm.RewardsEventOutboxModel).values(
                id=uuid4(),
                event_id=event_id,
                event_type=event_type,
                ride_id=ride_id,
                # P5: ids of the request that queued the fact, under `_ctx` (standard 10.5).
                # Removed by the Rewards client before sending.
                payload=_with_context(payload),
                status="pending",
                attempts=0,
                next_attempt_at=now,
                created_at=now,
            ).on_conflict_do_nothing(index_elements=[orm.RewardsEventOutboxModel.event_id])
        await self._session.execute(stmt)
        await self._session.flush()
        return event_id

    async def list_due_rewards_events(
        self, *, now: datetime, limit: int, event_types: tuple[str, ...] | None = None
    ) -> list[orm.RewardsEventOutboxModel]:
        conditions = [
            orm.RewardsEventOutboxModel.status.in_(["pending", "retry"]),
            orm.RewardsEventOutboxModel.next_attempt_at <= now,
        ]
        if event_types is not None:
            conditions.append(orm.RewardsEventOutboxModel.event_type.in_(event_types))
        result = await self._session.execute(
            select(orm.RewardsEventOutboxModel)
            .where(*conditions)
            .order_by(orm.RewardsEventOutboxModel.next_attempt_at)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        return list(result.scalars().all())

    async def mark_rewards_event_delivered(self, event: orm.RewardsEventOutboxModel, *, now: datetime) -> None:
        event.status = "delivered"
        event.attempts += 1
        event.delivered_at = now
        event.last_error = None
        await self._session.flush()

    async def mark_rewards_event_failed(
        self, event: orm.RewardsEventOutboxModel, *, now: datetime, error: str
    ) -> None:
        """Refused for good by Rewards (a bug on our side): kept for a human, never resent."""
        event.status = "failed"
        event.attempts += 1
        event.last_error = error[:2000]
        await self._session.flush()

    async def find_ledger_entry(
        self, *, driver_id: UUID, entry_type: str, reference_type: str, reference_id: UUID
    ) -> DriverLedgerEntry | None:
        result = await self._session.execute(
            select(orm.DriverLedgerEntryModel).where(
                orm.DriverLedgerEntryModel.driver_id == driver_id,
                orm.DriverLedgerEntryModel.entry_type == entry_type,
                orm.DriverLedgerEntryModel.reference_type == reference_type,
                orm.DriverLedgerEntryModel.reference_id == reference_id,
            )
        )
        row = result.scalar_one_or_none()
        return self._ledger_to_domain(row) if row is not None else None

    async def mark_rewards_event_retry(
        self,
        event: orm.RewardsEventOutboxModel,
        *,
        now: datetime,
        next_attempt_at: datetime,
        error: str,
    ) -> None:
        event.status = "retry"
        event.attempts += 1
        event.next_attempt_at = next_attempt_at
        event.last_error = error[:2000]
        await self._session.flush()

    async def get_or_create_wallet(self, driver_id: UUID, *, currency: str = "XOF") -> DriverWallet:
        result = await self._session.execute(
            select(orm.DriverWalletModel).where(orm.DriverWalletModel.driver_id == driver_id),
        )
        row = result.scalar_one_or_none()
        if row is None:
            stmt = (
                insert(orm.DriverWalletModel)
                .values(
                    id=DriverWallet.new_id(),
                    driver_id=driver_id,
                    balance=Decimal("0"),
                    currency=currency,
                )
                .on_conflict_do_nothing(index_elements=[orm.DriverWalletModel.driver_id])
            )
            await self._session.execute(stmt)
            result = await self._session.execute(
                select(orm.DriverWalletModel).where(orm.DriverWalletModel.driver_id == driver_id),
            )
            row = result.scalar_one()
        return self._wallet_to_domain(row)

    async def withdrawal_reserved_total(self, driver_id: UUID) -> Decimal:
        result = await self._session.execute(
            select(func.coalesce(func.sum(orm.DriverWithdrawalModel.amount), 0)).where(
                orm.DriverWithdrawalModel.driver_id == driver_id,
                orm.DriverWithdrawalModel.status.in_(("reserved", "processing")),
            )
        )
        return Decimal(str(result.scalar_one()))

    async def list_ledger_entries(
        self,
        driver_id: UUID,
        *,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[DriverLedgerEntry], int]:
        count_result = await self._session.execute(
            select(func.count())
            .select_from(orm.DriverLedgerEntryModel)
            .where(
                orm.DriverLedgerEntryModel.driver_id == driver_id,
            ),
        )
        total = int(count_result.scalar_one())
        result = await self._session.execute(
            select(orm.DriverLedgerEntryModel)
            .where(orm.DriverLedgerEntryModel.driver_id == driver_id)
            .order_by(orm.DriverLedgerEntryModel.created_at.desc())
            .offset((page - 1) * page_size)
            .limit(page_size),
        )
        return [self._ledger_to_domain(row) for row in result.scalars().all()], total

    async def summarize_driver_earnings(
        self,
        driver_id: UUID,
        *,
        period: str,
        start: datetime,
        end: datetime,
    ) -> list[DriverEarningsBucket]:
        """Aggregate settled ride economics and payouts in local business time."""

        acquired_statuses = (PaymentStatus.COLLECTED.value, PaymentStatus.SUCCEEDED.value)
        pending_statuses = (
            PaymentStatus.PENDING.value,
            PaymentStatus.REQUIRES_ACTION.value,
            PaymentStatus.PROCESSING.value,
            PaymentStatus.DISPUTED.value,
        )
        local_settled_at = func.timezone(
            "Africa/Abidjan",
            case(
                (
                    orm.TransactionModel.status.in_(acquired_statuses),
                    func.coalesce(
                        orm.TransactionModel.collected_at,
                        orm.TransactionModel.paid_at,
                        RideModel.completed_at,
                    ),
                ),
                else_=orm.TransactionModel.created_at,
            ),
        )
        ride_bucket = func.date_trunc(period, local_settled_at).label("bucket")
        utc_start = start.astimezone(UTC).replace(tzinfo=None)
        utc_end = end.astimezone(UTC).replace(tzinfo=None)
        rides_result = await self._session.execute(
            select(
                ride_bucket,
                func.coalesce(
                    func.sum(
                        case(
                            (orm.TransactionModel.status.in_(acquired_statuses), RideModel.driver_payout_estimate),
                            else_=0,
                        )
                    ),
                    0,
                ).label("ride_earnings"),
                func.coalesce(
                    func.sum(
                        case(
                            (orm.TransactionModel.status.in_(acquired_statuses), RideModel.platform_commission),
                            else_=0,
                        )
                    ),
                    0,
                ).label("platform_commissions"),
                func.coalesce(
                    func.sum(
                        case(
                            (orm.TransactionModel.status.in_(pending_statuses), RideModel.driver_payout_estimate),
                            else_=0,
                        )
                    ),
                    0,
                ).label("pending_or_disputed"),
            )
            .select_from(orm.TransactionModel)
            .join(RideModel, RideModel.id == orm.TransactionModel.ride_id)
            .where(
                RideModel.driver_id == driver_id,
                RideModel.status == "completed",
                local_settled_at >= utc_start,
                local_settled_at < utc_end,
            )
            .group_by(ride_bucket)
            .order_by(ride_bucket)
        )

        buckets: dict[date, DriverEarningsBucket] = {}
        for row in rides_result:
            bucket_date = row.bucket.date()
            buckets[bucket_date] = DriverEarningsBucket(
                period_start=bucket_date,
                ride_earnings=Decimal(str(row.ride_earnings)),
                platform_commissions=Decimal(str(row.platform_commissions)),
                pending_or_disputed=Decimal(str(row.pending_or_disputed)),
            )

        local_withdrawal_at = func.timezone("Africa/Abidjan", orm.DriverWithdrawalModel.succeeded_at)
        withdrawal_bucket = func.date_trunc(period, local_withdrawal_at).label("bucket")
        withdrawals_result = await self._session.execute(
            select(withdrawal_bucket, func.coalesce(func.sum(orm.DriverWithdrawalModel.amount), 0).label("total"))
            .where(
                orm.DriverWithdrawalModel.driver_id == driver_id,
                orm.DriverWithdrawalModel.status == WithdrawalStatus.SUCCEEDED.value,
                local_withdrawal_at >= utc_start,
                local_withdrawal_at < utc_end,
            )
            .group_by(withdrawal_bucket)
            .order_by(withdrawal_bucket)
        )
        for row in withdrawals_result:
            bucket_date = row.bucket.date()
            current = buckets.get(bucket_date, DriverEarningsBucket(period_start=bucket_date))
            buckets[bucket_date] = replace(current, withdrawals_succeeded=Decimal(str(row.total)))

        # Bonuses paid into the wallet (ticket 086): confirmed `rewards_bonus` credits, by the
        # day they were credited, in the business timezone.
        local_credit_at = func.timezone("Africa/Abidjan", orm.DriverLedgerEntryModel.created_at)
        bonus_bucket = func.date_trunc(period, local_credit_at).label("bucket")
        bonuses_result = await self._session.execute(
            select(bonus_bucket, func.coalesce(func.sum(orm.DriverLedgerEntryModel.amount), 0).label("total"))
            .where(
                orm.DriverLedgerEntryModel.driver_id == driver_id,
                orm.DriverLedgerEntryModel.entry_type == WalletEntryType.REWARDS_BONUS.value,
                orm.DriverLedgerEntryModel.direction == WalletEntryDirection.CREDIT.value,
                orm.DriverLedgerEntryModel.status == WalletEntryStatus.CONFIRMED.value,
                local_credit_at >= utc_start,
                local_credit_at < utc_end,
            )
            .group_by(bonus_bucket)
            .order_by(bonus_bucket)
        )
        for row in bonuses_result:
            bucket_date = row.bucket.date()
            current = buckets.get(bucket_date, DriverEarningsBucket(period_start=bucket_date))
            buckets[bucket_date] = replace(current, bonuses=Decimal(str(row.total)))
        return sorted(buckets.values(), key=lambda bucket: bucket.period_start)

    async def record_ledger_entry_once(self, entry: DriverLedgerEntry) -> DriverLedgerEntry | None:
        await self.get_or_create_wallet(entry.driver_id, currency=entry.currency)
        stmt = (
            insert(orm.DriverLedgerEntryModel)
            .values(
                id=entry.id,
                driver_id=entry.driver_id,
                amount=xof(entry.amount),
                currency=entry.currency,
                direction=entry.direction.value,
                entry_type=entry.entry_type.value,
                status=entry.status.value,
                reference_type=entry.reference_type,
                reference_id=entry.reference_id,
                description=entry.description,
                created_at=entry.created_at or datetime.utcnow(),
            )
            .on_conflict_do_nothing(
                index_elements=[
                    orm.DriverLedgerEntryModel.driver_id,
                    orm.DriverLedgerEntryModel.entry_type,
                    orm.DriverLedgerEntryModel.reference_type,
                    orm.DriverLedgerEntryModel.reference_id,
                ],
            )
        )
        result = await self._session.execute(stmt)
        if not result.rowcount:
            return None

        wallet_result = await self._session.execute(
            select(orm.DriverWalletModel).where(orm.DriverWalletModel.driver_id == entry.driver_id),
        )
        wallet = wallet_result.scalar_one()
        if entry.status is WalletEntryStatus.CONFIRMED:
            delta = xof(entry.amount) if entry.direction is WalletEntryDirection.CREDIT else -xof(entry.amount)
            wallet.balance = Decimal(str(wallet.balance)) + Decimal(str(delta))
            wallet.updated_at = datetime.utcnow()
        await self._session.flush()
        return entry

    async def save_topup(self, topup: DriverTopup) -> DriverTopup:
        row = orm.DriverTopupModel(
            id=topup.id,
            driver_id=topup.driver_id,
            amount=xof(topup.amount),
            currency=topup.currency,
            method=topup.method.value,
            status=topup.status.value,
            payment_intent_id=topup.payment_intent_id,
            business_reference=topup.business_reference,
            idempotency_key=topup.idempotency_key,
            provider_status=topup.provider_status,
            provider_next_action=topup.provider_next_action,
            created_at=topup.created_at or datetime.utcnow(),
            paid_at=topup.paid_at,
        )
        self._session.add(row)
        await self._session.flush()
        return topup

    async def find_topup_by_id(self, topup_id: UUID) -> DriverTopup | None:
        row = await self._session.get(orm.DriverTopupModel, topup_id)
        return self._topup_to_domain(row) if row else None

    async def find_topup_by_payment_intent_id(self, payment_intent_id: UUID) -> DriverTopup | None:
        result = await self._session.execute(
            select(orm.DriverTopupModel).where(orm.DriverTopupModel.payment_intent_id == payment_intent_id),
        )
        row = result.scalar_one_or_none()
        return self._topup_to_domain(row) if row else None

    async def mark_topup_status(
        self,
        topup_id: UUID,
        status: Any,
        provider_status: str | None,
        paid_at: Any | None,
        next_action: Any = KEEP,
    ) -> DriverTopup:
        row = await self._session.get(orm.DriverTopupModel, topup_id)
        if row is None:
            raise LookupError(f"No topup with id={topup_id}")
        row.status = status.value if isinstance(status, TopupStatus) else str(status)
        row.provider_status = provider_status
        if paid_at is not None:
            row.paid_at = paid_at
        if next_action is not KEEP:
            row.provider_next_action = next_action
        await self._session.flush()
        return self._topup_to_domain(row)

    async def list_stale_topups(
        self,
        *,
        created_before: datetime,
        created_after: datetime,
        limit: int,
    ) -> list[DriverTopup]:
        result = await self._session.execute(
            select(orm.DriverTopupModel)
            .where(
                orm.DriverTopupModel.payment_intent_id.is_not(None),
                orm.DriverTopupModel.status.in_([s.value for s in PENDING_TOPUP_STATUSES]),
                orm.DriverTopupModel.created_at <= created_before,
                orm.DriverTopupModel.created_at >= created_after,
            )
            .order_by(orm.DriverTopupModel.created_at.asc())
            .limit(limit),
        )
        return [self._topup_to_domain(row) for row in result.scalars().all()]

    async def save_withdrawal_quote(self, quote: DriverWithdrawalQuote) -> DriverWithdrawalQuote:
        self._session.add(
            orm.DriverWithdrawalQuoteModel(
                id=quote.id,
                driver_id=quote.driver_id,
                amount=xof(quote.amount),
                fees=xof(quote.fees),
                net_amount=xof(quote.net_amount),
                currency=quote.currency,
                expires_at=quote.expires_at,
                created_at=quote.created_at or datetime.now(UTC),
            )
        )
        await self._session.flush()
        return quote

    async def save_withdrawal_verification(
        self, verification: DriverWithdrawalVerification
    ) -> DriverWithdrawalVerification:
        self._session.add(
            orm.DriverWithdrawalVerificationModel(
                id=verification.id,
                driver_id=verification.driver_id,
                beneficiary_destination=verification.beneficiary_destination,
                recipient_phone=verification.recipient_phone,
                code_hash=verification.code_hash,
                expires_at=verification.expires_at,
                attempt_count=verification.attempt_count,
                consumed_at=verification.consumed_at,
                created_at=verification.created_at or datetime.now(UTC),
            )
        )
        await self._session.flush()
        return verification

    async def find_latest_withdrawal_verification(
        self, driver_id: UUID
    ) -> DriverWithdrawalVerification | None:
        result = await self._session.execute(
            select(orm.DriverWithdrawalVerificationModel)
            .where(orm.DriverWithdrawalVerificationModel.driver_id == driver_id)
            .order_by(orm.DriverWithdrawalVerificationModel.created_at.desc())
            .limit(1)
        )
        row = result.scalar_one_or_none()
        return _withdrawal_verification_to_domain(row) if row is not None else None

    async def consume_withdrawal_verification(
        self,
        verification_id: UUID,
        *,
        driver_id: UUID,
        beneficiary_destination: dict[str, Any],
        code_hash: str,
        max_attempts: int,
        now: datetime,
    ) -> DriverWithdrawalVerification:
        result = await self._session.execute(
            select(orm.DriverWithdrawalVerificationModel)
            .where(orm.DriverWithdrawalVerificationModel.id == verification_id)
            .with_for_update()
        )
        row = result.scalar_one_or_none()
        if row is None or row.driver_id != driver_id:
            raise LookupError("WITHDRAWAL_VERIFICATION_NOT_FOUND")
        if row.consumed_at is not None:
            raise LookupError("WITHDRAWAL_VERIFICATION_USED")
        if row.expires_at <= now:
            raise LookupError("WITHDRAWAL_VERIFICATION_EXPIRED")
        if row.attempt_count >= max_attempts:
            raise LookupError("WITHDRAWAL_VERIFICATION_LOCKED")
        if row.beneficiary_destination != beneficiary_destination or row.code_hash != code_hash:
            row.attempt_count += 1
            await self._session.flush()
            if row.attempt_count >= max_attempts:
                raise LookupError("WITHDRAWAL_VERIFICATION_LOCKED")
            raise LookupError("WITHDRAWAL_VERIFICATION_INVALID")
        row.consumed_at = now
        await self._session.flush()
        return _withdrawal_verification_to_domain(row)

    async def reserve_withdrawal_from_quote(self, withdrawal: DriverWithdrawal, *, now: datetime) -> DriverWithdrawal:
        quote_result = await self._session.execute(
            select(orm.DriverWithdrawalQuoteModel)
            .where(orm.DriverWithdrawalQuoteModel.id == withdrawal.quote_id)
            .with_for_update()
        )
        quote = quote_result.scalar_one_or_none()
        if quote is None or quote.driver_id != withdrawal.driver_id:
            raise LookupError("WITHDRAWAL_QUOTE_NOT_FOUND")
        if quote.consumed_at is not None:
            existing = await self._session.execute(
                select(orm.DriverWithdrawalModel).where(orm.DriverWithdrawalModel.quote_id == withdrawal.quote_id)
            )
            row = existing.scalar_one_or_none()
            if row is not None:
                if row.beneficiary_destination is None and withdrawal.beneficiary_destination is not None:
                    row.beneficiary_destination = withdrawal.beneficiary_destination
                    await self._session.flush()
                return self._withdrawal_to_domain(row)
            raise LookupError("WITHDRAWAL_QUOTE_ALREADY_USED")
        expires_at = quote.expires_at
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        if expires_at <= now:
            raise LookupError("WITHDRAWAL_QUOTE_EXPIRED")

        withdrawal.amount = Decimal(str(quote.amount))
        withdrawal.fees = Decimal(str(quote.fees))
        withdrawal.net_amount = Decimal(str(quote.net_amount))
        withdrawal.currency = quote.currency

        wallet_result = await self._session.execute(
            select(orm.DriverWalletModel)
            .where(orm.DriverWalletModel.driver_id == withdrawal.driver_id)
            .with_for_update()
        )
        wallet = wallet_result.scalar_one_or_none()
        if wallet is None:
            await self.get_or_create_wallet(withdrawal.driver_id, currency=withdrawal.currency)
            wallet_result = await self._session.execute(
                select(orm.DriverWalletModel)
                .where(orm.DriverWalletModel.driver_id == withdrawal.driver_id)
                .with_for_update()
            )
            wallet = wallet_result.scalar_one()
        if Decimal(str(wallet.balance)) < withdrawal.amount:
            raise LookupError("WITHDRAWAL_BALANCE_INSUFFICIENT")

        row = orm.DriverWithdrawalModel(
            id=withdrawal.id,
            driver_id=withdrawal.driver_id,
            quote_id=withdrawal.quote_id,
            amount=xof(withdrawal.amount),
            fees=xof(withdrawal.fees),
            net_amount=xof(withdrawal.net_amount),
            currency=withdrawal.currency,
            beneficiary_reference=withdrawal.beneficiary_reference,
            beneficiary_destination=withdrawal.beneficiary_destination,
            status=WithdrawalStatus.RESERVED.value,
            business_reference=withdrawal.business_reference,
            idempotency_key=withdrawal.idempotency_key,
            created_at=now,
            reserved_at=now,
            updated_at=now,
        )
        self._session.add(row)
        quote.consumed_at = now
        wallet.balance = Decimal(str(wallet.balance)) - withdrawal.amount
        wallet.updated_at = now
        self._session.add(
            orm.DriverLedgerEntryModel(
                id=DriverLedgerEntry.new_id(),
                driver_id=withdrawal.driver_id,
                amount=xof(withdrawal.amount),
                currency=withdrawal.currency,
                direction=WalletEntryDirection.DEBIT.value,
                entry_type=WalletEntryType.WITHDRAWAL_RESERVED.value,
                status=WalletEntryStatus.CONFIRMED.value,
                reference_type="driver_withdrawal",
                reference_id=withdrawal.id,
                description="Montant reserve pour retrait chauffeur",
                created_at=now,
            )
        )
        await self._session.flush()
        return self._withdrawal_to_domain(row)

    async def find_withdrawal_by_id(self, withdrawal_id: UUID) -> DriverWithdrawal | None:
        row = await self._session.get(orm.DriverWithdrawalModel, withdrawal_id)
        return self._withdrawal_to_domain(row) if row else None

    async def find_withdrawal_by_quote_id(self, quote_id: UUID) -> DriverWithdrawal | None:
        result = await self._session.execute(
            select(orm.DriverWithdrawalModel).where(orm.DriverWithdrawalModel.quote_id == quote_id)
        )
        row = result.scalar_one_or_none()
        return self._withdrawal_to_domain(row) if row else None

    async def find_withdrawal_by_payout_id(self, payout_id: UUID) -> DriverWithdrawal | None:
        result = await self._session.execute(
            select(orm.DriverWithdrawalModel).where(orm.DriverWithdrawalModel.payout_id == payout_id)
        )
        row = result.scalar_one_or_none()
        return self._withdrawal_to_domain(row) if row else None

    async def find_withdrawal_by_business_reference(self, business_reference: str) -> DriverWithdrawal | None:
        result = await self._session.execute(
            select(orm.DriverWithdrawalModel).where(orm.DriverWithdrawalModel.business_reference == business_reference)
        )
        row = result.scalar_one_or_none()
        return self._withdrawal_to_domain(row) if row else None

    async def list_withdrawals(
        self, driver_id: UUID, *, page: int = 1, page_size: int = 20
    ) -> tuple[list[DriverWithdrawal], int]:
        total = int(
            (
                await self._session.execute(
                    select(func.count())
                    .select_from(orm.DriverWithdrawalModel)
                    .where(orm.DriverWithdrawalModel.driver_id == driver_id)
                )
            ).scalar_one()
        )
        rows = await self._session.execute(
            select(orm.DriverWithdrawalModel)
            .where(orm.DriverWithdrawalModel.driver_id == driver_id)
            .order_by(orm.DriverWithdrawalModel.created_at.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        return [self._withdrawal_to_domain(row) for row in rows.scalars().all()], total

    async def list_stale_withdrawals(self, *, updated_before: datetime, limit: int) -> list[DriverWithdrawal]:
        rows = await self._session.execute(
            select(orm.DriverWithdrawalModel)
            .where(
                orm.DriverWithdrawalModel.status.in_(("reserved", "processing")),
                orm.DriverWithdrawalModel.updated_at <= updated_before,
            )
            .order_by(orm.DriverWithdrawalModel.updated_at.asc())
            .limit(limit)
        )
        return [self._withdrawal_to_domain(row) for row in rows.scalars().all()]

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
    ) -> DriverWithdrawal:
        result = await self._session.execute(
            select(orm.DriverWithdrawalModel).where(orm.DriverWithdrawalModel.id == withdrawal_id).with_for_update()
        )
        row = result.scalar_one()
        target = status if isinstance(status, WithdrawalStatus) else WithdrawalStatus(str(status))
        if row.status in (WithdrawalStatus.SUCCEEDED.value, WithdrawalStatus.RELEASED.value):
            return self._withdrawal_to_domain(row)
        row.payout_id = payout_id or row.payout_id
        row.provider_status = provider_status
        row.failure_code = failure_code
        row.failure_message = failure_message
        row.updated_at = now
        if target is WithdrawalStatus.SUCCEEDED:
            row.status = target.value
            row.succeeded_at = now
            await self._insert_withdrawal_ledger_once(
                row, WalletEntryType.WITHDRAWAL_SUCCEEDED, WalletEntryDirection.DEBIT, now
            )
        elif target in (WithdrawalStatus.FAILED, WithdrawalStatus.RELEASED):
            row.status = WithdrawalStatus.RELEASED.value
            row.released_at = now
            inserted = await self._insert_withdrawal_ledger_once(
                row, WalletEntryType.WITHDRAWAL_RELEASED, WalletEntryDirection.CREDIT, now
            )
            if inserted:
                wallet_result = await self._session.execute(
                    select(orm.DriverWalletModel)
                    .where(orm.DriverWalletModel.driver_id == row.driver_id)
                    .with_for_update()
                )
                wallet = wallet_result.scalar_one()
                wallet.balance = Decimal(str(wallet.balance)) + Decimal(str(row.amount))
                wallet.updated_at = now
        else:
            row.status = target.value
        await self._session.flush()
        return self._withdrawal_to_domain(row)

    async def _insert_withdrawal_ledger_once(
        self,
        row: orm.DriverWithdrawalModel,
        entry_type: WalletEntryType,
        direction: WalletEntryDirection,
        now: datetime,
    ) -> bool:
        stmt = (
            insert(orm.DriverLedgerEntryModel)
            .values(
                id=DriverLedgerEntry.new_id(),
                driver_id=row.driver_id,
                amount=xof(row.amount),
                currency=row.currency,
                direction=direction.value,
                entry_type=entry_type.value,
                status=WalletEntryStatus.CONFIRMED.value,
                reference_type="driver_withdrawal",
                reference_id=row.id,
                description=entry_type.value,
                created_at=now,
            )
            .on_conflict_do_nothing(
                index_elements=[
                    orm.DriverLedgerEntryModel.driver_id,
                    orm.DriverLedgerEntryModel.entry_type,
                    orm.DriverLedgerEntryModel.reference_type,
                    orm.DriverLedgerEntryModel.reference_id,
                ]
            )
        )
        result = await self._session.execute(stmt)
        return bool(result.rowcount)

    @staticmethod
    def _to_domain(row: orm.TransactionModel) -> Transaction:
        return Transaction(
            id=row.id,
            ride_id=row.ride_id,
            amount=Decimal(str(row.amount)),
            currency=row.currency,
            method=PaymentMethod(row.method),
            status=PaymentStatus(row.status),
            collected_by=row.collected_by,
            collected_at=row.collected_at,
            created_at=row.created_at,
            payment_intent_id=row.payment_intent_id,
            business_reference=row.business_reference,
            idempotency_key=row.idempotency_key,
            provider_status=row.provider_status,
            provider_next_action=row.provider_next_action,
            paid_at=row.paid_at,
        )

    @staticmethod
    def _debt_to_domain(row: orm.PassengerDebtModel) -> PassengerDebt:
        return PassengerDebt(
            id=row.id,
            passenger_user_id=row.passenger_user_id,
            ride_id=row.ride_id,
            amount=Decimal(str(row.amount)),
            currency=row.currency,
            status=PassengerDebtStatus(row.status),
            reason=row.reason,
            created_at=row.created_at,
            updated_at=row.updated_at,
            settled_at=row.settled_at,
            settled_by=row.settled_by,
        )

    @staticmethod
    def _wallet_to_domain(row: orm.DriverWalletModel) -> DriverWallet:
        return DriverWallet(
            id=row.id,
            driver_id=row.driver_id,
            balance=Decimal(str(row.balance)),
            currency=row.currency,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )

    @staticmethod
    def _ledger_to_domain(row: orm.DriverLedgerEntryModel) -> DriverLedgerEntry:
        return DriverLedgerEntry(
            id=row.id,
            driver_id=row.driver_id,
            amount=Decimal(str(row.amount)),
            currency=row.currency,
            direction=WalletEntryDirection(row.direction),
            entry_type=WalletEntryType(row.entry_type),
            status=WalletEntryStatus(row.status),
            reference_type=row.reference_type,
            reference_id=row.reference_id,
            description=row.description,
            created_at=row.created_at,
        )

    @staticmethod
    def _topup_to_domain(row: orm.DriverTopupModel) -> DriverTopup:
        return DriverTopup(
            id=row.id,
            driver_id=row.driver_id,
            amount=Decimal(str(row.amount)),
            currency=row.currency,
            method=PaymentMethod(row.method),
            status=TopupStatus(row.status),
            payment_intent_id=row.payment_intent_id,
            business_reference=row.business_reference,
            idempotency_key=row.idempotency_key,
            provider_status=row.provider_status,
            provider_next_action=row.provider_next_action,
            created_at=row.created_at,
            paid_at=row.paid_at,
        )

    @staticmethod
    def _withdrawal_to_domain(row: orm.DriverWithdrawalModel) -> DriverWithdrawal:
        return DriverWithdrawal(
            id=row.id,
            driver_id=row.driver_id,
            quote_id=row.quote_id,
            amount=Decimal(str(row.amount)),
            fees=Decimal(str(row.fees)),
            net_amount=Decimal(str(row.net_amount)),
            currency=row.currency,
            beneficiary_reference=row.beneficiary_reference,
            beneficiary_destination=row.beneficiary_destination,
            status=WithdrawalStatus(row.status),
            payout_id=row.payout_id,
            business_reference=row.business_reference,
            idempotency_key=row.idempotency_key,
            provider_status=row.provider_status,
            failure_code=row.failure_code,
            failure_message=row.failure_message,
            created_at=row.created_at,
            reserved_at=row.reserved_at,
            succeeded_at=row.succeeded_at,
            released_at=row.released_at,
            updated_at=row.updated_at,
        )


def _with_context(payload: dict) -> dict:
    carrier = capture_context()
    return {**payload, CONTEXT_KEY: carrier} if carrier else payload
