from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import (
    Base,
    JSONType,
    TimestampMixin,
    UTCDateTime,
    UUIDPrimaryKeyMixin,
    str_enum,
    utcnow,
)
from app.models.enums import (
    Confidence,
    InvestigationSource,
    InvestigationStatus,
    ReportOrigin,
    StepKind,
    StepStatus,
)

if TYPE_CHECKING:
    from app.models.project import Project


class Investigation(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "investigations"
    __table_args__ = (
        Index("ix_investigations_project_created", "project_id", "created_at"),
        Index("ix_investigations_org_status", "organization_id", "status"),
    )

    # Denormalised from the project so tenant scoping and concurrency checks need no join.
    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE")
    )
    project_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True
    )
    source: Mapped[InvestigationSource] = mapped_column(str_enum(InvestigationSource))
    question: Mapped[str] = mapped_column(Text)
    status: Mapped[InvestigationStatus] = mapped_column(
        str_enum(InvestigationStatus), default=InvestigationStatus.QUEUED
    )
    stop_reason: Mapped[str | None] = mapped_column(String(32))
    time_range_start: Mapped[datetime | None]
    time_range_end: Mapped[datetime | None]
    telegram_chat_id: Mapped[int | None] = mapped_column(BigInteger)
    telegram_message_id: Mapped[int | None] = mapped_column(BigInteger)
    ai_provider: Mapped[str] = mapped_column(String(32))
    ai_model: Mapped[str] = mapped_column(String(128))
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]
    error_message: Mapped[str | None] = mapped_column(String(1000))
    llm_turns: Mapped[int] = mapped_column(Integer, default=0)
    tool_calls_count: Mapped[int] = mapped_column(Integer, default=0)
    input_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    output_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    cache_read_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    cache_write_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    estimated_cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(12, 6))

    project: Mapped[Project] = relationship()
    steps: Mapped[list[InvestigationStep]] = relationship(
        back_populates="investigation",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="InvestigationStep.sequence",
    )
    report: Mapped[InvestigationReport | None] = relationship(
        back_populates="investigation",
        cascade="all, delete-orphan",
        passive_deletes=True,
        uselist=False,
    )

    @property
    def duration_seconds(self) -> float | None:
        if self.started_at is None or self.finished_at is None:
            return None
        return (self.finished_at - self.started_at).total_seconds()


class InvestigationStep(UUIDPrimaryKeyMixin, Base):
    """One LLM call or tool execution, recorded as it happens (an audit trail of the agent)."""

    __tablename__ = "investigation_steps"
    __table_args__ = (UniqueConstraint("investigation_id", "sequence"),)

    investigation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("investigations.id", ondelete="CASCADE")
    )
    sequence: Mapped[int] = mapped_column(Integer)
    kind: Mapped[StepKind] = mapped_column(str_enum(StepKind))
    tool_name: Mapped[str | None] = mapped_column(String(64))
    tool_input: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    result_summary: Mapped[str | None] = mapped_column(Text)
    status: Mapped[StepStatus] = mapped_column(str_enum(StepStatus))
    error: Mapped[str | None] = mapped_column(String(1000))
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=utcnow, server_default=func.now()
    )

    investigation: Mapped[Investigation] = relationship(back_populates="steps")


class LogEvidence(UUIDPrimaryKeyMixin, Base):
    """A redacted log entry the agent saw, addressable by its reference (E1, E2, ...)."""

    __tablename__ = "log_evidence"
    __table_args__ = (UniqueConstraint("investigation_id", "ref"),)

    investigation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("investigations.id", ondelete="CASCADE")
    )
    ref: Mapped[str] = mapped_column(String(16))
    loki_connection_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("loki_connections.id", ondelete="SET NULL")
    )
    timestamp: Mapped[datetime]
    timestamp_ns: Mapped[int] = mapped_column(BigInteger)
    labels: Mapped[dict[str, str]] = mapped_column(JSONType)
    service: Mapped[str | None] = mapped_column(String(255))
    level: Mapped[str | None] = mapped_column(String(32))
    signature: Mapped[str] = mapped_column(String(32))
    line: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=utcnow, server_default=func.now()
    )


class InvestigationReport(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "investigation_reports"

    investigation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("investigations.id", ondelete="CASCADE"), unique=True
    )
    origin: Mapped[ReportOrigin] = mapped_column(str_enum(ReportOrigin))
    summary: Mapped[str] = mapped_column(Text)
    confidence: Mapped[Confidence] = mapped_column(str_enum(Confidence))
    evidence_sufficient: Mapped[bool] = mapped_column(Boolean)
    # The validated report; evidence references resolve against log_evidence rows.
    content: Mapped[dict[str, Any]] = mapped_column(JSONType)

    investigation: Mapped[Investigation] = relationship(back_populates="report")
