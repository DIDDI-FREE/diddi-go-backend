"""Redis side of the geo activity batches (ticket 372).

Two Redis servers are involved:
- the shared coordination Redis (`app.state.redis`): per-window demand hash and the "already sent"
  claim, so several instances send one batch per window;
- the shared stream Redis (`GEOACTIVITY_REDIS_URL`, `redis-cache`): the stream
  `diddigo.geoactivity.v1`, XADD only (the ACL account cannot read or trim).
"""

from __future__ import annotations

import asyncio
from datetime import datetime

from redis.asyncio import Redis

from app_base.modules.ride.infra.driver_location import RedisDriverLocationService

STREAM_MAXLEN = 2000
_KEY_TTL_SECONDS = 600


def create_stream_client(url: str, *, timeout_seconds: float) -> Redis:
    """Client for the shared stream Redis: short timeouts, a slow Redis must not pile up work."""
    return Redis.from_url(
        url,
        decode_responses=True,
        socket_timeout=timeout_seconds,
        socket_connect_timeout=timeout_seconds,
    )


class RedisGeoActivityStore:
    def __init__(
        self,
        *,
        state: Redis,
        stream: Redis,
        stream_name: str,
        locations: RedisDriverLocationService,
        send_timeout_seconds: float,
    ) -> None:
        self.state = state
        self.stream = stream
        self.stream_name = stream_name
        self.locations = locations
        self.send_timeout_seconds = send_timeout_seconds

    @staticmethod
    def _demand_key(start: datetime) -> str:
        return f"geoactivity:demand:{int(start.timestamp())}"

    @staticmethod
    def _sent_key(start: datetime) -> str:
        return f"geoactivity:sent:{int(start.timestamp())}"

    async def push_demand(self, start: datetime, counts: dict[str, int]) -> None:
        if not counts:
            return
        key = self._demand_key(start)
        pipe = self.state.pipeline()
        for cell, count in counts.items():
            pipe.hincrby(key, cell, count)
        pipe.expire(key, _KEY_TTL_SECONDS)
        await pipe.execute()

    async def claim_window(self, start: datetime) -> bool:
        return bool(await self.state.set(self._sent_key(start), "1", nx=True, ex=_KEY_TTL_SECONDS))

    async def read_demand(self, start: datetime) -> dict[str, int]:
        raw = await self.state.hgetall(self._demand_key(start))
        return {cell: int(count) for cell, count in raw.items()}

    async def available_positions(self) -> list[tuple[float, float]]:
        return await self.locations.available_positions()

    async def publish(self, payload: str) -> None:
        await asyncio.wait_for(
            self.stream.xadd(
                self.stream_name,
                {"payload": payload},
                maxlen=STREAM_MAXLEN,
                approximate=True,
            ),
            timeout=self.send_timeout_seconds,
        )
