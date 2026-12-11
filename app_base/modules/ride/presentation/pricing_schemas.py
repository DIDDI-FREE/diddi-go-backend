"""Request/response models for the S2S pricing admin API (ticket 393)."""

from __future__ import annotations

from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

from app_base.modules.ride.domain.entities import VehicleCategory
from app_base.modules.ride.domain.surge import SURGE_FLOOR


class SurgeRuleView(BaseModel):
    rule_id: UUID
    city: str
    vehicle_category: VehicleCategory
    stored_multiplier: float = Field(description="Value stored on the active rule.")
    effective_multiplier: float = Field(description="Value applied to new quotes.")
    source: str = Field(description="`env_override`, `rule` or `default`.")
    mode: Literal["floor", "fixed"] = Field(
        default="floor",
        description="`floor`: the highest of traffic, demand and this value. `fixed`: this value replaces them.",
    )


class SurgeOverview(BaseModel):
    floor: float
    cap: float
    env_override: float | None = Field(description="SURGE_MULTIPLIER_OVERRIDE; when set it wins over every rule.")
    rules: list[SurgeRuleView]
    how_applied: str = Field(
        description="How the multiplier of a quote is built, so an operator knows what a rule can do.",
    )


class SurgeUpdateRequest(BaseModel):
    city: str = Field(min_length=1, max_length=50)
    vehicle_category: VehicleCategory
    surge_multiplier: Decimal = Field(ge=SURGE_FLOOR, le=Decimal("3.00"), decimal_places=2)
    reason: str = Field(min_length=3, max_length=500)
    mode: Literal["floor", "fixed"] | None = Field(
        default=None,
        description="Omitted: keep the rule's current mode (`floor` for a new rule). `fixed` replaces traffic and "
        "demand with the value (1.00 switches the surge off); `floor` compares it with them.",
    )
