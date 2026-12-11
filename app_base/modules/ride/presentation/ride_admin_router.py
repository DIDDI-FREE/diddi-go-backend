"""Scoped S2S ride administration consumed by the Backoffice (ticket 482).

`POST /internal/v1/rides/{ride_id}/cancel`: an operator cancels a ride from DiddiAdmin. The user route
`POST /v1/rides/{id}/cancel` needs the passenger's or driver's own token, which a service token is not,
so the command had no way to work. Same rules as that route (a finished or already cancelled ride is
refused with 409), plus an audit row with the operator's reason.
"""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app_base.core.auth_deps import require_backoffice_service_token, require_s2s_admin_actor
from app_base.core.deps import (
    backoffice_audit_repo,
    matching_service,
    ride_cancel_command_store,
    ride_service,
    session_dep,
)
from app_base.core.observability import log_event
from app_base.core.observability.context import REQUEST_ID_HEADER_PATTERN
from app_base.core.s2s_command_store import S2SCommandStore
from app_base.core.service_scopes import RIDES_CANCEL
from app_base.modules.audit.domain.entities import BackofficeAuditEvent
from app_base.modules.audit.domain.interfaces import BackofficeAuditRepository
from app_base.modules.auth.domain.entities import User
from app_base.modules.ride.application.matching_service import MatchingService
from app_base.modules.ride.application.services import RideService
from app_base.modules.ride.domain.entities import CancelReason
from app_base.modules.ride.presentation.websocket import manager

router = APIRouter(prefix="/internal/v1/rides", tags=["internal-ride-admin"])
require_rides_cancel = require_backoffice_service_token(required_scope=RIDES_CANCEL)


class RideAdminCancelRequest(BaseModel):
    reason: str = Field(min_length=3, max_length=500, description="Why the operator cancels (audited).")


@router.post("/{ride_id}/cancel")
async def cancel_ride_as_operator(
    ride_id: UUID,
    payload: RideAdminCancelRequest,
    request: Request,
    request_id: str = Header(alias="X-Request-ID", pattern=REQUEST_ID_HEADER_PATTERN),
    idempotency_key: str = Header(alias="Idempotency-Key", min_length=8, max_length=160),
    claims: dict = Depends(require_rides_cancel),
    actor: User = Depends(require_s2s_admin_actor),
    service: RideService = Depends(ride_service),
    matching: MatchingService = Depends(matching_service),
    commands: S2SCommandStore = Depends(ride_cancel_command_store),
    audit: BackofficeAuditRepository = Depends(backoffice_audit_repo),
    session: AsyncSession = Depends(session_dep),
) -> dict:
    client_id = request.headers["X-Client-ID"]
    reservation = await commands.reserve(
        client_id=client_id,
        idempotency_key=idempotency_key,
        payload={"ride_id": str(ride_id), "actor_user_id": str(actor.id), "reason": payload.reason},
    )
    if reservation.cached_response is not None:
        return reservation.cached_response
    try:
        result = await service.cancel(
            ride_id, CancelReason.OTHER.value, actor_user_id=actor.id, actor_role="admin",
        )
        audit_event = await audit.record(
            BackofficeAuditEvent(
                client_id=client_id,
                service_subject=str(claims.get("sub") or ""),
                actor_user_id=actor.id,
                action="ride.cancel",
                target_type="ride",
                target_id=ride_id,
                request_id=request_id,
                idempotency_key=idempotency_key,
                reason=payload.reason,
                context={"result_status": result.get("status")},
            ),
        )
        await session.commit()
        await commands.complete(reservation, result)
    except Exception:
        await commands.release(reservation)
        raise
    # Same follow-up as the user route: free an assigned driver, drop outstanding offers, tell the apps.
    await matching.release_driver(await service.load_ride(ride_id))
    await manager.broadcast_status_changed(ride_id, result["status"])
    log_event(
        "ride.cancel.s2s",
        ride_id=ride_id,
        actor_user_id=actor.id,
        service_subject=claims.get("sub"),
        client_id=client_id,
        idempotency_key=idempotency_key,
        audit_id=audit_event.id,
    )
    return result
