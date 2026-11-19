"""Starting, listing, reading and cancelling investigations. The investigation itself runs in
the worker (app.investigations.runner); this service only validates and enqueues it."""

from __future__ import annotations

import builtins
from datetime import UTC, datetime, timedelta
from typing import Protocol
from uuid import UUID

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.providers.factory import configured_providers
from app.core.config import Settings
from app.core.errors import (
    NotFoundError,
    RateLimitedError,
    ServiceUnavailableError,
    ValidationFailedError,
)
from app.core.rate_limit import RateLimiter
from app.models import Investigation, InvestigationReport, LogEvidence
from app.models.enums import InvestigationSource, InvestigationStatus
from app.repositories.connections import ConnectionRepository
from app.repositories.investigations import InvestigationRepository
from app.schemas.investigations import InvestigationCreate
from app.services.actor import Actor
from app.services.ai_config import resolve_effective_config
from app.services.audit import AuditService
from app.services.projects import ProjectService

CANCEL_KEY = "logmind:investigation:cancel:{id}"
_CANCEL_TTL_SECONDS = 3600
_HOUR = 3600


class InvestigationQueue(Protocol):
    async def enqueue(self, investigation_id: UUID) -> None: ...


def cancel_key(investigation_id: UUID) -> str:
    return CANCEL_KEY.format(id=investigation_id)


class InvestigationService:
    def __init__(
        self,
        session: AsyncSession,
        actor: Actor,
        *,
        settings: Settings,
        redis: Redis,
        rate_limiter: RateLimiter,
        queue: InvestigationQueue,
    ) -> None:
        self._session = session
        self._actor = actor
        self._settings = settings
        self._redis = redis
        self._rate_limiter = rate_limiter
        self._queue = queue
        self._repo = InvestigationRepository(session)
        self._connections = ConnectionRepository(session)
        self._projects = ProjectService(session, actor)
        self._audit = AuditService(session)

    async def create(
        self,
        project_id: UUID,
        data: InvestigationCreate,
        *,
        source: InvestigationSource,
        telegram_chat_id: int | None = None,
        telegram_message_id: int | None = None,
    ) -> Investigation:
        """Validate, persist and enqueue. Commits before enqueueing so the worker never picks
        up an investigation that is not yet visible in the database."""
        self._actor.require_investigate()
        project = await self._projects.get(project_id)
        if not await self._connections.list_loki(project.id):
            raise ValidationFailedError(
                "This project has no Loki connection yet. Add one (or discover Grafana"
                " datasources) first."
            )
        config = await resolve_effective_config(
            self._session,
            self._settings,
            organization_id=self._actor.organization_id,
            project_id=project.id,
        )
        if config.provider not in configured_providers(self._settings):
            raise ServiceUnavailableError(
                f"The {config.provider.value} AI provider is not configured on this server."
            )

        now = datetime.now(UTC)
        start = data.time_range_start or now - timedelta(
            minutes=self._settings.investigation_default_lookback_minutes
        )
        end = min(data.time_range_end or now, now)
        if start >= end:
            raise ValidationFailedError(
                "The time range must end after it starts and not lie in the future."
            )
        if end - start > timedelta(hours=self._settings.loki_max_query_range_hours):
            raise ValidationFailedError(
                f"The time range may span at most {self._settings.loki_max_query_range_hours}"
                " hours."
            )
        if start < now - timedelta(days=self._settings.loki_max_lookback_days):
            raise ValidationFailedError(
                f"The time range may start at most {self._settings.loki_max_lookback_days}"
                " days ago."
            )

        await self._rate_limiter.hit(
            f"investigations:user:{self._actor.user_id}",
            limit=self._settings.rate_limit_investigations_per_hour,
            window_seconds=_HOUR,
        )
        if (
            await self._repo.count_active(self._actor.organization_id)
            >= self._settings.investigation_max_concurrent_per_org
        ):
            raise RateLimitedError(
                (
                    "Too many investigations are already running for your organization; try again"
                    " shortly."
                ),
                retry_after_seconds=30,
            )

        investigation = Investigation(
            organization_id=self._actor.organization_id,
            project_id=project.id,
            created_by_user_id=self._actor.user_id,
            source=source,
            question=data.question.strip(),
            status=InvestigationStatus.QUEUED,
            time_range_start=start,
            time_range_end=end,
            telegram_chat_id=telegram_chat_id,
            telegram_message_id=telegram_message_id,
            ai_provider=config.provider.value,
            ai_model=config.model,
        )
        self._repo.add(investigation)
        await self._session.flush()
        self._audit.record(
            "investigation.created",
            actor=self._actor,
            resource_type="investigation",
            resource_id=investigation.id,
            details={"project_id": str(project.id), "source": source.value, "model": config.model},
        )
        await self._session.commit()
        try:
            await self._queue.enqueue(investigation.id)
        except Exception as exc:
            investigation.status = InvestigationStatus.FAILED
            investigation.stop_reason = "enqueue_failed"
            investigation.error_message = "The job queue is unavailable."
            investigation.finished_at = datetime.now(UTC)
            await self._session.commit()
            raise ServiceUnavailableError(
                "The job queue is unavailable; try again shortly."
            ) from exc
        return investigation

    async def list(
        self, project_id: UUID, *, limit: int, offset: int
    ) -> tuple[list[Investigation], int]:
        project = await self._projects.get(project_id)
        return await self._repo.list_for_project(
            self._actor.organization_id, project.id, limit=limit, offset=offset
        )

    async def list_recent_for_user(self, *, limit: int) -> builtins.list[Investigation]:
        return await self._repo.list_recent_for_user(
            self._actor.organization_id, self._actor.user_id, limit=limit
        )

    async def get(self, investigation_id: UUID, *, with_steps: bool = False) -> Investigation:
        investigation = await self._repo.get(
            self._actor.organization_id, investigation_id, with_steps=with_steps
        )
        if investigation is None:
            raise NotFoundError("Investigation not found.")
        return investigation

    async def get_report(
        self, investigation_id: UUID
    ) -> tuple[InvestigationReport, builtins.list[LogEvidence]]:
        investigation = await self.get(investigation_id)
        report = await self._repo.get_report(investigation.id)
        if report is None:
            raise NotFoundError("This investigation has no report yet.")
        return report, await self._repo.list_evidence(investigation.id)

    async def cancel(self, investigation_id: UUID) -> Investigation:
        self._actor.require_investigate()
        investigation = await self.get(investigation_id)
        if not investigation.status.is_active:
            raise ValidationFailedError(
                f"The investigation is already {investigation.status.value}."
            )
        if investigation.status is InvestigationStatus.QUEUED:
            investigation.status = InvestigationStatus.CANCELLED
            investigation.stop_reason = "cancelled"
            investigation.finished_at = datetime.now(UTC)
        # Running investigations stop at their next loop iteration; a queued job that starts
        # in the meantime sees the flag too.
        await self._redis.set(cancel_key(investigation.id), "1", ex=_CANCEL_TTL_SECONDS)
        self._audit.record(
            "investigation.cancelled",
            actor=self._actor,
            resource_type="investigation",
            resource_id=investigation.id,
        )
        return investigation
