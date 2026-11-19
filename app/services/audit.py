from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.redaction import default_redactor
from app.models import AuditLog
from app.models.enums import ActorType
from app.repositories.usage import AuditRepository
from app.services.actor import Actor


class AuditService:
    """Writes audit entries inside the caller's transaction, so an audited action and its
    audit record commit (or roll back) together."""

    def __init__(self, session: AsyncSession) -> None:
        self._repo = AuditRepository(session)

    def record(
        self,
        action: str,
        *,
        actor: Actor | None = None,
        organization_id: UUID | None = None,
        resource_type: str | None = None,
        resource_id: UUID | str | None = None,
        details: dict[str, Any] | None = None,
        telegram_user_id: int | None = None,
        ip_address: str | None = None,
    ) -> None:
        self._repo.add(
            AuditLog(
                organization_id=organization_id or (actor.organization_id if actor else None),
                actor_type=actor.actor_type if actor else ActorType.SYSTEM,
                actor_user_id=actor.user_id if actor else None,
                actor_telegram_id=telegram_user_id or (actor.telegram_user_id if actor else None),
                action=action,
                resource_type=resource_type,
                resource_id=str(resource_id) if resource_id is not None else None,
                ip_address=ip_address or (actor.ip_address if actor else None),
                details=default_redactor.redact_mapping(details or {}),
            )
        )
