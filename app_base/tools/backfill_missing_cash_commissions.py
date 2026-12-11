"""One-time back-fill: book the commission of cash rides that never got it (ticket 470 and its follow-up).

Before the fix of ticket 470 (PR #76, 2026-12-11) a mobile money ride finally paid in cash was settled by the
method chosen at ordering, so its collected cash never produced the `platform_commission` debit in the driver's
ledger (and the `rewards_discount` credit, when the ride had a Rewards discount). The driver kept the commission.
This tool finds those rides and writes the missing lines with the SAME rule as `_record_ride_settlement`
(cash + collected: debit the commission, credit the Rewards discount).

    python -m app_base.tools.backfill_missing_cash_commissions                       # dry run (default): writes nothing
    python -m app_base.tools.backfill_missing_cash_commissions --since 2026-12-01    # only cash collected since then
    python -m app_base.tools.backfill_missing_cash_commissions --ride-id <uuid>      # one ride
    python -m app_base.tools.backfill_missing_cash_commissions --apply               # writes the missing lines

Safe to run twice: each line is written once per ride (unique index on driver, type, reference), so a ride already
booked is not a candidate and nothing is ever booked twice. The wallet balance moves with each confirmed line.
The line is dated when the cash was collected (not today), so the history by day stays right. Only counts, ride
ids, driver ids and amounts are printed: no name, no phone. Run the dry run first and read it: an old ride (before
the ledger existed) is also listed if it has no line, so use `--since` to limit the period.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from collections import defaultdict
from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import text

from app_base.core.database import async_session_factory
from app_base.modules.payment.domain.entities import (
    DriverLedgerEntry,
    WalletEntryDirection,
    WalletEntryStatus,
    WalletEntryType,
)
from app_base.modules.payment.infra.repositories import SqlAlchemyPaymentRepository

_CANDIDATES = text(
    """
    select r.id as ride_id, r.driver_id, r.platform_commission, r.rewards_discount_amount, r.currency,
           coalesce(t.collected_at, t.created_at) as collected_at,
           exists(select 1 from payment.driver_ledger_entries l
                  where l.driver_id = r.driver_id and l.entry_type = 'platform_commission'
                    and l.reference_type = 'ride' and l.reference_id = r.id) as has_commission,
           exists(select 1 from payment.driver_ledger_entries l
                  where l.driver_id = r.driver_id and l.entry_type = 'rewards_discount'
                    and l.reference_type = 'ride' and l.reference_id = r.id) as has_discount
    from payment.transactions t
    join ride.rides r on r.id = t.ride_id
    where t.method = 'cash' and t.status = 'collected'
      and r.driver_id is not null and r.platform_commission is not null
      and (cast(:since as timestamptz) is null or coalesce(t.collected_at, t.created_at) >= :since)
      and (cast(:ride_id as uuid) is null or r.id = :ride_id)
    order by coalesce(t.collected_at, t.created_at) desc
    limit :limit
    """
)


def _entry(row, entry_type: WalletEntryType, direction: WalletEntryDirection, amount: Decimal, description: str):
    return DriverLedgerEntry(
        id=uuid4(),
        driver_id=row["driver_id"],
        amount=amount,
        currency=row["currency"],
        direction=direction,
        entry_type=entry_type,
        status=WalletEntryStatus.CONFIRMED,
        reference_type="ride",
        reference_id=row["ride_id"],
        description=description,
        created_at=row["collected_at"] or datetime.now(UTC),
    )


async def run(*, apply: bool, since: date | None, ride_id: UUID | None, limit: int) -> dict:
    since_at = datetime(since.year, since.month, since.day, tzinfo=UTC) if since else None
    report = {
        "apply": apply, "since": since.isoformat() if since else None, "rides_scanned": 0,
        "commission_missing": 0, "discount_missing": 0, "commission_total_xof": 0, "discount_total_xof": 0,
        "oldest_collected_at": None, "newest_collected_at": None,
        "booked_commission": 0, "booked_discount": 0, "rides": [], "by_driver": {},
    }
    per_driver: dict[str, dict] = defaultdict(lambda: {"rides": 0, "commission_xof": 0, "discount_xof": 0})
    async with async_session_factory() as session:
        repo = SqlAlchemyPaymentRepository(session)
        rows = (await session.execute(
            _CANDIDATES, {"since": since_at, "ride_id": ride_id, "limit": limit},
        )).mappings().all()
        report["rides_scanned"] = len(rows)
        for row in rows:
            commission = Decimal(str(row["platform_commission"]))
            discount = Decimal(str(row["rewards_discount_amount"] or 0))
            need_commission = not row["has_commission"] and commission > 0
            need_discount = not row["has_discount"] and discount > 0 and not row["has_commission"]
            if not (need_commission or need_discount):
                continue
            report["rides"].append(str(row["ride_id"]))
            driver = per_driver[str(row["driver_id"])]
            driver["rides"] += 1
            when = row["collected_at"].isoformat() if row["collected_at"] else None
            if when:
                report["oldest_collected_at"] = min(filter(None, [report["oldest_collected_at"], when]))
                report["newest_collected_at"] = max(filter(None, [report["newest_collected_at"], when]))
            if need_commission:
                report["commission_missing"] += 1
                report["commission_total_xof"] += int(commission)
                driver["commission_xof"] += int(commission)
                if apply and await repo.record_ledger_entry_once(_entry(
                    row, WalletEntryType.PLATFORM_COMMISSION, WalletEntryDirection.DEBIT, commission,
                    "Commission DiddiGo sur course cash (rattrapage)",
                )):
                    report["booked_commission"] += 1
            if need_discount:
                report["discount_missing"] += 1
                report["discount_total_xof"] += int(discount)
                driver["discount_xof"] += int(discount)
                if apply and await repo.record_ledger_entry_once(_entry(
                    row, WalletEntryType.REWARDS_DISCOUNT, WalletEntryDirection.CREDIT, discount,
                    "Remise DIDDI rendue au chauffeur sur course cash (rattrapage)",
                )):
                    report["booked_discount"] += 1
        if apply:
            await session.commit()
    report["by_driver"] = dict(per_driver)
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true", help="write the missing lines (default: dry run)")
    parser.add_argument("--since", type=date.fromisoformat, help="only cash collected on or after YYYY-MM-DD")
    parser.add_argument("--ride-id", type=UUID, help="only this ride")
    parser.add_argument("--limit", type=int, default=2000, help="most recent cash rides to look at (default 2000)")
    args = parser.parse_args()
    print(json.dumps(asyncio.run(run(apply=args.apply, since=args.since, ride_id=args.ride_id, limit=args.limit)),
                     indent=2))


if __name__ == "__main__":
    main()
