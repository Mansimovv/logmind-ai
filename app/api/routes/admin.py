"""AI configuration, usage/cost reporting and the audit log."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response, status

from app.api.deps import SessionDep, ai_config_service, usage_service
from app.core.errors import NotFoundError, ValidationFailedError
from app.schemas.ai import (
    AIConfigRead,
    AIConfigUpsert,
    AuditLogRead,
    EffectiveAIConfig,
    UsageSummary,
)
from app.schemas.common import Page, PageParams
from app.services.ai_config import AIConfigService
from app.services.usage import UsageService

router = APIRouter(tags=["ai & usage"])
AIConfigs = Annotated[AIConfigService, Depends(ai_config_service)]
Usage = Annotated[UsageService, Depends(usage_service)]
_MAX_USAGE_RANGE = timedelta(days=366)


async def _read(configs: AIConfigService, project_id: UUID | None) -> AIConfigRead:
    config = await configs.get(project_id)
    if config is None:
        raise NotFoundError("No AI configuration is stored at this level.")
    return AIConfigRead.model_validate(config)


@router.get(
    "/ai-config", response_model=AIConfigRead, summary="Organization default AI configuration"
)
async def get_org_config(configs: AIConfigs) -> AIConfigRead:
    return await _read(configs, None)


@router.put("/ai-config", response_model=AIConfigRead)
async def put_org_config(
    data: AIConfigUpsert, configs: AIConfigs, session: SessionDep
) -> AIConfigRead:
    config = await configs.upsert(None, data)
    await session.commit()
    await session.refresh(config)
    return AIConfigRead.model_validate(config)


@router.delete("/ai-config", status_code=status.HTTP_204_NO_CONTENT)
async def delete_org_config(configs: AIConfigs, session: SessionDep) -> Response:
    await configs.delete(None)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/projects/{project_id}/ai-config", response_model=AIConfigRead)
async def get_project_config(project_id: UUID, configs: AIConfigs) -> AIConfigRead:
    return await _read(configs, project_id)


@router.put("/projects/{project_id}/ai-config", response_model=AIConfigRead)
async def put_project_config(
    project_id: UUID, data: AIConfigUpsert, configs: AIConfigs, session: SessionDep
) -> AIConfigRead:
    config = await configs.upsert(project_id, data)
    await session.commit()
    await session.refresh(config)
    return AIConfigRead.model_validate(config)


@router.delete("/projects/{project_id}/ai-config", status_code=status.HTTP_204_NO_CONTENT)
async def delete_project_config(
    project_id: UUID, configs: AIConfigs, session: SessionDep
) -> Response:
    await configs.delete(project_id)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/projects/{project_id}/ai-config/effective", response_model=EffectiveAIConfig)
async def effective_config(project_id: UUID, configs: AIConfigs) -> EffectiveAIConfig:
    return await configs.effective(project_id)


@router.get("/usage", response_model=UsageSummary, summary="Token usage and estimated AI cost")
async def usage_summary(
    usage: Usage,
    start: Annotated[datetime | None, Query(description="Defaults to 30 days ago.")] = None,
    end: Annotated[datetime | None, Query(description="Defaults to now.")] = None,
    project_id: UUID | None = None,
) -> UsageSummary:
    end = end or datetime.now(UTC)
    start = start or end - timedelta(days=30)
    if start.tzinfo is None or end.tzinfo is None:
        raise ValidationFailedError("start and end must include a timezone offset.")
    if start >= end or end - start > _MAX_USAGE_RANGE:
        raise ValidationFailedError("The range must be positive and at most 366 days.")
    return await usage.summary(start=start, end=end, project_id=project_id)


@router.get("/audit-logs", response_model=Page[AuditLogRead])
async def audit_logs(usage: Usage, page: Annotated[PageParams, Depends()]) -> Page[AuditLogRead]:
    items, total = await usage.audit_log(limit=page.limit, offset=page.offset)
    return Page(
        items=[AuditLogRead.model_validate(i) for i in items],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )
