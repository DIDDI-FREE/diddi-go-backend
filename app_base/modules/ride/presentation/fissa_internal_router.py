"""S2S reading of the FISSA funnel for the Backoffice (ticket 282)."""

from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app_base.core.auth_deps import require_backoffice_service_token
from app_base.core.deps import session_dep
from app_base.core.errors import ApiError
from app_base.core.service_scopes import FISSA_READ
from app_base.modules.ride.infra.fissa_trace import FUNNEL_COUNTS, SqlAlchemyFissaFunnelRepository

MAX_PERIOD_DAYS = 366

router = APIRouter(prefix="/internal/v1/fissa", tags=["internal-fissa"])
require_fissa_read = require_backoffice_service_token(required_scope=FISSA_READ)


def _period(
    from_day: date = Query(alias="from", description="Premier jour inclus (UTC)."),
    to_day: date = Query(alias="to", description="Dernier jour inclus (UTC)."),
) -> tuple[date, date]:
    if to_day < from_day or (to_day - from_day).days >= MAX_PERIOD_DAYS:
        raise ApiError(
            422, "VALIDATION_ERROR", f"Periode invalide : de 1 a {MAX_PERIOD_DAYS} jours, `from` avant `to`.",
        )
    return from_day, to_day


@router.get("/funnel")
async def fissa_funnel(
    period: tuple[date, date] = Depends(_period),
    _claims: dict = Depends(require_fissa_read),
    session: AsyncSession = Depends(session_dep),
) -> dict:
    days = await SqlAlchemyFissaFunnelRepository(session).daily_counts(first_day=period[0], last_day=period[1])
    return {
        "from": period[0],
        "to": period[1],
        "totals": {name: sum(day[name] for day in days) for name in FUNNEL_COUNTS},
        "days": days,
    }


@router.get("/searches")
async def fissa_searches(
    period: tuple[date, date] = Depends(_period),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
    _claims: dict = Depends(require_fissa_read),
    session: AsyncSession = Depends(session_dep),
) -> dict:
    """Searches still inside the retention period, newest first."""
    items, total = await SqlAlchemyFissaFunnelRepository(session).list_searches(
        first_day=period[0], last_day=period[1], page=page, page_size=page_size,
    )
    return {
        "data": items,
        "pagination": {
            "page": page,
            "page_size": page_size,
            "total_items": total,
            "total_pages": max(1, (total + page_size - 1) // page_size),
        },
    }
