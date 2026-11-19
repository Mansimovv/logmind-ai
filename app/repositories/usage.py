from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import func, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AIProviderConfig, AuditLog, Project, UsageRecord


class UsageRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def add(self, record: UsageRecord) -> None:
        self._session.add(record)

    async def aggregate(
        self,
        organization_id: UUID,
        *,
        start: datetime,
        end: datetime,
        group_by: str,
        project_id: UUID | None = None,
    ) -> list[dict[str, Any]]:
        key_column: Any
        if group_by == "model":
            key_column = (UsageRecord.provider + "/" + UsageRecord.model).label("key")
        elif group_by == "project":
            key_column = func.coalesce(Project.name, "(deleted project)").label("key")
        else:
            key_column = literal("total").label("key")
        statement = select(
            key_column,
            func.coalesce(func.sum(UsageRecord.requests), 0),
            func.coalesce(func.sum(UsageRecord.input_tokens), 0),
            func.coalesce(func.sum(UsageRecord.output_tokens), 0),
            func.coalesce(func.sum(UsageRecord.cache_read_tokens), 0),
            func.coalesce(func.sum(UsageRecord.cache_write_tokens), 0),
            func.coalesce(func.sum(UsageRecord.estimated_cost_usd), 0),
            func.count(func.distinct(UsageRecord.investigation_id)),
        ).where(
            UsageRecord.organization_id == organization_id,
            UsageRecord.created_at >= start,
            UsageRecord.created_at < end,
        )
        if project_id is not None:
            statement = statement.where(UsageRecord.project_id == project_id)
        if group_by == "project":
            statement = statement.outerjoin(Project, Project.id == UsageRecord.project_id)
        if group_by in ("model", "project"):
            statement = statement.group_by(key_column).order_by(key_column)
        rows = (await self._session.execute(statement)).all()
        return [
            {
                "key": str(row[0]),
                "requests": int(row[1]),
                "input_tokens": int(row[2]),
                "output_tokens": int(row[3]),
                "cache_read_tokens": int(row[4]),
                "cache_write_tokens": int(row[5]),
                "estimated_cost_usd": Decimal(str(row[6])).quantize(Decimal("0.000001")),
                "investigations": int(row[7]),
            }
            for row in rows
        ]


class AIConfigRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_for_org(self, organization_id: UUID) -> AIProviderConfig | None:
        result = await self._session.execute(
            select(AIProviderConfig).where(
                AIProviderConfig.organization_id == organization_id,
                AIProviderConfig.project_id.is_(None),
            )
        )
        return result.scalar_one_or_none()

    async def get_for_project(
        self, organization_id: UUID, project_id: UUID
    ) -> AIProviderConfig | None:
        result = await self._session.execute(
            select(AIProviderConfig).where(
                AIProviderConfig.organization_id == organization_id,
                AIProviderConfig.project_id == project_id,
            )
        )
        return result.scalar_one_or_none()

    def add(self, config: AIProviderConfig) -> None:
        self._session.add(config)

    async def delete(self, config: AIProviderConfig) -> None:
        await self._session.delete(config)


class AuditRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def add(self, entry: AuditLog) -> None:
        self._session.add(entry)

    async def list(
        self, organization_id: UUID, *, limit: int, offset: int
    ) -> tuple[list[AuditLog], int]:
        total = await self._session.scalar(
            select(func.count())
            .select_from(AuditLog)
            .where(AuditLog.organization_id == organization_id)
        )
        result = await self._session.execute(
            select(AuditLog)
            .where(AuditLog.organization_id == organization_id)
            .order_by(AuditLog.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
        return list(result.scalars()), int(total or 0)
