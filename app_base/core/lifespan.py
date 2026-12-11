"""Lifespan context manager wiring startup/shutdown for shared resources.

Startup:
  - verify DB connectivity via `ping_db()`
  - create the shared Redis pool and mount it on `app.state.redis`
  - construct the DiddiMap HTTP routing client and mount it on
    `app.state.diddimap`
  - start the DiddiPay reconciliation sweep, which repairs payments whose
    callback never arrived

Shutdown:
  - cancel the reconciliation task and wait for it to unwind
  - close the Redis pool (redis-py does this cleanly on process exit too,
    but explicit cleanup is polite and avoids test leaks)
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app_base.core.database import ping_db
from app_base.core.observability import register_worker, shutdown_observability
from app_base.core.redis import create_redis_pool
from app_base.core.settings import settings
from app_base.modules.notification.infra.sms import build_sms_provider
from app_base.modules.payment.application.reconciliation import reconciliation_loop
from app_base.modules.payment.application.rewards_events import rewards_events_loop
from app_base.modules.payment.application.rewards_reservations import WORKER_NAME as REWARDS_RESERVATIONS_WORKER
from app_base.modules.payment.application.rewards_reservations import rewards_reservations_loop
from app_base.modules.payment.infra.diddipay_client import DiddiPayClient
from app_base.modules.ride.application.capability_projection_worker import capability_projection_loop
from app_base.modules.ride.application.geoactivity import configure as geoactivity_configure
from app_base.modules.ride.application.geoactivity_worker import WORKER_NAME as GEOACTIVITY_WORKER
from app_base.modules.ride.application.geoactivity_worker import geoactivity_loop
from app_base.modules.ride.domain.surge import validate_surge
from app_base.modules.ride.infra.abandoned_rides_worker import WORKER_NAME as ABANDONMENT_WORKER
from app_base.modules.ride.infra.abandoned_rides_worker import ride_abandonment_loop
from app_base.modules.ride.infra.diddifiles_client import DiddiFilesClient
from app_base.modules.ride.infra.diddirewards_client import DiddiRewardsClient
from app_base.modules.ride.infra.driver_location import RedisDriverLocationService
from app_base.modules.ride.infra.fissa_retention_worker import WORKER_NAME as FISSA_RETENTION_WORKER
from app_base.modules.ride.infra.fissa_retention_worker import fissa_retention_loop
from app_base.modules.ride.infra.geoactivity_store import RedisGeoActivityStore, create_stream_client
from app_base.modules.ride.infra.identity_capability_client import IdentityCapabilityClient
from app_base.modules.ride.infra.routing_client import DiddiMapRoutingClient

logger = logging.getLogger(__name__)


def _check_surge_override() -> None:
    if settings.surge_multiplier_override is None:
        return
    try:
        validate_surge(settings.surge_multiplier_override, settings.pricing_surge_cap)
    except ValueError as exc:
        raise RuntimeError(f"SURGE_MULTIPLIER_OVERRIDE is invalid: {exc}") from exc


def _start_abandonment_worker(app: FastAPI) -> asyncio.Task | None:
    """Cancels rides left open for more than RIDE_ABANDONED_AFTER_HOURS (ticket 456)."""
    enabled = settings.ride_abandoned_after_hours > 0
    register_worker(ABANDONMENT_WORKER, enabled)
    if not enabled:
        return None
    return asyncio.create_task(ride_abandonment_loop(app.state.redis), name=ABANDONMENT_WORKER)


async def _stop_task(task: asyncio.Task | None) -> None:
    if task is not None:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    await ping_db()
    app.state.redis = create_redis_pool(settings.redis_url)
    app.state.diddimap = DiddiMapRoutingClient(
        base_url=settings.diddimap_base_url,
        access_token=settings.diddimap_access_token,
        service_client_id=settings.diddimap_service_client_id,
        service_token=settings.diddimap_service_token,
        service_client_secret=settings.diddimap_service_client_secret,
        service_audience=settings.diddimap_service_audience,
        service_token_url=settings.diddimap_service_token_url,
        traffic_enabled=settings.diddimap_traffic_enabled,
        traffic_scope=settings.diddimap_traffic_scope,
    )
    if settings.map_provider.strip().lower() != "diddimap":
        raise RuntimeError(f"Unsupported MAP_PROVIDER: {settings.map_provider}")
    # Route estimates/place search are replaceable; GPS traces deliberately
    # continue to use the DiddiMap client directly.
    app.state.map_provider = app.state.diddimap
    app.state.sms_provider = build_sms_provider(
        provider=settings.sms_provider,
        senndo_api_key=settings.senndo_api_key,
        senndo_base_url=settings.senndo_base_url,
        senndo_sender=settings.senndo_sender,
        yellika_api_token=settings.yellika_api_token,
        yellika_base_url=settings.yellika_base_url,
        yellika_sender_id=settings.yellika_sender_id,
        timeout_seconds=settings.sms_timeout_seconds,
    )
    app.state.driver_locations = RedisDriverLocationService(
        redis=app.state.redis,
        telemetry_ttl_seconds=settings.waiting_telemetry_ttl_seconds,
    )
    app.state.identity_capabilities = IdentityCapabilityClient(
        base_url=settings.identity_base_url,
        client_id=settings.identity_service_client_id,
        client_secret=settings.identity_service_client_secret,
        timeout_seconds=settings.identity_service_timeout_seconds,
    )
    app.state.diddifiles = DiddiFilesClient(
        base_url=settings.diddifiles_base_url,
        identity_base_url=settings.identity_base_url,
        client_id=settings.diddifiles_service_client_id,
        client_secret=settings.diddifiles_service_client_secret,
        timeout_seconds=settings.diddifiles_timeout_seconds,
    )
    # Bare (uses its own settings-derived dataclass defaults) — mounted on app.state, not
    # constructed per-request, so the S2S token cache (SCRUM-504) actually caches across requests.
    app.state.diddipay = DiddiPayClient()
    app.state.diddirewards = DiddiRewardsClient()
    if settings.diddi_rewards_enabled:
        await app.state.diddirewards.validate_service_access()

    app.state.payment_reconciliation_task = None
    register_worker("payment-reconciliation", settings.payment_reconciliation_enabled)
    if settings.payment_reconciliation_enabled:
        app.state.payment_reconciliation_task = asyncio.create_task(
            reconciliation_loop(app.state.redis),
            name="payment-reconciliation",
        )

    # Facts protocol with Rewards (tickets 049, 066, 069): reports paid / refunded / cancelled
    # rides and pays the bonuses Rewards answers with. Replaces the Redis stream (ticket 064).
    app.state.rewards_events_task = None
    register_worker("rewards-events", settings.diddi_rewards_enabled)
    if settings.diddi_rewards_enabled:
        app.state.rewards_events_task = asyncio.create_task(
            rewards_events_loop(app.state.diddirewards),
            name="rewards-events",
        )

    # Closes Rewards reservations a failed confirm/release left open (ticket 014).
    app.state.rewards_reservations_task = None
    register_worker(REWARDS_RESERVATIONS_WORKER, settings.diddi_rewards_enabled)
    if settings.diddi_rewards_enabled:
        app.state.rewards_reservations_task = asyncio.create_task(
            rewards_reservations_loop(app.state.diddirewards, app.state.redis),
            name=REWARDS_RESERVATIONS_WORKER,
        )

    # Runs even with FISSA switched off: traces already stored still expire (ticket 282).
    register_worker(FISSA_RETENTION_WORKER)
    app.state.fissa_retention_task = asyncio.create_task(fissa_retention_loop(), name=FISSA_RETENTION_WORKER)

    # Cancels rides left open for more than RIDE_ABANDONED_AFTER_HOURS (ticket 456).
    app.state.ride_abandonment_task = _start_abandonment_worker(app)

    app.state.capability_projection_task = None
    register_worker("capability-projection", settings.capability_projection_enabled)
    if settings.capability_projection_enabled:
        app.state.capability_projection_task = asyncio.create_task(
            capability_projection_loop(app.state.identity_capabilities, app.state.driver_locations),
            name="capability-projection",
        )

    # Ticket 393: a bad SURGE_MULTIPLIER_OVERRIDE must stop the app, not silently price rides.
    _check_surge_override()

    # Ticket 372: demand / supply batches for the DiddiMap heatmap. Off by default.
    app.state.geoactivity_task = None
    app.state.geoactivity_stream_redis = None
    register_worker(GEOACTIVITY_WORKER, settings.geoactivity_enabled)
    geoactivity_configure(enabled=settings.geoactivity_enabled, window_seconds=settings.geoactivity_window_seconds)
    if settings.geoactivity_enabled:
        if not settings.geoactivity_redis_url:
            raise RuntimeError("GEOACTIVITY_ENABLED is true but GEOACTIVITY_REDIS_URL is not set")
        app.state.geoactivity_stream_redis = create_stream_client(
            settings.geoactivity_redis_url, timeout_seconds=settings.geoactivity_send_timeout_seconds
        )
        app.state.geoactivity_task = asyncio.create_task(
            geoactivity_loop(
                RedisGeoActivityStore(
                    state=app.state.redis,
                    stream=app.state.geoactivity_stream_redis,
                    stream_name=settings.geoactivity_stream,
                    locations=app.state.driver_locations,
                    send_timeout_seconds=settings.geoactivity_send_timeout_seconds,
                ),
                window_seconds=settings.geoactivity_window_seconds,
                grace_seconds=settings.geoactivity_flush_grace_seconds,
            ),
            name=GEOACTIVITY_WORKER,
        )

    logger.info(
        "lifespan startup complete (redis=%s, diddimap=%s, payment_reconciliation=%s, capability_projection=%s)",
        settings.redis_url,
        settings.diddimap_base_url,
        settings.payment_reconciliation_enabled,
        settings.capability_projection_enabled,
    )
    try:
        yield
    finally:
        rewards_task: asyncio.Task | None = app.state.rewards_events_task
        if rewards_task is not None:
            rewards_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await rewards_task
        reservations_task: asyncio.Task | None = app.state.rewards_reservations_task
        if reservations_task is not None:
            reservations_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await reservations_task
        await _stop_task(app.state.ride_abandonment_task)
        app.state.fissa_retention_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await app.state.fissa_retention_task
        geoactivity_task: asyncio.Task | None = app.state.geoactivity_task
        if geoactivity_task is not None:
            geoactivity_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await geoactivity_task
        if app.state.geoactivity_stream_redis is not None:
            await app.state.geoactivity_stream_redis.aclose()
        capability_task: asyncio.Task | None = app.state.capability_projection_task
        if capability_task is not None:
            capability_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await capability_task
        task: asyncio.Task | None = app.state.payment_reconciliation_task
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        diddimap: DiddiMapRoutingClient = app.state.diddimap  # type: ignore[assignment]
        await diddimap.close()
        await app.state.sms_provider.close()
        identity_capabilities: IdentityCapabilityClient = app.state.identity_capabilities  # type: ignore[assignment]
        await identity_capabilities.close()
        diddifiles: DiddiFilesClient = app.state.diddifiles  # type: ignore[assignment]
        await diddifiles.close()
        await app.state.redis.aclose()
        shutdown_observability()
        logger.info("lifespan shutdown complete")
