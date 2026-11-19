from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Response, status

from app.api.deps import SessionDep, project_service
from app.schemas.common import Page, PageParams
from app.schemas.projects import ProjectCreate, ProjectRead, ProjectUpdate
from app.services.projects import ProjectService

router = APIRouter(prefix="/projects", tags=["projects"])
Projects = Annotated[ProjectService, Depends(project_service)]


@router.get("", response_model=Page[ProjectRead])
async def list_projects(
    projects: Projects, page: Annotated[PageParams, Depends()]
) -> Page[ProjectRead]:
    items, total = await projects.list(limit=page.limit, offset=page.offset)
    return Page(
        items=[ProjectRead.model_validate(p) for p in items],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.post("", response_model=ProjectRead, status_code=status.HTTP_201_CREATED)
async def create_project(
    data: ProjectCreate, projects: Projects, session: SessionDep
) -> ProjectRead:
    project = await projects.create(data)
    await session.commit()
    return ProjectRead.model_validate(project)


@router.get("/{project_id}", response_model=ProjectRead)
async def get_project(project_id: UUID, projects: Projects) -> ProjectRead:
    return ProjectRead.model_validate(await projects.get(project_id))


@router.patch("/{project_id}", response_model=ProjectRead)
async def update_project(
    project_id: UUID, data: ProjectUpdate, projects: Projects, session: SessionDep
) -> ProjectRead:
    project = await projects.update(project_id, data)
    await session.commit()
    await session.refresh(project)
    return ProjectRead.model_validate(project)


@router.delete("/{project_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_project(project_id: UUID, projects: Projects, session: SessionDep) -> Response:
    await projects.delete(project_id)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
