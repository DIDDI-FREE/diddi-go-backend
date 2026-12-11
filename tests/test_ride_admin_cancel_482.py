"""Operator cancel of a ride through the S2S route (ticket 482).

The route is mounted on a small app of its own here, with the token and storage layers replaced: those
have their own tests. `app_base/main.py` mounts the real one.
"""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError

from app_base.core.auth_deps import require_s2s_admin_actor
from app_base.core.deps import (
    backoffice_audit_repo,
    matching_service,
    ride_cancel_command_store,
    ride_service,
    session_dep,
)
from app_base.core.errors import ApiError, api_error_handler, request_validation_error_handler
from app_base.modules.ride.presentation import ride_admin_router as module

pytestmark = pytest.mark.unit

RIDE_ID = uuid4()


class FakeService:
    def __init__(self, error: ApiError | None = None) -> None:
        self.error = error
        self.calls: list[tuple] = []

    async def cancel(self, ride_id, reason, *, actor_user_id, actor_role) -> dict:
        self.calls.append((ride_id, reason, actor_user_id, actor_role))
        if self.error:
            raise self.error
        return {"id": str(ride_id), "status": "cancelled_by_passenger", "cancelled_at": "2026-12-11T10:00:00Z"}

    async def load_ride(self, ride_id):
        return SimpleNamespace(id=ride_id)


class FakeMatching:
    def __init__(self) -> None:
        self.released: list = []

    async def release_driver(self, ride) -> None:
        self.released.append(ride.id)


class FakeCommands:
    def __init__(self) -> None:
        self.completed = 0
        self.released = 0

    async def reserve(self, **_kwargs):
        return SimpleNamespace(cached_response=None)

    async def complete(self, _reservation, _result) -> None:
        self.completed += 1

    async def release(self, _reservation) -> None:
        self.released += 1


class FakeAudit:
    def __init__(self) -> None:
        self.events: list = []

    async def record(self, event):
        self.events.append(event)
        return SimpleNamespace(id=uuid4())


class FakeSession:
    commits = 0

    async def commit(self) -> None:
        FakeSession.commits += 1


def build(service: FakeService):
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.add_exception_handler(RequestValidationError, request_validation_error_handler)
    app.include_router(module.router)
    actor = SimpleNamespace(id=uuid4())
    matching, commands, audit = FakeMatching(), FakeCommands(), FakeAudit()
    app.dependency_overrides[module.require_rides_cancel] = lambda: {"sub": "service:backoffice"}
    app.dependency_overrides[require_s2s_admin_actor] = lambda: actor
    app.dependency_overrides[ride_service] = lambda: service
    app.dependency_overrides[matching_service] = lambda: matching
    app.dependency_overrides[ride_cancel_command_store] = lambda: commands
    app.dependency_overrides[backoffice_audit_repo] = lambda: audit
    app.dependency_overrides[session_dep] = lambda: FakeSession()
    return app, actor, matching, commands, audit


def headers() -> dict[str, str]:
    return {"X-Request-ID": f"req-{uuid4().hex[:12]}", "Idempotency-Key": uuid4().hex, "X-Client-ID": "backoffice-test"}


async def post(app: FastAPI, body: dict):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post(f"/internal/v1/rides/{RIDE_ID}/cancel", json=body, headers=headers())


async def test_the_operator_cancels_the_ride_frees_the_driver_and_leaves_an_audit_row() -> None:
    service = FakeService()
    app, actor, matching, commands, audit = build(service)

    r = await post(app, {"reason": "diddi-tests: annulation admin"})

    assert r.status_code == 200, r.text
    assert r.json()["status"] == "cancelled_by_passenger"
    assert service.calls == [(RIDE_ID, "other", actor.id, "admin")]
    assert matching.released == [RIDE_ID]
    assert commands.completed == 1
    assert [(e.action, e.reason, e.target_id) for e in audit.events] == [
        ("ride.cancel", "diddi-tests: annulation admin", RIDE_ID),
    ]


async def test_a_finished_ride_is_refused_and_the_command_is_released() -> None:
    service = FakeService(ApiError(409, "RIDE_ALREADY_COMPLETED", "La course est deja terminee."))
    app, _actor, matching, commands, audit = build(service)

    r = await post(app, {"reason": "trop tard"})

    assert r.status_code == 409
    assert r.json()["error"]["code"] == "RIDE_ALREADY_COMPLETED"
    assert (commands.completed, commands.released) == (0, 1)
    assert audit.events == [] and matching.released == []


async def test_a_reason_is_required() -> None:
    app, *_ = build(FakeService())

    assert (await post(app, {})).status_code == 422
    assert (await post(app, {"reason": "x"})).status_code == 422


def test_the_real_app_mounts_the_route() -> None:
    from app_base.main import app as real_app

    assert "post" in real_app.openapi()["paths"]["/internal/v1/rides/{ride_id}/cancel"]
