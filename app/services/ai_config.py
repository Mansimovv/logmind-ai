"""AI provider/model configuration per organization and per project.

Resolution order: project override, then organization default, then environment defaults.
API keys are never stored here; they come from the server environment only.
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.providers.factory import configured_providers
from app.core.config import Settings
from app.core.errors import NotFoundError, ValidationFailedError
from app.models import AIProviderConfig
from app.repositories.usage import AIConfigRepository
from app.schemas.ai import AIConfigUpsert, EffectiveAIConfig
from app.services.actor import Actor
from app.services.audit import AuditService
from app.services.projects import ProjectService


async def resolve_effective_config(
    session: AsyncSession, settings: Settings, *, organization_id: UUID, project_id: UUID | None
) -> EffectiveAIConfig:
    repo = AIConfigRepository(session)
    config = await repo.get_for_project(organization_id, project_id) if project_id else None
    source: str = "project"
    if config is None:
        config = await repo.get_for_org(organization_id)
        source = "organization"
    if config is None:
        return EffectiveAIConfig(
            provider=settings.ai_provider,
            model=settings.resolved_ai_model,
            reasoning_effort=settings.ai_reasoning_effort,
            max_tool_calls=settings.investigation_max_tool_calls,
            max_duration_seconds=settings.investigation_max_duration_seconds,
            max_total_tokens=settings.investigation_max_total_tokens,
            source="environment",
        )
    # Stored budgets may only tighten the server-wide limits, never exceed them.
    return EffectiveAIConfig(
        provider=config.provider,
        model=config.model,
        reasoning_effort=config.reasoning_effort,
        max_tool_calls=min(
            config.max_tool_calls or settings.investigation_max_tool_calls,
            settings.investigation_max_tool_calls,
        ),
        max_duration_seconds=min(
            config.max_duration_seconds or settings.investigation_max_duration_seconds,
            settings.investigation_max_duration_seconds,
        ),
        max_total_tokens=min(
            config.max_total_tokens or settings.investigation_max_total_tokens,
            settings.investigation_max_total_tokens,
        ),
        source=source,
    )


class AIConfigService:
    def __init__(self, session: AsyncSession, actor: Actor, settings: Settings) -> None:
        self._session = session
        self._actor = actor
        self._settings = settings
        self._repo = AIConfigRepository(session)
        self._projects = ProjectService(session, actor)
        self._audit = AuditService(session)

    async def get(self, project_id: UUID | None) -> AIProviderConfig | None:
        if project_id is None:
            return await self._repo.get_for_org(self._actor.organization_id)
        project = await self._projects.get(project_id)
        return await self._repo.get_for_project(self._actor.organization_id, project.id)

    async def effective(self, project_id: UUID) -> EffectiveAIConfig:
        project = await self._projects.get(project_id)
        return await resolve_effective_config(
            self._session,
            self._settings,
            organization_id=self._actor.organization_id,
            project_id=project.id,
        )

    async def upsert(self, project_id: UUID | None, data: AIConfigUpsert) -> AIProviderConfig:
        self._actor.require_manage()
        if data.provider not in configured_providers(self._settings):
            raise ValidationFailedError(
                f"The {data.provider.value} provider has no API key configured on the server."
            )
        config = await self.get(project_id)
        if config is None:
            config = AIProviderConfig(
                organization_id=self._actor.organization_id, project_id=project_id
            )
            self._repo.add(config)
        config.provider = data.provider
        config.model = data.model
        config.reasoning_effort = data.reasoning_effort
        config.max_tool_calls = data.max_tool_calls
        config.max_duration_seconds = data.max_duration_seconds
        config.max_total_tokens = data.max_total_tokens
        await self._session.flush()
        self._audit.record(
            "ai_config.updated",
            actor=self._actor,
            resource_type="ai_config",
            resource_id=config.id,
            details={
                "project_id": str(project_id) if project_id else None,
                **data.model_dump(mode="json"),
            },
        )
        return config

    async def delete(self, project_id: UUID | None) -> None:
        self._actor.require_manage()
        config = await self.get(project_id)
        if config is None:
            raise NotFoundError("No AI configuration is stored at this level.")
        await self._repo.delete(config)
        self._audit.record(
            "ai_config.deleted", actor=self._actor, resource_type="ai_config", resource_id=config.id
        )
