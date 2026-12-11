"""Scoped S2S pricing administration consumed by the Backoffice (ticket 393).

Step 1 of dynamic surge: the multiplier can be read and changed without touching the database.
The env var `SURGE_MULTIPLIER_OVERRIDE` still wins over the stored rule (see `ride/domain/surge.py`);
the cap stays a constant in code. Mutations are audited like the dispatch admin router.
"""

from __future__ import annotations

from decimal import Decimal
from uuid import uuid4

from fastapi import APIRouter, Depends, Header, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app_base.core.auth_deps import require_backoffice_service_token, require_s2s_admin_actor
from app_base.core.deps import backoffice_audit_repo, pricing_rule_repo, session_dep
from app_base.core.errors import ApiError
from app_base.core.observability import log_event
from app_base.core.observability.context import REQUEST_ID_HEADER_PATTERN
from app_base.core.service_scopes import PRICING_READ, PRICING_WRITE
from app_base.core.settings import settings
from app_base.modules.audit.domain.entities import BackofficeAuditEvent
from app_base.modules.audit.domain.interfaces import BackofficeAuditRepository
from app_base.modules.auth.domain.entities import User
from app_base.modules.ride.domain.entities import PricingRule
from app_base.modules.ride.domain.surge import SURGE_FLOOR, effective_surge
from app_base.modules.ride.infra.repositories import SqlAlchemyPricingRuleRepository
from app_base.modules.ride.presentation.pricing_schemas import SurgeOverview, SurgeRuleView, SurgeUpdateRequest

# Quotes only price the city of `RideService._price_route`. Only this city can get its first rule here.
_PRICED_CITY = "Abidjan"
# Fare columns of a rule created by the PUT. The quote ignores them with pricing v2 and uses these same
# values as its fallback without a rule (`RideService._price_route`), so creating the row changes no price.
_NEW_RULE_BASE_FARE = Decimal("250")
_NEW_RULE_PRICE_PER_KM = Decimal("240")
_HOW_APPLIED = (
    "Mode `floor` (default): a quote uses the HIGHEST of the traffic multiplier, the demand multiplier and the "
    "rule, capped at `cap`; the rule can raise the price above traffic, never lower it. "
    "Mode `fixed`: the rule's value REPLACES traffic and demand (1.00 switches surge off), capped at `cap`. "
    "`env_override`, when set, replaces everything."
)

router = APIRouter(prefix="/internal/v1/admin/pricing", tags=["internal-pricing-admin"])
require_pricing_read = require_backoffice_service_token(required_scope=PRICING_READ)
require_pricing_write = require_backoffice_service_token(required_scope=PRICING_WRITE)


def _rule_view(rule: PricingRule) -> SurgeRuleView:
    effective, source = effective_surge(
        rule.surge_multiplier, settings.surge_multiplier_override, settings.pricing_surge_cap,
    )
    return SurgeRuleView(
        rule_id=rule.id,
        city=rule.city,
        vehicle_category=rule.vehicle_category,
        stored_multiplier=float(rule.surge_multiplier),
        effective_multiplier=float(effective),
        source=source,
        mode=rule.surge_mode,
    )


@router.get("/surge", response_model=SurgeOverview)
async def get_surge(
    _claims: dict = Depends(require_pricing_read),
    rules: SqlAlchemyPricingRuleRepository = Depends(pricing_rule_repo),
) -> SurgeOverview:
    override = settings.surge_multiplier_override
    return SurgeOverview(
        floor=float(SURGE_FLOOR),
        cap=float(settings.pricing_surge_cap),
        env_override=float(override) if override is not None else None,
        rules=[_rule_view(rule) for rule in await rules.list_active()],
        how_applied=_HOW_APPLIED,
    )


@router.put("/surge", response_model=SurgeRuleView)
async def put_surge(
    body: SurgeUpdateRequest,
    request: Request,
    request_id: str = Header(alias="X-Request-ID", pattern=REQUEST_ID_HEADER_PATTERN),
    idempotency_key: str = Header(alias="Idempotency-Key", min_length=8, max_length=160),
    claims: dict = Depends(require_pricing_write),
    actor: User = Depends(require_s2s_admin_actor),
    rules: SqlAlchemyPricingRuleRepository = Depends(pricing_rule_repo),
    audit: BackofficeAuditRepository = Depends(backoffice_audit_repo),
    session: AsyncSession = Depends(session_dep),
) -> SurgeRuleView:
    if body.surge_multiplier > settings.pricing_surge_cap:  # the cap is PRICING_SURGE_CAP (ticket 408)
        raise ApiError(
            422, "SURGE_ABOVE_CAP", "Le multiplicateur depasse le plafond.",
            {"cap": str(settings.pricing_surge_cap)},
        )
    rule = await rules.find_active(city=body.city, vehicle_category=body.vehicle_category)
    if rule is None and body.city == _PRICED_CITY:
        # Ticket 483: no row yet (fresh staging): create it, the quote reads it at once.
        rule = await rules.create(
            PricingRule(
                id=uuid4(),
                city=body.city,
                vehicle_category=body.vehicle_category,
                base_fare=_NEW_RULE_BASE_FARE,
                price_per_km=_NEW_RULE_PRICE_PER_KM,
                price_per_min=Decimal("0"),
                min_fare=Decimal("0"),
                surge_multiplier=SURGE_FLOOR,
            ),
        )
    if rule is None:
        raise ApiError(
            404, "PRICING_RULE_NOT_FOUND", "Aucune regle de prix active pour cette ville et cette categorie."
        )
    previous = rule.surge_multiplier
    previous_mode = rule.surge_mode
    new_mode = body.mode or previous_mode
    await rules.update_surge(rule.id, body.surge_multiplier, new_mode)
    await audit.record(
        BackofficeAuditEvent(
            client_id=request.headers["X-Client-ID"],
            service_subject=str(claims.get("sub") or ""),
            actor_user_id=actor.id,
            action="pricing.surge.update",
            target_type="pricing_rule",
            target_id=rule.id,
            request_id=request_id,
            idempotency_key=idempotency_key,
            reason=body.reason,
            context={
                "city": rule.city,
                "vehicle_category": rule.vehicle_category.value,
                "previous": str(previous),
                "new": str(body.surge_multiplier),
                "previous_mode": previous_mode,
                "new_mode": new_mode,
                "env_override_active": settings.surge_multiplier_override is not None,
            },
        ),
    )
    await session.commit()
    rule.surge_multiplier = body.surge_multiplier
    rule.surge_mode = new_mode
    log_event(
        "pricing.surge.updated",
        actor_user_id=actor.id,
        client_id=request.headers.get("X-Client-ID"),
        city=rule.city,
        vehicle_category=rule.vehicle_category.value,
        previous=str(previous),
        new=str(body.surge_multiplier),
        previous_mode=previous_mode,
        new_mode=new_mode,
    )
    return _rule_view(rule)
