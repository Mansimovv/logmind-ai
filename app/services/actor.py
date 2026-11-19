"""The authenticated principal performing an action. Authorization decisions live in services
(not in API routes or bot handlers), so every entry point enforces the same rules."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from app.core.errors import PermissionDeniedError
from app.models import User
from app.models.enums import ActorType, UserRole


@dataclass(frozen=True)
class Actor:
    user_id: UUID
    organization_id: UUID
    role: UserRole
    actor_type: ActorType = ActorType.USER
    telegram_user_id: int | None = None
    ip_address: str | None = None

    @classmethod
    def from_user(
        cls,
        user: User,
        *,
        actor_type: ActorType = ActorType.USER,
        telegram_user_id: int | None = None,
        ip_address: str | None = None,
    ) -> Actor:
        return cls(
            user_id=user.id,
            organization_id=user.organization_id,
            role=user.role,
            actor_type=actor_type,
            telegram_user_id=telegram_user_id,
            ip_address=ip_address,
        )

    def require_manage(self) -> None:
        if not self.role.can_manage:
            raise PermissionDeniedError("This action requires the admin or owner role.")

    def require_investigate(self) -> None:
        if not self.role.can_investigate:
            raise PermissionDeniedError("Viewers cannot start investigations.")
