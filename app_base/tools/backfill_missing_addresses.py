"""One-time back-fill: give rides without a pickup or dropoff address the one DiddiMap knows (ticket 398).

The app may send no address, so many rides have `pickup_address` or `dropoff_address` empty and
the history shows nothing for them. DiddiMap's reverse geocoding (public endpoint, no token) gives
the address of a point; it is kept only when its precision is `address`, `street` or `landmark`.

    python -m app_base.tools.backfill_missing_addresses                  # dry run (default): counts, writes nothing
    python -m app_base.tools.backfill_missing_addresses --apply          # writes the addresses found
    python -m app_base.tools.backfill_missing_addresses --apply --limit 50

Only an empty address is filled; one already there is never overwritten. Running it twice does
nothing new for rides already filled. Only counts and ride ids are printed: no address, no
coordinates. The dry run still calls DiddiMap (to say how many could be filled), at about 5 calls
a second.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from dataclasses import dataclass, field

from sqlalchemy import text

from app_base.core.database import async_session_factory
from app_base.core.settings import settings
from app_base.modules.ride.infra.routing_client import DiddiMapRoutingClient
from app_base.shared_kernel.types import GeoPoint

ADDRESS_PRECISIONS = frozenset({"address", "street", "landmark"})
PAUSE_SECONDS = 0.2

_CANDIDATES = text(
    """
    select id,
           ST_Y(pickup_location::geometry) as pickup_lat, ST_X(pickup_location::geometry) as pickup_lng,
           coalesce(btrim(pickup_address), '') = '' as pickup_missing,
           ST_Y(dropoff_location::geometry) as dropoff_lat, ST_X(dropoff_location::geometry) as dropoff_lng,
           coalesce(btrim(dropoff_address), '') = '' as dropoff_missing
    from ride.rides
    where coalesce(btrim(pickup_address), '') = '' or coalesce(btrim(dropoff_address), '') = ''
    order by requested_at desc
    limit :limit
    """
)


@dataclass
class Report:
    apply: bool
    candidates: int = 0
    pickup_filled: int = 0
    dropoff_filled: int = 0
    not_precise_enough: int = 0
    rides_changed: list[str] = field(default_factory=list)


async def _lookup(client: DiddiMapRoutingClient, lat: float, lng: float) -> str | None:
    found = await client.reverse_geocode(GeoPoint(lat=lat, lng=lng))
    await asyncio.sleep(PAUSE_SECONDS)
    if found is None or found.precision not in ADDRESS_PRECISIONS:
        return None
    return found.formatted


async def run(*, apply: bool, limit: int, client: DiddiMapRoutingClient | None = None) -> dict:
    report = Report(apply=apply)
    client = client or DiddiMapRoutingClient(base_url=settings.diddimap_base_url)
    async with async_session_factory() as session:
        rows = (await session.execute(_CANDIDATES, {"limit": limit})).mappings().all()
        report.candidates = len(rows)
        for row in rows:
            changed = False
            for side in ("pickup", "dropoff"):
                if not row[f"{side}_missing"]:
                    continue
                address = await _lookup(client, row[f"{side}_lat"], row[f"{side}_lng"])
                if address is None:
                    report.not_precise_enough += 1
                    continue
                if apply:
                    # Re-checked in the WHERE: never overwrite an address that appeared meanwhile.
                    await session.execute(
                        text(
                            f"update ride.rides set {side}_address = :address "  # noqa: S608 (side is fixed above)
                            f"where id = :id and coalesce(btrim({side}_address), '') = ''"
                        ),
                        {"address": address, "id": row["id"]},
                    )
                setattr(report, f"{side}_filled", getattr(report, f"{side}_filled") + 1)
                changed = True
            if changed:
                report.rides_changed.append(str(row["id"]))
        if apply:
            await session.commit()
    await client.close()
    return {
        "apply": report.apply,
        "candidates": report.candidates,
        "pickup_filled": report.pickup_filled,
        "dropoff_filled": report.dropoff_filled,
        "not_precise_enough": report.not_precise_enough,
        "rides_changed": report.rides_changed,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true", help="write the addresses (default: dry run)")
    parser.add_argument("--limit", type=int, default=1000, help="most recent rides to look at (default 1000)")
    args = parser.parse_args()
    print(json.dumps(asyncio.run(run(apply=args.apply, limit=args.limit)), indent=2))


if __name__ == "__main__":
    main()
