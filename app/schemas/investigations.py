from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Self
from uuid import UUID

from pydantic import BaseModel, Field, model_validator

from app.models.enums import (
    Confidence,
    InvestigationSource,
    InvestigationStatus,
    ReportOrigin,
    StepKind,
    StepStatus,
)
from app.schemas.common import APIModel


class InvestigationCreate(BaseModel):
    question: str = Field(min_length=5, max_length=4000)
    time_range_start: datetime | None = None
    time_range_end: datetime | None = None

    @model_validator(mode="after")
    def _check_range(self) -> Self:
        for value in (self.time_range_start, self.time_range_end):
            if value is not None and value.tzinfo is None:
                raise ValueError("time range values must include a timezone offset")
        if (
            self.time_range_start
            and self.time_range_end
            and self.time_range_start >= self.time_range_end
        ):
            raise ValueError("time_range_start must be before time_range_end")
        return self


class InvestigationRead(APIModel):
    id: UUID
    project_id: UUID
    source: InvestigationSource
    question: str
    status: InvestigationStatus
    stop_reason: str | None
    ai_provider: str
    ai_model: str
    time_range_start: datetime | None
    time_range_end: datetime | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    duration_seconds: float | None
    llm_turns: int
    tool_calls_count: int
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    estimated_cost_usd: Decimal | None
    error_message: str | None


class InvestigationStepRead(APIModel):
    sequence: int
    kind: StepKind
    tool_name: str | None
    tool_input: dict[str, Any] | None
    result_summary: str | None
    status: StepStatus
    error: str | None
    duration_ms: int
    input_tokens: int
    output_tokens: int
    created_at: datetime


class InvestigationDetail(InvestigationRead):
    steps: list[InvestigationStepRead]


class EvidenceRead(APIModel):
    ref: str
    timestamp: datetime
    service: str | None
    level: str | None
    labels: dict[str, str]
    line: str


class InvestigationReportRead(APIModel):
    investigation_id: UUID
    origin: ReportOrigin
    summary: str
    confidence: Confidence
    evidence_sufficient: bool
    content: dict[str, Any]
    evidence: list[EvidenceRead]
    created_at: datetime
