"""Ticket 456: a ride left open for too long is cancelled for the support."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app_base.modules.ride.domain.entities import ComfortLevel, Ride, RideStatus, VehicleCategory
from app_base.modules.ride.infra import abandoned_rides_worker as worker

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)


class FakeSession:
    def __init__(self) -> None:
        self.commits = 0
        self.rollbacks = 0

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1

    async def __aenter__(self) -> FakeSession:
        return self

    async def __aexit__(self, *_exc) -> None:
        return None


class FakeRepo:
    rides: list[Ride] = []
    saved: list[Ride] = []
    recorded: list = []
    asked: dict = {}

    def __init__(self, _session) -> None:
        pass

    async def list_abandoned(self, *, started_before, limit):
        FakeRepo.asked = {"started_before": started_before, "limit": limit}
        return list(FakeRepo.rides)

    async def save(self, ride: Ride) -> None:
        FakeRepo.saved.append(ride)

    async def record_status_transition(self, transition) -> None:
        FakeRepo.recorded.append(transition)


def _ride(status: RideStatus = RideStatus.IN_PROGRESS) -> Ride:
    return Ride(
        id=uuid4(),
        passenger_user_id=uuid4(),
        status=status,
        vehicle_category=VehicleCategory.STANDARD,
        comfort_level=ComfortLevel.STANDARD,
        started_at=NOW - timedelta(hours=30),
    )


@pytest.fixture(autouse=True)
def _fakes(monkeypatch) -> FakeSession:
    FakeRepo.rides, FakeRepo.saved, FakeRepo.recorded, FakeRepo.asked = [], [], [], {}
    monkeypatch.setattr(worker, "SqlAlchemyRideRepository", FakeRepo)
    session = FakeSession()
    monkeypatch.setattr(worker, "async_session_factory", lambda: session)
    return session


@pytest.mark.asyncio
async def test_old_open_rides_are_cancelled_with_the_abandoned_reason(_fakes) -> None:
    FakeRepo.rides = [_ride(), _ride(RideStatus.WAITING)]
    cancelled = await worker.run_abandoned_rides_once(hours=24, now=NOW)
    assert len(cancelled) == 2
    assert all(r.status is RideStatus.CANCELLED_BY_DRIVER for r in FakeRepo.saved)
    assert all(r.cancellation_reason == "abandoned" for r in FakeRepo.saved)
    assert FakeRepo.asked["started_before"] == NOW - timedelta(hours=24)
    assert _fakes.commits == 2


@pytest.mark.asyncio
async def test_hours_zero_switches_the_sweep_off(_fakes) -> None:
    FakeRepo.rides = [_ride()]
    assert await worker.run_abandoned_rides_once(hours=0, now=NOW) == []
    assert FakeRepo.asked == {}


@pytest.mark.asyncio
async def test_one_failing_ride_does_not_stop_the_others(_fakes) -> None:
    done = _ride(RideStatus.COMPLETED)  # a completed ride cannot be cancelled: the transition refuses
    FakeRepo.rides = [done, _ride()]
    cancelled = await worker.run_abandoned_rides_once(hours=24, now=NOW)
    assert len(cancelled) == 1
    assert _fakes.rollbacks == 1
