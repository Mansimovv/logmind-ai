from __future__ import annotations

from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models import Organization, TelegramAccount, User


class UserRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, organization_id: UUID, user_id: UUID) -> User | None:
        result = await self._session.execute(
            select(User)
            .where(User.id == user_id, User.organization_id == organization_id)
            .options(selectinload(User.telegram_account))
        )
        return result.scalar_one_or_none()

    async def get_by_id(self, user_id: UUID) -> User | None:
        result = await self._session.execute(
            select(User).where(User.id == user_id).options(selectinload(User.telegram_account))
        )
        return result.scalar_one_or_none()

    async def get_by_email(self, email: str) -> User | None:
        result = await self._session.execute(
            select(User).where(func.lower(User.email) == email.lower())
        )
        return result.scalar_one_or_none()

    async def list(
        self, organization_id: UUID, *, limit: int, offset: int
    ) -> tuple[list[User], int]:
        total = await self._session.scalar(
            select(func.count()).select_from(User).where(User.organization_id == organization_id)
        )
        result = await self._session.execute(
            select(User)
            .where(User.organization_id == organization_id)
            .options(selectinload(User.telegram_account))
            .order_by(User.created_at)
            .limit(limit)
            .offset(offset)
        )
        return list(result.scalars()), int(total or 0)

    async def get_telegram_account(self, telegram_user_id: int) -> TelegramAccount | None:
        result = await self._session.execute(
            select(TelegramAccount)
            .where(TelegramAccount.telegram_user_id == telegram_user_id)
            .options(selectinload(TelegramAccount.user))
        )
        return result.scalar_one_or_none()

    async def get_organization_by_slug(self, slug: str) -> Organization | None:
        result = await self._session.execute(select(Organization).where(Organization.slug == slug))
        return result.scalar_one_or_none()

    def add(self, entity: object) -> None:
        self._session.add(entity)
