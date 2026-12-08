"""PostgreSQL storage of the FISSA search trace: write, funnel and retention (ticket 282)."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app_base.core.database import async_session_factory
from app_base.modules.ride.domain.fissa_trace import POSITION_DECIMALS, FissaSearch
from app_base.modules.ride.infra.models import FissaSearchModel

FUNNEL_COUNTS = ("searches", "with_available_offer", "quoted", "ordered", "completed", "cancelled")

# One row per search with what became of it. A search counts once, whatever its number of quotes.
_OUTCOMES = """
SELECT (s.created_at AT TIME ZONE 'UTC')::date AS day,
       s.any_available,
       count(q.id) > 0 AS quoted,
       count(r.id) > 0 AS ordered,
       coalesce(bool_or(r.status = 'completed'), false) AS completed,
       coalesce(bool_or(r.status IN ('cancelled_by_passenger', 'cancelled_by_driver')), false) AS cancelled
FROM ride.fissa_searches s
LEFT JOIN ride.ride_quotes q ON q.fissa_search_id = s.id
LEFT JOIN ride.rides r ON r.quote_id = q.id
WHERE s.created_at >= :start AND s.created_at < :end
GROUP BY s.id
"""

_DAILY = f"""
SELECT day,
       count(*) AS searches,
       count(*) FILTER (WHERE any_available) AS with_available_offer,
       count(*) FILTER (WHERE quoted) AS quoted,
       count(*) FILTER (WHERE ordered) AS ordered,
       count(*) FILTER (WHERE completed) AS completed,
       count(*) FILTER (WHERE cancelled AND NOT completed) AS cancelled
FROM ({_OUTCOMES}) AS outcomes
GROUP BY day
"""

_COLUMNS = ", ".join(FUNNEL_COUNTS)
_SUMMARISE = f"""
INSERT INTO ride.fissa_daily_summary (day, {_COLUMNS})
SELECT day, {_COLUMNS} FROM ({_DAILY}) AS daily
ON CONFLICT (day) DO UPDATE SET
    {", ".join(f"{name} = ride.fissa_daily_summary.{name} + excluded.{name}" for name in FUNNEL_COUNTS)}
"""

# Only one replica at a time summarises and deletes, so a day is never counted twice.
_PURGE_LOCK_ID = 282_000_001


def _midnight(day: date) -> datetime:
    return datetime.combine(day, time.min, tzinfo=UTC)


def _coordinate(value: float) -> Decimal:
    return Decimal(str(round(value, POSITION_DECIMALS)))


class SqlAlchemyFissaSearchRecorder:
    """Writes in its own session: a failed insert never touches the FISSA request."""

    def __init__(self, session_factory: async_sessionmaker | None = None) -> None:
        self._session_factory = session_factory or async_session_factory

    async def record(self, search: FissaSearch) -> None:
        async with self._session_factory() as session:
            session.add(FissaSearchModel(
                id=search.id,
                created_at=search.created_at,
                pickup_lat=_coordinate(search.pickup_lat),
                pickup_lng=_coordinate(search.pickup_lng),
                dropoff_lat=_coordinate(search.dropoff_lat),
                dropoff_lng=_coordinate(search.dropoff_lng),
                offers_count=len(search.offers),
                any_available=any(offer["available"] for offer in search.offers),
                offers=search.offers,
                response_ms=search.response_ms,
            ))
            await session.commit()


class SqlAlchemyFissaFunnelRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def daily_counts(self, *, first_day: date, last_day: date) -> list[dict]:
        """Recent days from the searches, older days from the summary. Days without search are absent."""
        recent = (await self._session.execute(
            text(_DAILY), {"start": _midnight(first_day), "end": _midnight(last_day + timedelta(days=1))},
        )).mappings().all()
        old = (await self._session.execute(
            text(f"SELECT day, {_COLUMNS} FROM ride.fissa_daily_summary WHERE day BETWEEN :first AND :last"),
            {"first": first_day, "last": last_day},
        )).mappings().all()
        days: dict[date, dict[str, int]] = {}
        for row in [*recent, *old]:
            counts = days.setdefault(row["day"], dict.fromkeys(FUNNEL_COUNTS, 0))
            for name in FUNNEL_COUNTS:
                counts[name] += int(row[name])
        return [{"day": day, **days[day]} for day in sorted(days)]

    async def list_searches(
        self, *, first_day: date, last_day: date, page: int, page_size: int,
    ) -> tuple[list[dict], int]:
        in_period = (
            FissaSearchModel.created_at >= _midnight(first_day),
            FissaSearchModel.created_at < _midnight(last_day + timedelta(days=1)),
        )
        total = (await self._session.execute(
            select(func.count()).select_from(FissaSearchModel).where(*in_period),
        )).scalar_one()
        rows = (await self._session.execute(
            select(FissaSearchModel)
            .where(*in_period)
            .order_by(FissaSearchModel.created_at.desc(), FissaSearchModel.id)
            .offset((page - 1) * page_size)
            .limit(page_size),
        )).scalars().all()
        outcomes = await self._outcomes([row.id for row in rows])
        return [
            {
                "search_id": row.id,
                "created_at": row.created_at,
                "pickup": {"lat": float(row.pickup_lat), "lng": float(row.pickup_lng)},
                "dropoff": {"lat": float(row.dropoff_lat), "lng": float(row.dropoff_lng)},
                "offers": row.offers,
                "response_ms": row.response_ms,
                "quoted": row.id in outcomes,
                "ride_statuses": outcomes.get(row.id, []),
            }
            for row in rows
        ], int(total)

    async def _outcomes(self, search_ids: list) -> dict:
        """search id -> statuses of its rides, for the searches that got at least one quote."""
        if not search_ids:
            return {}
        rows = (await self._session.execute(
            text(
                "SELECT q.fissa_search_id AS search_id, "
                "array_remove(array_agg(r.status ORDER BY r.requested_at), NULL) AS statuses "
                "FROM ride.ride_quotes q LEFT JOIN ride.rides r ON r.quote_id = q.id "
                "WHERE q.fissa_search_id = ANY(:ids) GROUP BY q.fissa_search_id"
            ),
            {"ids": search_ids},
        )).all()
        return {row.search_id: list(row.statuses) for row in rows}


async def purge_old_searches(
    *, retention_days: int, today: date | None = None, session_factory: async_sessionmaker | None = None,
) -> int:
    """Keep the daily counts of whole days past the retention, then delete their searches."""
    cutoff = _midnight((today or datetime.now(UTC).date()) - timedelta(days=retention_days))
    period = {"start": datetime(2000, 1, 1, tzinfo=UTC), "end": cutoff}
    async with (session_factory or async_session_factory)() as session:
        await session.execute(text("SELECT pg_advisory_xact_lock(:id)"), {"id": _PURGE_LOCK_ID})
        await session.execute(text(_SUMMARISE), period)
        deleted = await session.execute(
            text("DELETE FROM ride.fissa_searches WHERE created_at < :end"), {"end": cutoff},
        )
        await session.commit()
        return int(deleted.rowcount or 0)
