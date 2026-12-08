"""Attempt counter of the driver status outbox, on real Postgres (ticket 285)."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app_base.core.database import async_session_factory, engine
from app_base.modules.auth.infra.models import UserModel
from app_base.modules.ride.infra.capability_projection_repository import (
    SqlAlchemyDriverCapabilityProjectionRepository,
)
from app_base.modules.ride.infra.models import DriverCapabilityProjectionEventModel


@pytest.mark.asyncio
async def test_refresh_starts_a_new_attempt_count() -> None:
    async with async_session_factory() as session:
        user_id = uuid4()
        session.add(UserModel(id=user_id, phone=f"+225{user_id.int % 10_000_000_000:010d}", role="user"))
        await session.flush()
        repository = SqlAlchemyDriverCapabilityProjectionRepository(session)
        event = await repository.enqueue(user_id, operational_status="offline", actions=["go_online"])
        now = datetime.now(UTC)
        await repository.mark_retry(event, now=now, next_attempt_at=now, error="502")
        await repository.mark_succeeded(event, now=now)
        row = await session.get(DriverCapabilityProjectionEventModel, event.id)
        assert row.attempts == 2

        assert await repository.schedule_stale_refresh(before=now + timedelta(seconds=1), now=now, limit=1000)

        assert row.status == "pending"
        assert row.attempts == 0
        await session.rollback()
    await engine.dispose()
