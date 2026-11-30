from __future__ import annotations

import builtins
import re
import unicodedata
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, NotFoundError, ValidationFailedError
from app.models import Project
from app.repositories.projects import ProjectRepository
from app.schemas.projects import ProjectCreate, ProjectUpdate
from app.services.actor import Actor
from app.services.audit import AuditService


def slugify(name: str) -> str:
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_name.lower()).strip("-")
    return slug[:64].strip("-")


class ProjectService:
    def __init__(self, session: AsyncSession, actor: Actor) -> None:
        self._session = session
        self._actor = actor
        self._projects = ProjectRepository(session)
        self._audit = AuditService(session)

    async def get(self, project_id: UUID) -> Project:
        project = await self._projects.get(self._actor.organization_id, project_id)
        if project is None:
            raise NotFoundError("Project not found.")
        return project

    async def list(self, *, limit: int, offset: int) -> tuple[list[Project], int]:
        return await self._projects.list(self._actor.organization_id, limit=limit, offset=offset)

    async def list_all(self) -> builtins.list[Project]:
        return await self._projects.list_all(self._actor.organization_id)

    async def find(self, reference: str) -> Project | None:
        """Resolve a user-typed reference (slug or case-insensitive name)."""
        reference = reference.strip()
        project = await self._projects.get_by_slug(self._actor.organization_id, reference.lower())
        if project is not None:
            return project
        target = reference.casefold()
        for candidate in await self.list_all():
            if candidate.name.casefold() == target or candidate.slug == slugify(reference):
                return candidate
        return None

    async def match_in_text(self, text: str, *, prefix: bool = False) -> builtins.list[Project]:
        """Projects whose name or slug appears as a whole word in free text. With `prefix` the
        word may continue, which matches inflected names ("shopda", "shop-da")."""
        lowered = text.casefold()
        end = "" if prefix else r"(?![\w-])"
        matches = []
        for project in await self.list_all():
            for token in {project.name.casefold(), project.slug}:
                if re.search(rf"(?<![\w-]){re.escape(token)}{end}", lowered):
                    matches.append(project)
                    break
        return matches

    async def create(self, data: ProjectCreate) -> Project:
        self._actor.require_manage()
        slug = data.slug or slugify(data.name)
        if not slug:
            raise ValidationFailedError("Could not derive a slug from the name; provide one.")
        if await self._projects.get_by_slug(self._actor.organization_id, slug):
            raise ConflictError(f"A project with slug '{slug}' already exists.")
        project = Project(
            organization_id=self._actor.organization_id,
            name=data.name.strip(),
            slug=slug,
            description=data.description,
            stack=data.stack,
        )
        self._projects.add(project)
        await self._session.flush()
        self._audit.record(
            "project.created", actor=self._actor, resource_type="project", resource_id=project.id
        )
        return project

    async def update(self, project_id: UUID, data: ProjectUpdate) -> Project:
        self._actor.require_manage()
        project = await self.get(project_id)
        for field, value in data.model_dump(exclude_unset=True).items():
            setattr(project, field, value)
        self._audit.record(
            "project.updated", actor=self._actor, resource_type="project", resource_id=project.id
        )
        return project

    async def delete(self, project_id: UUID) -> None:
        self._actor.require_manage()
        project = await self.get(project_id)
        await self._projects.delete(project)
        self._audit.record(
            "project.deleted",
            actor=self._actor,
            resource_type="project",
            resource_id=project_id,
            details={"name": project.name},
        )
