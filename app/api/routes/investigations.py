from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, status

from app.api.deps import SessionDep, investigation_service
from app.models.enums import InvestigationSource
from app.schemas.common import Page, PageParams
from app.schemas.investigations import (
    EvidenceRead,
    InvestigationCreate,
    InvestigationDetail,
    InvestigationRead,
    InvestigationReportRead,
)
from app.services.investigations import InvestigationService

router = APIRouter(tags=["investigations"])
Investigations = Annotated[InvestigationService, Depends(investigation_service)]


@router.post(
    "/projects/{project_id}/investigations",
    response_model=InvestigationRead,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Start an AI investigation (runs asynchronously; poll the investigation for status)",
)
async def start_investigation(
    project_id: UUID, data: InvestigationCreate, investigations: Investigations
) -> InvestigationRead:
    investigation = await investigations.create(project_id, data, source=InvestigationSource.API)
    return InvestigationRead.model_validate(investigation)


@router.get("/projects/{project_id}/investigations", response_model=Page[InvestigationRead])
async def list_investigations(
    project_id: UUID, investigations: Investigations, page: Annotated[PageParams, Depends()]
) -> Page[InvestigationRead]:
    items, total = await investigations.list(project_id, limit=page.limit, offset=page.offset)
    return Page(
        items=[InvestigationRead.model_validate(i) for i in items],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get("/investigations/{investigation_id}", response_model=InvestigationDetail)
async def get_investigation(
    investigation_id: UUID, investigations: Investigations
) -> InvestigationDetail:
    return InvestigationDetail.model_validate(
        await investigations.get(investigation_id, with_steps=True)
    )


@router.get("/investigations/{investigation_id}/report", response_model=InvestigationReportRead)
async def get_report(
    investigation_id: UUID, investigations: Investigations
) -> InvestigationReportRead:
    report, evidence = await investigations.get_report(investigation_id)
    return InvestigationReportRead(
        investigation_id=report.investigation_id,
        origin=report.origin,
        summary=report.summary,
        confidence=report.confidence,
        evidence_sufficient=report.evidence_sufficient,
        content=report.content,
        evidence=[EvidenceRead.model_validate(e) for e in evidence],
        created_at=report.created_at,
    )


@router.post("/investigations/{investigation_id}/cancel", response_model=InvestigationRead)
async def cancel_investigation(
    investigation_id: UUID, investigations: Investigations, session: SessionDep
) -> InvestigationRead:
    investigation = await investigations.cancel(investigation_id)
    await session.commit()
    return InvestigationRead.model_validate(investigation)
