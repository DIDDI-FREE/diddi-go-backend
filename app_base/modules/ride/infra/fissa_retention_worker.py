"""Daily retention of the FISSA search trace (ticket 282)."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime

from app_base.core.observability import log_event, worker_iteration
from app_base.core.settings import settings
from app_base.modules.ride.infra.fissa_trace import purge_old_searches

logger = logging.getLogger(__name__)

WORKER_NAME = "fissa-retention"
# The loop wakes every minute to keep its heartbeat fresh; the purge itself runs once a day.
TICK_SECONDS = 60


async def fissa_retention_loop() -> None:
    done_for = None
    while True:
        try:
            with worker_iteration(WORKER_NAME):
                today = datetime.now(UTC).date()
                if today != done_for:
                    deleted = await purge_old_searches(retention_days=settings.fissa_retention_days, today=today)
                    done_for = today
                    if deleted:
                        log_event("fissa.search.purged", deleted=deleted, retention_days=settings.fissa_retention_days)
        except asyncio.CancelledError:
            raise
        except Exception:
            # A failed purge must never kill the loop: the next tick retries.
            logger.exception("fissa retention failed")
        await asyncio.sleep(TICK_SECONDS)
