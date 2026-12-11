"""Ticket 457: the driver gets a push when a stop is added or the destination changes."""

from __future__ import annotations

from uuid import uuid4

import pytest

from app_base.modules.notification.application import PushNotificationService
from app_base.modules.notification.domain import PushDeliveryError, UserDevice
from app_base.modules.ride.presentation.router import _push_driver_update
from tests.test_notifications import FakeDeviceRepo, FakeGateway

pytestmark = pytest.mark.unit


class FailingGateway:
    async def send(self, **_kwargs) -> None:
        raise PushDeliveryError("PUSH_FAILED", status_code=500)


async def _service_with_device(gateway, user_id, provider: str = "fcm") -> PushNotificationService:
    repo = FakeDeviceRepo()
    await repo.upsert(
        UserDevice(id=uuid4(), user_id=user_id, platform="android", push_provider=provider, push_token="tok-1")
    )
    return PushNotificationService(repo, gateway)


@pytest.mark.asyncio
async def test_ride_update_is_sent_to_the_fcm_device() -> None:
    gateway, user_id, ride_id = FakeGateway(), uuid4(), uuid4()
    service = await _service_with_device(gateway, user_id)
    await service.send_ride_update(
        user_id=user_id, ride_id=ride_id, event="ride.stop_added",
        title="Arret ajoute", body="Le passager a ajoute un arret.",
    )
    assert gateway.sent == [
        {
            "token": "tok-1",
            "title": "Arret ajoute",
            "body": "Le passager a ajoute un arret.",
            "data": {"event": "ride.stop_added", "ride_id": str(ride_id)},
        }
    ]


@pytest.mark.asyncio
async def test_ride_update_without_device_or_with_other_provider_sends_nothing() -> None:
    gateway = FakeGateway()
    empty = PushNotificationService(FakeDeviceRepo(), gateway)
    await empty.send_ride_update(user_id=uuid4(), ride_id=uuid4(), event="e", title="t", body="b")
    user_id = uuid4()
    apns = await _service_with_device(gateway, user_id, provider="apns")
    await apns.send_ride_update(user_id=user_id, ride_id=uuid4(), event="e", title="t", body="b")
    assert gateway.sent == []


@pytest.mark.asyncio
async def test_a_failing_push_never_raises() -> None:
    user_id = uuid4()
    service = await _service_with_device(FailingGateway(), user_id)
    await service.send_ride_update(user_id=user_id, ride_id=uuid4(), event="e", title="t", body="b")


@pytest.mark.asyncio
async def test_driver_update_goes_to_the_second_user_only() -> None:
    gateway, passenger, driver = FakeGateway(), uuid4(), uuid4()
    repo = FakeDeviceRepo()
    for user, token in ((passenger, "p-tok"), (driver, "d-tok")):
        device = UserDevice(id=uuid4(), user_id=user, platform="android", push_provider="fcm", push_token=token)
        await repo.upsert(device)
    service = PushNotificationService(repo, gateway)
    await _push_driver_update(service, uuid4(), [passenger, driver], "ride.stop_added", "t", "b")
    assert [item["token"] for item in gateway.sent] == ["d-tok"]
    gateway.sent.clear()
    await _push_driver_update(service, uuid4(), [passenger], "ride.stop_added", "t", "b")
    assert gateway.sent == []
