from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AuditLog
from app.repositories.usage import AuditRepository, UsageRepository
from app.schemas.ai import UsageBreakdown, UsageSummary
from app.services.actor import Actor


def _breakdown(row: dict[str, Any]) -> UsageBreakdown:
    return UsageBreakdown(**{k: v for k, v in row.items() if k != "investigations"})


class UsageService:
    def __init__(self, session: AsyncSession, actor: Actor) -> None:
        self._actor = actor
        self._usage = UsageRepository(session)
        self._audit = AuditRepository(session)

    async def summary(
        self, *, start: datetime, end: datetime, project_id: UUID | None = None
    ) -> UsageSummary:
        org = self._actor.organization_id
        totals = await self._usage.aggregate(
            org, start=start, end=end, group_by="total", project_id=project_id
        )
        total_row = (
            totals[0]
            if totals
            else {
                "key": "total",
                "requests": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "estimated_cost_usd": Decimal("0"),
                "investigations": 0,
            }
        )
        by_model = await self._usage.aggregate(
            org, start=start, end=end, group_by="model", project_id=project_id
        )
        by_project = await self._usage.aggregate(
            org, start=start, end=end, group_by="project", project_id=project_id
        )
        return UsageSummary(
            start=start,
            end=end,
            investigations=total_row["investigations"],
            totals=_breakdown(total_row),
            by_model=[_breakdown(r) for r in by_model],
            by_project=[_breakdown(r) for r in by_project],
        )

    async def audit_log(self, *, limit: int, offset: int) -> tuple[list[AuditLog], int]:
        self._actor.require_manage()
        return await self._audit.list(self._actor.organization_id, limit=limit, offset=offset)
