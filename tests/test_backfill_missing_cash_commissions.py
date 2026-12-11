"""The back-fill tool books the commission of cash rides that never got it (ticket 470 follow-up)."""

from __future__ import annotations

from datetime import date, timedelta
from uuid import UUID

import pytest
from sqlalchemy import text

from app_base.core.database import async_session_factory, engine
from app_base.tools.backfill_missing_cash_commissions import run
from tests.test_ride_flow import complete_ride


@pytest.fixture(autouse=True)
async def _drop_the_pool_after_each_test():
    """Torn down after `client`. Confirming cash queues an `order.paid` fact for Rewards: remove it, the facts
    worker tests process the whole outbox. Then drop the pool bound to this test's loop."""
    yield
    async with async_session_factory() as session:
        await session.execute(text("delete from payment.rewards_event_outbox"))
        await session.commit()
    await engine.dispose()


async def _balance(client, driver) -> int:
    return (await client.get("/v1/drivers/me/wallet", headers=driver)).json()["balance"]


async def _commission_of(ride_id: str) -> int | None:
    async with async_session_factory() as session:
        row = (await session.execute(
            text("select amount from payment.driver_ledger_entries "
                 "where reference_id = :ride and entry_type = 'platform_commission'"),
            {"ride": ride_id},
        )).first()
    return int(row[0]) if row else None


async def _lose_the_commission(ride_id: str, driver_id: str, amount: int) -> None:
    """What the bug did: the cash was collected, but no commission line and the balance never went down."""
    async with async_session_factory() as session:
        await session.execute(
            text("delete from payment.driver_ledger_entries "
                 "where reference_id = :ride and entry_type in ('platform_commission', 'rewards_discount')"),
            {"ride": ride_id},
        )
        await session.execute(
            text("update payment.driver_wallets set balance = balance + :amount where driver_id = :driver"),
            {"amount": amount, "driver": driver_id},
        )
        await session.commit()


async def _cash_ride_without_commission(client, passenger, driver) -> tuple[str, str, int, int]:
    ride_id, fare = await complete_ride(client, passenger, driver)
    wallet = (await client.get("/v1/drivers/me/wallet", headers=driver)).json()
    r = await client.post(f"/v1/payments/{ride_id}/confirm-cash", json={"amount_collected": fare}, headers=driver)
    assert r.status_code == 200, r.text
    commission = await _commission_of(ride_id)
    assert commission and commission > 0
    balance_with_commission = await _balance(client, driver)
    await _lose_the_commission(ride_id, wallet["driver_id"], commission)
    assert await _commission_of(ride_id) is None
    return ride_id, wallet["driver_id"], commission, balance_with_commission


async def test_dry_run_lists_the_ride_and_writes_nothing(client, passenger, driver) -> None:
    ride_id, driver_id, commission, _ = await _cash_ride_without_commission(client, passenger, driver)
    balance = await _balance(client, driver)

    report = await run(apply=False, since=None, ride_id=UUID(ride_id), limit=100)

    assert report["apply"] is False
    assert report["rides"] == [ride_id]
    assert (report["commission_missing"], report["commission_total_xof"]) == (1, commission)
    assert report["by_driver"][driver_id]["commission_xof"] == commission
    assert report["booked_commission"] == 0
    assert await _commission_of(ride_id) is None and await _balance(client, driver) == balance


async def test_apply_books_the_commission_once_and_the_balance_is_back(client, passenger, driver) -> None:
    ride_id, _driver_id, commission, expected_balance = await _cash_ride_without_commission(client, passenger, driver)

    first = await run(apply=True, since=None, ride_id=UUID(ride_id), limit=100)
    second = await run(apply=True, since=None, ride_id=UUID(ride_id), limit=100)

    assert first["booked_commission"] == 1
    assert await _commission_of(ride_id) == commission
    assert await _balance(client, driver) == expected_balance
    assert second["rides"] == [] and second["booked_commission"] == 0  # nothing is booked twice
    assert await _balance(client, driver) == expected_balance


async def test_a_ride_already_booked_is_not_a_candidate(client, passenger, driver) -> None:
    ride_id, fare = await complete_ride(client, passenger, driver)
    r = await client.post(f"/v1/payments/{ride_id}/confirm-cash", json={"amount_collected": fare}, headers=driver)
    assert r.status_code == 200, r.text

    report = await run(apply=False, since=None, ride_id=UUID(ride_id), limit=100)

    assert report["rides"] == [] and report["commission_missing"] == 0


async def test_since_keeps_out_the_older_rides(client, passenger, driver) -> None:
    ride_id, *_ = await _cash_ride_without_commission(client, passenger, driver)

    tomorrow = await run(apply=False, since=date.today() + timedelta(days=2), ride_id=UUID(ride_id), limit=100)
    yesterday = await run(apply=False, since=date.today() - timedelta(days=1), ride_id=UUID(ride_id), limit=100)

    assert tomorrow["rides"] == []
    assert yesterday["rides"] == [ride_id]
