"""Project data access. Every lookup is scoped by organization: this is the tenant boundary."""

from __future__ import annotations

import builtins
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Project


class ProjectRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, organization_id: UUID, project_id: UUID) -> Project | None:
        result = await self._session.execute(
            select(Project).where(
                Project.id == project_id, Project.organization_id == organization_id
            )
        )
        return result.scalar_one_or_none()

    async def get_by_slug(self, organization_id: UUID, slug: str) -> Project | None:
        result = await self._session.execute(
            select(Project).where(Project.organization_id == organization_id, Project.slug == slug)
        )
        return result.scalar_one_or_none()

    async def list(
        self, organization_id: UUID, *, limit: int, offset: int
    ) -> tuple[list[Project], int]:
        total = await self._session.scalar(
            select(func.count())
            .select_from(Project)
            .where(Project.organization_id == organization_id)
        )
        result = await self._session.execute(
            select(Project)
            .where(Project.organization_id == organization_id)
            .order_by(Project.name)
            .limit(limit)
            .offset(offset)
        )
        return list(result.scalars()), int(total or 0)

    async def list_all(self, organization_id: UUID) -> builtins.list[Project]:
        result = await self._session.execute(
            select(Project).where(Project.organization_id == organization_id).order_by(Project.name)
        )
        return list(result.scalars())

    def add(self, project: Project) -> None:
        self._session.add(project)

    async def delete(self, project: Project) -> None:
        await self._session.delete(project)
