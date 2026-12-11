"""Tickets 509 and 510: push the other side on a cancel; the passenger's name and phone in the ride detail."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app_base.modules.ride.application.services import RideService
from app_base.modules.ride.domain.entities import Ride, RideStatus
from app_base.modules.ride.presentation.router import _push_cancellation

pytestmark = pytest.mark.unit

PASSENGER, DRIVER, SUPPORT, RIDE = uuid4(), uuid4(), uuid4(), uuid4()


class FakePush:
    def __init__(self) -> None:
        self.sent: list[tuple] = []

    async def send_ride_update(self, *, user_id, ride_id, event, title, body) -> None:
        self.sent.append((user_id, event, body))


class FakeService:
    def __init__(self, users: list, error: Exception | None = None) -> None:
        self.users, self.error = users, error

    async def live_update_target(self, ride_id):
        if self.error:
            raise self.error
        return self.users, {}


async def _push(actor, users=None, error=None) -> list[tuple]:
    push = FakePush()
    await _push_cancellation(push, FakeService(users or [PASSENGER, DRIVER], error), RIDE, actor)
    return push.sent


async def test_when_the_passenger_cancels_only_the_driver_is_pushed() -> None:
    sent = await _push(PASSENGER)

    assert sent == [(DRIVER, "ride.cancelled", "Le passager a annule la course.")]


async def test_when_the_driver_cancels_only_the_passenger_is_pushed() -> None:
    sent = await _push(DRIVER)

    assert sent == [(PASSENGER, "ride.cancelled", "Le chauffeur a annule la course.")]


async def test_a_cancel_by_the_support_pushes_both() -> None:
    sent = await _push(SUPPORT)

    assert {user for user, _event, _body in sent} == {PASSENGER, DRIVER}


async def test_without_a_driver_a_passenger_cancel_pushes_nobody() -> None:
    assert await _push(PASSENGER, users=[PASSENGER]) == []


async def test_a_failure_while_pushing_never_fails_the_cancel() -> None:
    assert await _push(PASSENGER, error=RuntimeError("db down")) == []


# ---- passenger name and phone ----------------------------------------------------------------


class FakeUsers:
    def __init__(self, phone: str = "+2250700000001", name: str | None = "Awa Kone") -> None:
        self.user = SimpleNamespace(full_name=name, phone=phone)

    async def find_by_id(self, user_id):
        return self.user


def _service(users: FakeUsers | None) -> RideService:
    return RideService(ride_repo=None, routing=None, pricing_rules=None, user_repo=users)


def _ride(status: RideStatus) -> Ride:
    return Ride(id=RIDE, passenger_user_id=PASSENGER, status=status, requested_at=datetime.now(UTC))


@pytest.mark.parametrize("viewer", ["passenger", "admin"])
async def test_the_passenger_and_an_admin_see_name_and_phone_even_after_the_trip(viewer) -> None:
    payload = await _service(FakeUsers())._passenger_payload(_ride(RideStatus.COMPLETED), viewer_role=viewer)

    assert payload == {"id": str(PASSENGER), "full_name": "Awa Kone", "phone": "+2250700000001"}


@pytest.mark.parametrize(
    "status", [RideStatus.MATCHED, RideStatus.DRIVER_EN_ROUTE, RideStatus.ARRIVED, RideStatus.IN_PROGRESS],
)
async def test_the_driver_sees_name_and_phone_while_the_ride_is_live(status) -> None:
    payload = await _service(FakeUsers())._passenger_payload(_ride(status), viewer_role="driver")

    assert (payload["full_name"], payload["phone"]) == ("Awa Kone", "+2250700000001")


@pytest.mark.parametrize("status", [RideStatus.COMPLETED, RideStatus.CANCELLED_BY_PASSENGER, RideStatus.REQUESTED])
async def test_the_driver_does_not_keep_the_number_outside_a_live_ride(status) -> None:
    payload = await _service(FakeUsers())._passenger_payload(_ride(status), viewer_role="driver")

    assert payload == {"id": str(PASSENGER), "full_name": None, "phone": None}


async def test_a_placeholder_phone_counts_as_none() -> None:
    payload = await _service(FakeUsers(phone="+000123456789"))._passenger_payload(
        _ride(RideStatus.IN_PROGRESS), viewer_role="driver",
    )

    assert payload["phone"] is None and payload["full_name"] == "Awa Kone"


async def test_without_a_user_repository_the_fields_stay_empty() -> None:
    payload = await _service(None)._passenger_payload(_ride(RideStatus.IN_PROGRESS), viewer_role="driver")

    assert payload["full_name"] is None and payload["phone"] is None
