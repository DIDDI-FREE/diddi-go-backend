"""Whole francs at the database write, on real Postgres (human's rule, 2026-11-28)."""

from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest

from app_base.core.database import async_session_factory, engine
from app_base.modules.auth.infra.models import UserModel
from app_base.modules.payment.domain.entities import (
    DriverLedgerEntry,
    WalletEntryDirection,
    WalletEntryStatus,
    WalletEntryType,
)
from app_base.modules.payment.infra import models as payment_orm
from app_base.modules.payment.infra.repositories import SqlAlchemyPaymentRepository
from app_base.modules.ride.infra import models as ride_orm
from app_base.modules.ride.infra.repositories import SqlAlchemyRideRepository
from tests.test_rewards_reservation_sweep_sql import _ride


@pytest.mark.asyncio
async def test_ride_amounts_and_wallet_lines_are_stored_as_whole_francs() -> None:
    passenger_id, driver_user_id, driver_id = uuid4(), uuid4(), uuid4()
    async with async_session_factory() as session:
        session.add_all([
            UserModel(id=passenger_id, phone=f"+225{passenger_id.int % 10_000_000_000:010d}", role="user"),
            UserModel(id=driver_user_id, phone=f"+225{driver_user_id.int % 10_000_000_000:010d}", role="user"),
        ])
        await session.flush()
        session.add(ride_orm.DriverProfileModel(
            id=driver_id, user_id=driver_user_id, license_number=f"LIC-{driver_id.hex[:12]}", status="active",
        ))
        row = _ride(passenger_id, status="completed", rewards_status=None, requested_at=datetime.now(UTC))
        session.add(row)
        await session.commit()
        ride_id = row.id

    async with async_session_factory() as session:
        repo = SqlAlchemyRideRepository(session)
        ride = await repo.find_by_id(ride_id)
        ride.final_fare = Decimal("1234.5")
        ride.platform_commission = Decimal("222.3")
        ride.driver_payout_estimate = Decimal("1012.2")
        ride.waiting_fee = Decimal("150.5")
        await repo.save(ride)
        payments = SqlAlchemyPaymentRepository(session)
        await payments.record_ledger_entry_once(DriverLedgerEntry(
            id=DriverLedgerEntry.new_id(), driver_id=driver_id, amount=Decimal("10.5"), currency="XOF",
            direction=WalletEntryDirection.CREDIT, entry_type=WalletEntryType.ADJUSTMENT,
            status=WalletEntryStatus.CONFIRMED, reference_type="test", reference_id=uuid4(),
            description="test", created_at=datetime.now(UTC),
        ))
        await session.commit()

    async with async_session_factory() as session:
        stored = await session.get(ride_orm.RideModel, ride_id)
        wallet = (await SqlAlchemyPaymentRepository(session).get_or_create_wallet(driver_id))
        lines = (await session.execute(
            payment_orm.DriverLedgerEntryModel.__table__.select().where(
                payment_orm.DriverLedgerEntryModel.driver_id == driver_id
            )
        )).all()
    assert stored.final_fare == Decimal("1235")
    assert stored.platform_commission == Decimal("222")
    assert stored.driver_payout_estimate == Decimal("1012")
    assert stored.waiting_fee == Decimal("151")
    assert [line.amount for line in lines] == [Decimal("11")]
    assert wallet.balance == Decimal("11")
    await engine.dispose()
