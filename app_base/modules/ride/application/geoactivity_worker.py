"""Background loop for the geo activity batches (ticket 372)."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime

from app_base.core.observability import log_event, worker_iteration
from app_base.modules.ride.application.geoactivity import GeoActivityFlusher, GeoActivityStore

logger = logging.getLogger(__name__)

WORKER_NAME = "geoactivity"
_TICK_SECONDS = 2


async def geoactivity_loop(store: GeoActivityStore, *, window_seconds: int, grace_seconds: int) -> None:
    flusher = GeoActivityFlusher(store, window_seconds=window_seconds, grace_seconds=grace_seconds)
    while True:
        try:
            with worker_iteration(WORKER_NAME) as execution_id:
                await flusher.tick(datetime.now(UTC), request_id=execution_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # The flusher already drops and logs its own failures; this is only a safety net.
            logger.exception("Geo activity worker iteration failed")
            log_event("geo_activity.worker_failed", level="error", error_type=type(exc).__name__)
        await asyncio.sleep(_TICK_SECONDS)
