"""Durable publishing and reconciliation of the DiddiGo driver projection."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from app_base.core.metrics import increment
from app_base.core.observability import log_event
from app_base.modules.ride.domain.capability_projection import DriverProjectionCandidate
from app_base.modules.ride.domain.capability_projection_interfaces import (
    DriverCapabilityProjectionRepository,
)
from app_base.modules.ride.infra.identity_capability_client import (
    CapabilityDeliveryError,
    IdentityCapabilityClient,
)
from app_base.shared_kernel.contracts.capabilities import CapabilityStatusPublisher


@dataclass
class DurableDriverCapabilityPublisher(CapabilityStatusPublisher):
    repository: DriverCapabilityProjectionRepository

    async def publish_driver_status(
        self, user_id: UUID, *, operational_status: str, actions: list[str],
    ) -> bool:
        event = await self.repository.enqueue(
            user_id,
            operational_status=operational_status,
            actions=actions,
        )
        if event is None:
            log_event(
                "identity.capability.projection.unchanged",
                user_id=user_id,
                operational_status=operational_status,
            )
            return True
        increment("diddigo_capability_projection_events_total", {"result": "enqueued"})
        log_event(
            "identity.capability.projection.enqueued",
            user_id=user_id,
            event_id=event.event_id,
            projection_version=event.projection_version,
            operational_status=operational_status,
        )
        return True


@dataclass
class DriverCapabilityProjectionDispatcher:
    repository: DriverCapabilityProjectionRepository
    client: IdentityCapabilityClient
    retry_base_seconds: int = 5
    retry_max_seconds: int = 300

    async def deliver_due(self, *, batch_size: int) -> int:
        now = datetime.now(UTC)
        events = await self.repository.list_due(now=now, limit=batch_size)
        retries: Counter[str] = Counter()
        delivered: Counter[str] = Counter()
        for event in events:
            try:
                await self.client.send_driver_status(event)
            except CapabilityDeliveryError as exc:
                if exc.conflict:
                    await self.repository.mark_conflict(event, now=now, error=str(exc))
                    result = "conflict"
                elif exc.status_code == 404:
                    # The user does not exist in DiddiFreeID: retrying cannot
                    # succeed, so park the event instead of retrying forever.
                    await self.repository.mark_dead_letter(event, now=now, error=str(exc))
                    result = "dead_letter"
                else:
                    delay = self._retry_delay(event.attempts)
                    await self.repository.mark_retry(
                        event,
                        now=now,
                        next_attempt_at=now + timedelta(seconds=delay),
                        error=str(exc),
                    )
                    result = "retry"
                increment("diddigo_capability_projection_events_total", {"result": result})
                details = {
                    "user_id": event.user_id,
                    "event_id": event.event_id,
                    "projection_version": event.projection_version,
                    "attempt": event.attempts + 1,
                    "status_code": exc.status_code,
                    "error_code": exc.error_code,
                }
                # One line per event only when something changes for it (ticket 285): first
                # failure, final state, or longest delay reached. The rest is in the summary.
                if result == "retry":
                    retries[str(exc.status_code or "network")] += 1
                if result != "retry" or event.attempts == 0:
                    log_event(
                        "identity.capability.projection.delivery_failed",
                        level="warning" if result == "retry" else "error",
                        result=result,
                        **details,
                    )
                if result == "retry" and self._reaches_longest_delay(event.attempts):
                    log_event(
                        "identity.capability.projection.delivery_stalled",
                        level="error",
                        retry_seconds=delay,
                        **details,
                    )
                continue
            await self.repository.mark_succeeded(event, now=now)
            increment("diddigo_capability_projection_events_total", {"result": "succeeded"})
            delivered[event.operational_status] += 1
        if delivered:
            # One line per batch, not per event (ticket 340): the per-event detail is in the table.
            log_event(
                "identity.capability.projection.delivered",
                delivered=sum(delivered.values()),
                batch=len(events),
                by_operational_status=dict(delivered),
            )
        if retries:
            log_event(
                "identity.capability.projection.retry_summary",
                level="warning",
                retried=sum(retries.values()),
                batch=len(events),
                by_status=dict(retries),
            )
        return len(events)

    def _retry_delay(self, attempts: int) -> int:
        return min(self.retry_base_seconds * (2 ** min(attempts, 8)), self.retry_max_seconds)

    def _reaches_longest_delay(self, attempts: int) -> bool:
        """True once per delivery cycle: at the failure where the delay stops growing."""
        delay = self._retry_delay(attempts)
        return delay == self._retry_delay(attempts + 1) and (attempts == 0 or self._retry_delay(attempts - 1) < delay)

    async def reconcile(
        self,
        *,
        candidates: list[DriverProjectionCandidate],
        online_user_ids: set[UUID],
        refresh_before: datetime,
        batch_size: int,
    ) -> dict[str, int]:
        enqueued = 0
        for candidate in candidates:
            status, actions = _candidate_status(candidate)
            if status == "offline" and candidate.user_id in online_user_ids:
                status, actions = "online", ["go_offline"]
            event = await self.repository.enqueue(
                candidate.user_id,
                operational_status=status,
                actions=actions,
            )
            if event is not None:
                enqueued += 1
        refreshed = await self.repository.schedule_stale_refresh(
            before=refresh_before,
            now=datetime.now(UTC),
            limit=batch_size,
        )
        if enqueued or refreshed:
            increment("diddigo_capability_projection_reconciliations_total", {"result": "changed"})
            log_event(
                "identity.capability.projection.reconciled",
                enqueued=enqueued,
                refreshed=refreshed,
            )
        return {"enqueued": enqueued, "refreshed": refreshed}


def _candidate_status(candidate: DriverProjectionCandidate) -> tuple[str, list[str]]:
    if candidate.kyc_status == "rejected":
        return "kyc_rejected", ["resubmit_kyc"]
    if candidate.profile_status == "pending_verification":
        return "pending_verification", ["await_kyc_review"]
    if candidate.profile_status == "suspended":
        return "suspended", ["contact_support"]
    if candidate.vehicle_status is None:
        return "vehicle_missing", ["add_vehicle"]
    if candidate.vehicle_status == "pending_verification":
        return "vehicle_pending_verification", ["await_vehicle_review"]
    if candidate.vehicle_status == "rejected":
        return "vehicle_rejected", ["resubmit_vehicle"]
    if candidate.vehicle_status != "active" or not candidate.vehicle_active:
        return "vehicle_unavailable", ["contact_support"]
    return "offline", ["go_online"]
