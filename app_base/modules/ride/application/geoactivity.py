"""Ticket 372: demand and supply batches per H3 cell for the DiddiMap heatmap.

Count in memory (demand) and sample Redis (supply), send one batch per window to the shared
Redis stream `diddigo.geoactivity.v1`. Cells and counts only: no user id, driver id, latitude or
longitude ever leaves this module. No outbox (PM decision, ticket 362): a failed batch is dropped
and logged, it never raises into a business flow and never slows a request.

Request path: `record_ride_requested` is one H3 conversion and one dict increment.
Several instances: each one pushes its own counts into a shared Redis hash after the window ends;
one of them wins a `SET NX` claim, waits for the grace delay to have passed, reads the hash,
samples the drivers available and sends the batch. The message is built in `build_batches` only.
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Protocol
from uuid import uuid4

import h3

from app_base.core.observability import log_event

PRODUCER = "diddigo"
EVENT_TYPE = "geo.activity.batch_reported"
SCHEMA_VERSION = "1"
RESOLUTION = 9
AGGREGATE_TYPE = "geo_activity"
MAX_ITEMS_PER_PART = 2000
# The contract allows 256 KB per entry; keep a margin for the envelope.
MAX_PART_BYTES = 240_000
# Windows kept in memory if the worker is not running: oldest are dropped.
_MAX_PENDING_WINDOWS = 10


def cell_for(lat: float, lng: float) -> str:
    return h3.latlng_to_cell(lat, lng, RESOLUTION)


def window_start(now: datetime, window_seconds: int) -> datetime:
    """Start of the window holding `now`, aligned on `window_seconds` since the epoch (UTC)."""
    epoch = int(now.astimezone(UTC).timestamp())
    return datetime.fromtimestamp(epoch - epoch % window_seconds, tz=UTC)


def iso_z(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class DemandCounter:
    """Ride requests per window and cell, in this process only."""

    def __init__(self) -> None:
        self._windows: dict[datetime, Counter[str]] = {}

    def record(self, lat: float, lng: float, *, now: datetime, window_seconds: int) -> None:
        start = window_start(now, window_seconds)
        self._windows.setdefault(start, Counter())[cell_for(lat, lng)] += 1
        while len(self._windows) > _MAX_PENDING_WINDOWS:
            del self._windows[min(self._windows)]

    def drain_before(self, start: datetime) -> dict[datetime, dict[str, int]]:
        """Remove and return every window that began before `start` (the current window)."""
        closed = [key for key in self._windows if key < start]
        return {key: dict(self._windows.pop(key)) for key in sorted(closed)}


demand_counter = DemandCounter()
# Set once at startup by the lifespan (this layer does not read settings). Off until configured.
_enabled = False
_window_seconds = 60


def configure(*, enabled: bool, window_seconds: int) -> None:
    global _enabled, _window_seconds
    _enabled = enabled
    _window_seconds = window_seconds


def record_ride_requested(lat: float, lng: float) -> None:
    """Count one ride request on its pickup cell. Never raises, never waits."""
    if not _enabled:
        return
    try:
        demand_counter.record(lat, lng, now=datetime.now(UTC), window_seconds=_window_seconds)
    except Exception as exc:
        log_event("geo_activity.count_failed", level="warning", error_type=type(exc).__name__)


class GeoActivityStore(Protocol):
    """Port to the Redis side (implemented in `ride/infra/geoactivity_store.py`)."""

    async def push_demand(self, start: datetime, counts: dict[str, int]) -> None: ...

    async def claim_window(self, start: datetime) -> bool: ...

    async def read_demand(self, start: datetime) -> dict[str, int]: ...

    async def available_positions(self) -> list[tuple[float, float]]: ...

    async def publish(self, payload: str) -> None: ...


def build_batches(
    *,
    start: datetime,
    window_seconds: int,
    demand: dict[str, int],
    supply: dict[str, int],
    request_id: str,
    now: datetime,
    producer: str = PRODUCER,
) -> list[str]:
    """The envelope JSON of each part of one window (empty list when nothing happened)."""
    items: list[dict[str, object]] = [
        {"cell": cell, "kind": "demand", "metric": "counter", "subtype": "ride_requested", "count": count}
        for cell, count in sorted(demand.items())
        if count > 0
    ]
    items += [
        {"cell": cell, "kind": "supply", "metric": "gauge", "subtype": "driver_available", "count": count}
        for cell, count in sorted(supply.items())
        if count > 0
    ]
    if not items:
        return []

    def render(chunk: list[dict[str, object]], part: int, parts: int) -> str:
        return json.dumps(
            {
                "event_id": str(uuid4()),
                "event_type": EVENT_TYPE,
                "schema_version": SCHEMA_VERSION,
                "producer": producer,
                "aggregate_type": AGGREGATE_TYPE,
                "aggregate_id": f"{producer}:{iso_z(start)}",
                "occurred_at": iso_z(now),
                "request_id": request_id,
                "data": {
                    "window_start": iso_z(start),
                    "window_seconds": window_seconds,
                    "resolution": RESOLUTION,
                    "part": part,
                    "parts": parts,
                    "items": chunk,
                },
            },
            separators=(",", ":"),
        )

    chunks = _split(items, lambda chunk: len(render(chunk, 99, 99).encode()))
    return [render(chunk, number, len(chunks)) for number, chunk in enumerate(chunks, start=1)]


def _split(items: list[dict[str, object]], size_of) -> list[list[dict[str, object]]]:  # noqa: ANN001
    chunks: list[list[dict[str, object]]] = []
    for offset in range(0, len(items), MAX_ITEMS_PER_PART):
        pending = [items[offset : offset + MAX_ITEMS_PER_PART]]
        while pending:
            chunk = pending.pop(0)
            if len(chunk) > 1 and size_of(chunk) > MAX_PART_BYTES:
                middle = len(chunk) // 2
                pending = [chunk[:middle], chunk[middle:], *pending]
            else:
                chunks.append(chunk)
    return chunks


class GeoActivityFlusher:
    """One tick of the worker: hand over local counts, and send the last window when it is due."""

    def __init__(
        self,
        store: GeoActivityStore,
        *,
        counter: DemandCounter = demand_counter,
        window_seconds: int,
        grace_seconds: int,
    ) -> None:
        self.store = store
        self.counter = counter
        self.window_seconds = window_seconds
        self.grace_seconds = grace_seconds
        self._last_attempted: datetime | None = None

    async def tick(self, now: datetime, *, request_id: str) -> None:
        current = window_start(now, self.window_seconds)
        for start, counts in self.counter.drain_before(current).items():
            try:
                await self.store.push_demand(start, counts)
            except Exception as exc:
                _dropped("demand_push_failed", start, exc)
        closed = current - timedelta(seconds=self.window_seconds)
        if now < current + timedelta(seconds=self.grace_seconds) or closed == self._last_attempted:
            return
        self._last_attempted = closed
        try:
            if not await self.store.claim_window(closed):
                return  # Another instance sends this window.
            demand = await self.store.read_demand(closed)
            supply = Counter(cell_for(lat, lng) for lat, lng in await self.store.available_positions())
            batches = build_batches(
                start=closed,
                window_seconds=self.window_seconds,
                demand=demand,
                supply=dict(supply),
                request_id=request_id,
                now=now,
            )
            if not batches:
                return  # Nothing happened in this window: nothing sent, nothing logged.
            for payload in batches:
                await self.store.publish(payload)
            log_event(
                "geo_activity.batch_sent",
                window_start=iso_z(closed),
                parts=len(batches),
                demand_cells=len(demand),
                supply_cells=len(supply),
            )
        except Exception as exc:
            _dropped("send_failed", closed, exc)


def _dropped(reason: str, start: datetime, exc: Exception) -> None:
    log_event(
        "geo_activity.batch_dropped",
        level="warning",
        reason=reason,
        window_start=iso_z(start),
        error_type=type(exc).__name__,
    )
