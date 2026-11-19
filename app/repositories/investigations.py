from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models import Investigation, InvestigationReport, InvestigationStep, LogEvidence
from app.models.enums import InvestigationStatus

ACTIVE_STATUSES = (InvestigationStatus.QUEUED, InvestigationStatus.RUNNING)


class InvestigationRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(
        self, organization_id: UUID, investigation_id: UUID, *, with_steps: bool = False
    ) -> Investigation | None:
        statement = select(Investigation).where(
            Investigation.id == investigation_id, Investigation.organization_id == organization_id
        )
        if with_steps:
            statement = statement.options(selectinload(Investigation.steps))
        result = await self._session.execute(statement)
        return result.scalar_one_or_none()

    async def get_unscoped(self, investigation_id: UUID) -> Investigation | None:
        """For the worker, which acts on behalf of the investigation's own tenant."""
        return await self._session.get(Investigation, investigation_id)

    async def list_for_project(
        self, organization_id: UUID, project_id: UUID, *, limit: int, offset: int
    ) -> tuple[list[Investigation], int]:
        condition = (Investigation.organization_id == organization_id) & (
            Investigation.project_id == project_id
        )
        total = await self._session.scalar(
            select(func.count()).select_from(Investigation).where(condition)
        )
        result = await self._session.execute(
            select(Investigation)
            .where(condition)
            .order_by(Investigation.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
        return list(result.scalars()), int(total or 0)

    async def list_recent_for_user(
        self, organization_id: UUID, user_id: UUID, *, limit: int
    ) -> list[Investigation]:
        result = await self._session.execute(
            select(Investigation)
            .where(
                Investigation.organization_id == organization_id,
                Investigation.created_by_user_id == user_id,
            )
            .order_by(Investigation.created_at.desc())
            .limit(limit)
        )
        return list(result.scalars())

    async def count_active(self, organization_id: UUID) -> int:
        count = await self._session.scalar(
            select(func.count())
            .select_from(Investigation)
            .where(
                Investigation.organization_id == organization_id,
                Investigation.status.in_(ACTIVE_STATUSES),
            )
        )
        return int(count or 0)

    async def get_report(self, investigation_id: UUID) -> InvestigationReport | None:
        result = await self._session.execute(
            select(InvestigationReport).where(
                InvestigationReport.investigation_id == investigation_id
            )
        )
        return result.scalar_one_or_none()

    async def list_evidence(self, investigation_id: UUID) -> list[LogEvidence]:
        result = await self._session.execute(
            select(LogEvidence)
            .where(LogEvidence.investigation_id == investigation_id)
            .order_by(LogEvidence.timestamp_ns)
        )
        return list(result.scalars())

    async def next_step_sequence(self, investigation_id: UUID) -> int:
        current = await self._session.scalar(
            select(func.max(InvestigationStep.sequence)).where(
                InvestigationStep.investigation_id == investigation_id
            )
        )
        return int(current or 0) + 1

    async def fail_stale(self, *, started_before: datetime, now: datetime) -> int:
        """Mark investigations orphaned by a crashed worker as failed."""
        result = await self._session.execute(
            update(Investigation)
            .where(
                Investigation.status.in_(ACTIVE_STATUSES),
                func.coalesce(Investigation.started_at, Investigation.created_at) < started_before,
            )
            .values(
                status=InvestigationStatus.FAILED,
                stop_reason="stale",
                error_message="The investigation was interrupted before it finished.",
                finished_at=now,
            )
        )
        return int(getattr(result, "rowcount", 0) or 0)

    def add(self, entity: object) -> None:
        self._session.add(entity)
