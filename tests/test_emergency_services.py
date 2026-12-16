from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from app_base.core.errors import ApiError
from app_base.modules.ride.application.emergency_contact_service import EmergencyContactService
from app_base.modules.ride.application.emergency_notifications import (
    EmergencyNotificationService,
    EmergencyRecipient,
)
from app_base.modules.ride.application.services import RideService
from app_base.modules.ride.domain.entities import EmergencyContact, Ride, RideEmergencyEvent
from app_base.shared_kernel.types import GeoPoint

pytestmark = pytest.mark.unit


USER_ID = uuid4()
RIDE_ID = uuid4()


class FakeEmergencyContactRepo:
    def __init__(self, contact: EmergencyContact | None = None) -> None:
        self.contact = contact
        self.deleted = False

    async def find_by_user_id(self, user_id: UUID) -> EmergencyContact | None:
        return self.contact if self.contact and self.contact.user_id == user_id else None

    async def save(self, contact: EmergencyContact) -> EmergencyContact:
        self.contact = contact
        return contact

    async def delete_for_user(self, user_id: UUID) -> bool:
        if self.contact is None or self.contact.user_id != user_id:
            return False
        self.contact = None
        self.deleted = True
        return True


class FakeRideRepo:
    def __init__(self, ride: Ride) -> None:
        self.ride = ride
        self.saved = False
        self.events: list[RideEmergencyEvent] = []

    async def find_by_id(self, ride_id: UUID) -> Ride | None:
        return self.ride if ride_id == self.ride.id else None

    async def save(self, ride: Ride) -> Ride:
        self.ride = ride
        self.saved = True
        return ride

    async def latest_emergency_event(self, ride_id: UUID) -> RideEmergencyEvent | None:
        return self.events[-1] if self.events and self.events[-1].ride_id == ride_id else None

    async def save_emergency_event(self, event: RideEmergencyEvent) -> RideEmergencyEvent:
        self.events.append(event)
        return event


class FakeNotifier:
    def __init__(self) -> None:
        self.contact: EmergencyContact | None = None

    async def notify(self, **kwargs) -> list[dict]:
        self.contact = kwargs["contact"]
        return [{"target": "support", "channel": "email", "status": "skipped"}]


class FakeRouting:
    pass


class FakePricingRules:
    pass


@pytest.mark.asyncio
async def test_emergency_contact_requires_phone_or_email() -> None:
    service = EmergencyContactService(contacts=FakeEmergencyContactRepo())

    with pytest.raises(ApiError) as exc_info:
        await service.upsert_for_user(
            user_id=USER_ID,
            contact_name="Maman",
            phone=" ",
            email=None,
            relationship="famille",
        )

    assert exc_info.value.code == "EMERGENCY_CONTACT_REQUIRED"


@pytest.mark.asyncio
async def test_emergency_contact_upsert_and_delete() -> None:
    repo = FakeEmergencyContactRepo()
    service = EmergencyContactService(contacts=repo)

    saved = await service.upsert_for_user(
        user_id=USER_ID,
        contact_name="Support famille",
        phone="+2250700000000",
        email="family@example.com",
        relationship="famille",
    )
    deleted = await service.delete_for_user(USER_ID)

    assert saved["phone"] == "+2250700000000"
    assert deleted == {"status": "deleted"}
    assert repo.deleted is True


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_phone", ["pas-un-numero", "0700000000", "+12", "+22507000000001234"])
async def test_emergency_contact_refuses_an_invalid_phone_478(bad_phone: str) -> None:
    repo = FakeEmergencyContactRepo()
    service = EmergencyContactService(contacts=repo)

    with pytest.raises(ApiError) as exc:
        await service.upsert_for_user(
            user_id=USER_ID, contact_name="x", phone=bad_phone, email=None, relationship=None,
        )

    assert exc.value.status_code == 422
    assert exc.value.code == "INVALID_PHONE_FORMAT"
    assert repo.contact is None


@pytest.mark.asyncio
async def test_emergency_contact_phone_with_spaces_is_normalised_478() -> None:
    repo = FakeEmergencyContactRepo()
    service = EmergencyContactService(contacts=repo)

    saved = await service.upsert_for_user(
        user_id=USER_ID, contact_name="x", phone="+225 07 00 00 00 00", email=None, relationship=None,
    )

    assert saved["phone"] == "+2250700000000"


@pytest.mark.asyncio
async def test_ride_emergency_notifies_with_stored_contact() -> None:
    contact = EmergencyContact(
        id=uuid4(),
        user_id=USER_ID,
        contact_name="Famille",
        phone="+2250700000000",
        email="family@example.com",
    )
    ride = Ride(
        id=RIDE_ID,
        passenger_user_id=USER_ID,
        pickup_location=GeoPoint(lat=5.35, lng=-4.0),
        dropoff_location=GeoPoint(lat=5.36, lng=-3.99),
        requested_at=datetime.now(UTC),
    )
    notifier = FakeNotifier()
    service = RideService(
        ride_repo=FakeRideRepo(ride),
        routing=FakeRouting(),
        pricing_rules=FakePricingRules(),
        emergency_contact_repo=FakeEmergencyContactRepo(contact),
        emergency_notifications=notifier,
    )

    result = await service.request_emergency(
        RIDE_ID,
        actor_user_id=USER_ID,
        actor_role="user",
        note="Besoin assistance",
    )

    assert result["status"] == "open"
    assert result["notifications"][0]["target"] == "support"
    assert notifier.contact == contact


class _SupportDown(FakeNotifier):
    async def notify(self, **kwargs) -> list[dict]:
        await super().notify(**kwargs)
        return [
            {"target": "support", "channel": "email", "status": "skipped", "reason": "smtp_not_configured"},
            {"target": "support", "channel": "sms", "status": "failed", "reason": "delivery_failed"},
            {"target": "emergency_contact", "channel": "sms", "status": "sent", "reason": None},
        ]


class _SupportUp(FakeNotifier):
    async def notify(self, **kwargs) -> list[dict]:
        await super().notify(**kwargs)
        return [{"target": "support", "channel": "sms", "status": "sent", "reason": None}]


def _sos_service(notifier: FakeNotifier) -> RideService:
    ride = Ride(
        id=RIDE_ID,
        passenger_user_id=USER_ID,
        pickup_location=GeoPoint(lat=5.35, lng=-4.0),
        dropoff_location=GeoPoint(lat=5.36, lng=-3.99),
        requested_at=datetime.now(UTC),
    )
    return RideService(
        ride_repo=FakeRideRepo(ride),
        routing=FakeRouting(),
        pricing_rules=FakePricingRules(),
        emergency_contact_repo=FakeEmergencyContactRepo(),
        emergency_notifications=notifier,
    )


@pytest.mark.asyncio
async def test_sos_says_the_support_was_not_reached_when_no_support_channel_delivered_481() -> None:
    result = await _sos_service(_SupportDown()).request_emergency(
        RIDE_ID, actor_user_id=USER_ID, actor_role="user", note=None,
    )

    assert result["support_notified"] is False  # the contact's SMS went out, the support got nothing
    assert result["status"] == "open"


@pytest.mark.asyncio
async def test_sos_says_the_support_was_reached_when_a_support_channel_delivered_481() -> None:
    result = await _sos_service(_SupportUp()).request_emergency(
        RIDE_ID, actor_user_id=USER_ID, actor_role="user", note=None,
    )

    assert result["support_notified"] is True


@pytest.mark.asyncio
async def test_a_failed_provider_call_does_not_show_its_error_to_the_caller_481(monkeypatch) -> None:
    class Boom:
        async def send(self, **_kwargs):
            raise RuntimeError("Server error for url 'http://169.58.70.37:8080/message/sendText/DIDDI2'")

    ride = SimpleNamespace(id="ride-1")
    recipient = EmergencyRecipient("support", "sms", "+2250700000000")

    result = await EmergencyNotificationService(sms_provider=Boom())._send_sms(ride, recipient, {"ride_id": "x"})

    assert result["status"] == "failed"
    assert result["reason"] == "delivery_failed"
    assert "169.58" not in str(result)


@pytest.mark.asyncio
async def test_ride_emergency_repeat_preserves_initial_alert() -> None:
    first_requested_at = datetime(2026, 9, 16, 10, 0, tzinfo=UTC)
    ride = Ride(
        id=RIDE_ID,
        passenger_user_id=USER_ID,
        emergency_status="open",
        emergency_requested_at=first_requested_at,
        emergency_note="Premiere alerte",
        pickup_location=GeoPoint(lat=5.35, lng=-4.0),
        dropoff_location=GeoPoint(lat=5.36, lng=-3.99),
        requested_at=datetime.now(UTC),
    )
    repo = FakeRideRepo(ride)
    service = RideService(
        ride_repo=repo,
        routing=FakeRouting(),
        pricing_rules=FakePricingRules(),
        emergency_contact_repo=FakeEmergencyContactRepo(),
        emergency_notifications=FakeNotifier(),
    )

    result = await service.request_emergency(
        RIDE_ID,
        actor_user_id=USER_ID,
        actor_role="user",
        note="Deuxieme alerte",
    )

    assert result["sequence"] == 1
    assert repo.saved is True
    assert ride.emergency_requested_at == first_requested_at
    assert ride.emergency_note == "Premiere alerte"


@pytest.mark.asyncio
async def test_ride_emergency_repeats_are_rate_limited() -> None:
    ride = Ride(id=RIDE_ID, passenger_user_id=USER_ID)
    repo = FakeRideRepo(ride)
    repo.events.append(
        RideEmergencyEvent(
            id=uuid4(),
            ride_id=RIDE_ID,
            actor_user_id=USER_ID,
            actor_role="user",
            requested_at=datetime.now(UTC) - timedelta(seconds=1),
        ),
    )
    service = RideService(ride_repo=repo, routing=FakeRouting(), pricing_rules=FakePricingRules())

    with pytest.raises(ApiError) as exc_info:
        await service.request_emergency(
            RIDE_ID,
            actor_user_id=USER_ID,
            actor_role="user",
            note="Encore",
        )

    assert exc_info.value.status_code == 429
    assert exc_info.value.code == "EMERGENCY_RATE_LIMITED"


# Ride detail keeps `emergency.support_notified` after the SOS answer (asked by the apps, 2026-12-16).
@pytest.mark.asyncio
@pytest.mark.parametrize(("notifier", "expected"), [(_SupportUp(), True), (_SupportDown(), False)])
async def test_the_ride_detail_keeps_whether_the_support_was_reached(notifier, expected) -> None:
    service = _sos_service(notifier)
    await service.request_emergency(RIDE_ID, actor_user_id=USER_ID, actor_role="user", note=None)
    ride = await service.ride_repo.find_by_id(RIDE_ID)

    assert await service._support_notified(ride) is expected


@pytest.mark.asyncio
async def test_a_ride_without_sos_says_the_support_was_not_notified() -> None:
    service = _sos_service(_SupportUp())
    ride = await service.ride_repo.find_by_id(RIDE_ID)

    assert ride.emergency_requested_at is None
    assert await service._support_notified(ride) is False
