"""Cancels rides a driver left open for too long (ticket 456).

A ride still `in_progress` or `waiting` after `RIDE_ABANDONED_AFTER_HOURS` hours (default 24; 0 = off)
is cancelled and logged for the support team (`ride.abandoned.cancelled`). We do not know what really
happened, so nothing is charged: the Rewards reservation is released by its own sweep, like any cancelled ride.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import async_sessionmaker

from app_base.core.database import async_session_factory
from app_base.core.observability import log_event, worker_iteration
from app_base.core.settings import settings
from app_base.modules.ride.domain.entities import RideStatus
from app_base.modules.ride.infra.repositories import SqlAlchemyRideRepository

logger = logging.getLogger(__name__)

WORKER_NAME = "ride-abandonment"
SWEEP_INTERVAL_SECONDS = 600
SWEEP_LIMIT = 50
LOCK_KEY = "diddigo:ride-abandonment:lock"
ABANDONED_REASON = "abandoned"

_RELEASE_LOCK_SCRIPT = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end"
)


async def run_abandoned_rides_once(
    *,
    hours: int,
    now: datetime | None = None,
    session_factory: async_sessionmaker | None = None,
    limit: int = SWEEP_LIMIT,
) -> list[str]:
    """One sweep. Each ride is committed on its own. Returns the ids of the rides cancelled."""
    if hours <= 0:
        return []
    now = now or datetime.now(UTC)
    cancelled: list[str] = []
    factory = session_factory or async_session_factory
    async with factory() as session:
        repo = SqlAlchemyRideRepository(session)
        rides = await repo.list_abandoned(started_before=now - timedelta(hours=hours), limit=limit)
        for ride in rides:
            try:
                previous_status = ride.status.value
                ride.transition(RideStatus.CANCELLED_BY_DRIVER, when=now, metadata={"reason": ABANDONED_REASON})
                ride.cancellation_reason = ABANDONED_REASON
                await repo.save(ride)
                for transition in ride.status_history:
                    await repo.record_status_transition(transition)
                await session.commit()
            except Exception:
                await session.rollback()
                logger.exception("abandoned ride cancel failed ride_id=%s", ride.id)
                continue
            cancelled.append(str(ride.id))
            log_event(
                "ride.abandoned.cancelled",
                level="warning",
                ride_id=ride.id,
                previous_status=previous_status,
                started_at=ride.started_at,
                after_hours=hours,
            )
    return cancelled


async def ride_abandonment_loop(redis: Redis | None = None) -> None:
    while True:
        try:
            await asyncio.sleep(SWEEP_INTERVAL_SECONDS)
            with worker_iteration(WORKER_NAME):
                await _run_guarded(redis)
        except asyncio.CancelledError:
            raise
        except Exception:
            # A failed sweep must never kill the loop: the next one retries.
            logger.exception("ride abandonment sweep failed")


async def _run_guarded(redis: Redis | None) -> None:
    hours = settings.ride_abandoned_after_hours
    if redis is None:
        await run_abandoned_rides_once(hours=hours)
        return
    token = str(uuid4())
    if not await redis.set(LOCK_KEY, token, nx=True, ex=SWEEP_INTERVAL_SECONDS):
        return
    try:
        await run_abandoned_rides_once(hours=hours)
    finally:
        with contextlib.suppress(Exception):
            await redis.eval(_RELEASE_LOCK_SCRIPT, 1, LOCK_KEY, token)
