from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from src.enums import OrderStatus


class SampleRow(BaseModel):
    """A historical row: completed when ``actual_minutes`` is present, otherwise
    open at handover and censored at ``worked_minutes``."""
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)
    ref: str = Field(min_length=1, max_length=48, pattern=r"^[A-Za-z0-9._-]+$")
    sleeper_count: int = Field(ge=5, le=250)
    haul_distance_m: float = Field(ge=0, le=1200)
    water_depth_cm: float = Field(ge=0, le=60)
    worked_minutes: float | None = Field(default=None, ge=5, le=600)
    actual_minutes: float | None = Field(default=None, ge=5, le=600)


class OrderTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)
    ref: str = Field(min_length=1, max_length=48, pattern=r"^[A-Za-z0-9._-]+$")
    sleeper_count: int = Field(ge=5, le=250)
    haul_distance_m: float = Field(ge=0, le=1200)
    water_depth_cm: float = Field(ge=0, le=60)


class LedgerInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=3, max_length=120, pattern=r"^[^/\\]+$")
    sample: list[SampleRow] = Field(min_length=1, max_length=5000)
    orders: list[OrderTarget] = Field(min_length=1, max_length=5000)
    target_quantile: float = Field(0.85, ge=0.55, le=0.95)
    work_limit_minutes: int = Field(220, ge=5, le=600)


class StoppageInput(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)
    reported_minutes: float = Field(ge=5, le=600)
    misreported_minutes: float = Field(0, ge=0, le=595)


class AcceptInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    note: str = Field(min_length=8, max_length=600)


class LedgerItem(BaseModel):
    id: UUID
    name: str
    target_quantile: float
    work_limit_minutes: int
    created_at: Any


class OrderItem(BaseModel):
    ref: str
    status: OrderStatus
    reserved_minutes: int | None
    signed_tier: int | None
    revision: int
    basis: dict[str, Any] | None
    accepted_tier: int | None
    accepted_basis: dict[str, Any] | None


class HandoverItem(BaseModel):
    ref: str
    reserved_minutes: int
    basis: dict[str, Any]


class LedgerDetail(LedgerItem):
    orders: list[OrderItem]
    handover: list[HandoverItem]
