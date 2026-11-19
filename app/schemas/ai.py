from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

from app.core.config import AIProviderName
from app.schemas.common import APIModel

ReasoningEffort = Literal["low", "medium", "high", "xhigh", "max"]


class AIConfigUpsert(BaseModel):
    provider: AIProviderName
    model: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:\-/]+$")
    reasoning_effort: ReasoningEffort | None = None
    max_tool_calls: int | None = Field(default=None, ge=1, le=200)
    max_duration_seconds: int | None = Field(default=None, ge=30, le=3600)
    max_total_tokens: int | None = Field(default=None, ge=10_000, le=5_000_000)


class AIConfigRead(APIModel):
    id: UUID
    organization_id: UUID
    project_id: UUID | None
    provider: AIProviderName
    model: str
    reasoning_effort: str | None
    max_tool_calls: int | None
    max_duration_seconds: int | None
    max_total_tokens: int | None
    updated_at: datetime


class EffectiveAIConfig(BaseModel):
    provider: AIProviderName
    model: str
    reasoning_effort: str | None
    max_tool_calls: int
    max_duration_seconds: int
    max_total_tokens: int
    source: Literal["project", "organization", "environment"]


class UsageBreakdown(BaseModel):
    key: str
    requests: int
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    estimated_cost_usd: Decimal


class UsageSummary(BaseModel):
    start: datetime
    end: datetime
    investigations: int
    totals: UsageBreakdown
    by_model: list[UsageBreakdown]
    by_project: list[UsageBreakdown]


class AuditLogRead(APIModel):
    id: UUID
    actor_type: str
    actor_user_id: UUID | None
    actor_telegram_id: int | None
    action: str
    resource_type: str | None
    resource_id: str | None
    ip_address: str | None
    details: dict[str, object]
    created_at: datetime
