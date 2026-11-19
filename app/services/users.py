"""Authentication, user management and Telegram account linking."""

from __future__ import annotations

import hashlib
import re
import secrets
from datetime import UTC, datetime, timedelta
from uuid import UUID

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import (
    AuthenticationRequiredError,
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    ValidationFailedError,
)
from app.core.security import (
    AccessToken,
    create_access_token,
    hash_password,
    password_needs_rehash,
    verify_password,
)
from app.models import Organization, TelegramAccount, User
from app.models.enums import ActorType, UserRole
from app.repositories.users import UserRepository
from app.schemas.users import UserCreate, UserUpdate
from app.services.actor import Actor
from app.services.audit import AuditService

_LINK_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O/1/I ambiguity
_LINK_CODE_LENGTH = 10
_LINK_CODE_PATTERN = re.compile(rf"^[{_LINK_CODE_ALPHABET}]{{{_LINK_CODE_LENGTH}}}$")


class AuthService:
    def __init__(self, session: AsyncSession, settings: Settings) -> None:
        self._session = session
        self._settings = settings
        self._users = UserRepository(session)
        self._audit = AuditService(session)

    async def login(self, email: str, password: str, *, ip_address: str | None) -> AccessToken:
        user = await self._users.get_by_email(email)
        valid = verify_password(password, user.password_hash if user else None)
        if not user or not valid or not user.is_active:
            self._audit.record(
                "auth.login_failed",
                organization_id=user.organization_id if user else None,
                details={"email": email},
                ip_address=ip_address,
            )
            raise AuthenticationRequiredError("Invalid email or password.")
        if user.password_hash and password_needs_rehash(user.password_hash):
            user.password_hash = hash_password(password)
        user.last_login_at = datetime.now(UTC)
        self._audit.record(
            "auth.login",
            actor=Actor.from_user(user, ip_address=ip_address),
            resource_type="user",
            resource_id=user.id,
        )
        return create_access_token(
            user_id=user.id,
            organization_id=user.organization_id,
            secret=self._settings.jwt_secret_key.get_secret_value(),
            ttl=timedelta(minutes=self._settings.jwt_access_token_ttl_minutes),
        )

    async def resolve_token_user(self, user_id: UUID, organization_id: UUID) -> User:
        user = await self._users.get(organization_id, user_id)
        if user is None or not user.is_active:
            raise AuthenticationRequiredError("The account is inactive or no longer exists.")
        return user


class UserService:
    def __init__(self, session: AsyncSession, actor: Actor) -> None:
        self._session = session
        self._actor = actor
        self._users = UserRepository(session)
        self._audit = AuditService(session)

    async def list(self, *, limit: int, offset: int) -> tuple[list[User], int]:
        self._actor.require_manage()
        return await self._users.list(self._actor.organization_id, limit=limit, offset=offset)

    async def get(self, user_id: UUID) -> User:
        if user_id != self._actor.user_id:
            self._actor.require_manage()
        user = await self._users.get(self._actor.organization_id, user_id)
        if user is None:
            raise NotFoundError("User not found.")
        return user

    async def create(self, data: UserCreate) -> User:
        self._actor.require_manage()
        if data.role is UserRole.OWNER and self._actor.role is not UserRole.OWNER:
            raise PermissionDeniedError("Only owners can create other owners.")
        if await self._users.get_by_email(data.email):
            raise ConflictError("A user with this email already exists.")
        user = User(
            organization_id=self._actor.organization_id,
            email=data.email.lower(),
            display_name=data.display_name,
            role=data.role,
            password_hash=hash_password(data.password),
            is_active=True,
        )
        self._users.add(user)
        await self._session.flush()
        self._audit.record(
            "user.created",
            actor=self._actor,
            resource_type="user",
            resource_id=user.id,
            details={"role": user.role.value},
        )
        return user

    async def update(self, user_id: UUID, data: UserUpdate) -> User:
        self._actor.require_manage()
        user = await self.get(user_id)
        if user.id == self._actor.user_id and (data.role is not None or data.is_active is False):
            raise ValidationFailedError("You cannot change your own role or deactivate yourself.")
        if UserRole.OWNER in (user.role, data.role) and self._actor.role is not UserRole.OWNER:
            raise PermissionDeniedError("Only owners can change owner accounts.")
        changes = data.model_dump(exclude_unset=True)
        for field, value in changes.items():
            setattr(user, field, value)
        self._audit.record(
            "user.updated",
            actor=self._actor,
            resource_type="user",
            resource_id=user.id,
            details={k: str(v) for k, v in changes.items()},
        )
        return user


def _hash_code(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


class TelegramLinkService:
    """One-time codes that bind a Telegram identity to a LogMind user.

    Only the SHA-256 of a code is stored (in Redis, with a TTL), so a Redis dump does not
    reveal usable codes.
    """

    def __init__(self, session: AsyncSession, redis: Redis, settings: Settings) -> None:
        self._session = session
        self._redis = redis
        self._settings = settings
        self._users = UserRepository(session)
        self._audit = AuditService(session)

    async def create_code(self, actor: Actor, user_id: UUID) -> tuple[str, datetime]:
        if user_id != actor.user_id:
            actor.require_manage()
        user = await self._users.get(actor.organization_id, user_id)
        if user is None or not user.is_active:
            raise NotFoundError("User not found.")
        code = "".join(secrets.choice(_LINK_CODE_ALPHABET) for _ in range(_LINK_CODE_LENGTH))
        ttl = self._settings.telegram_link_code_ttl_seconds
        await self._redis.set(f"logmind:tglink:{_hash_code(code)}", str(user.id), ex=ttl)
        self._audit.record(
            "telegram.link_code_created", actor=actor, resource_type="user", resource_id=user.id
        )
        return code, datetime.now(UTC) + timedelta(seconds=ttl)

    async def consume_code(
        self, code: str, *, telegram_user_id: int, chat_id: int, username: str | None
    ) -> User:
        normalized = code.strip().upper()
        if not _LINK_CODE_PATTERN.fullmatch(normalized):
            raise ValidationFailedError("This link code is invalid or has expired.")
        user_id = await self._redis.getdel(f"logmind:tglink:{_hash_code(normalized)}")
        if not user_id:
            self._audit.record(
                "telegram.link_failed",
                telegram_user_id=telegram_user_id,
                details={"reason": "bad_code"},
            )
            raise ValidationFailedError("This link code is invalid or has expired.")
        user = await self._users.get_by_id(UUID(user_id))
        if user is None or not user.is_active:
            raise ValidationFailedError("This link code is invalid or has expired.")

        existing = await self._users.get_telegram_account(telegram_user_id)
        if existing is not None and existing.user_id != user.id:
            raise ConflictError("This Telegram account is already linked to another user.")
        account = user.telegram_account or existing
        if account is None:
            account = TelegramAccount(
                user_id=user.id, telegram_user_id=telegram_user_id, chat_id=chat_id
            )
            self._users.add(account)
        account.telegram_user_id = telegram_user_id
        account.chat_id = chat_id
        account.username = username
        account.last_seen_at = datetime.now(UTC)
        self._audit.record(
            "telegram.linked",
            actor=Actor.from_user(
                user, actor_type=ActorType.TELEGRAM, telegram_user_id=telegram_user_id
            ),
            resource_type="user",
            resource_id=user.id,
        )
        return user

    async def resolve(self, telegram_user_id: int) -> tuple[Actor, TelegramAccount] | None:
        account = await self._users.get_telegram_account(telegram_user_id)
        if account is None or not account.user.is_active:
            return None
        account.last_seen_at = datetime.now(UTC)
        actor = Actor.from_user(
            account.user, actor_type=ActorType.TELEGRAM, telegram_user_id=telegram_user_id
        )
        return actor, account


async def bootstrap_owner(
    session: AsyncSession,
    *,
    organization_name: str,
    organization_slug: str,
    email: str,
    display_name: str,
    password: str,
) -> User:
    """Create the first organization and its owner (used by the CLI)."""
    users = UserRepository(session)
    if await users.get_organization_by_slug(organization_slug):
        raise ConflictError(f"Organization '{organization_slug}' already exists.")
    if await users.get_by_email(email):
        raise ConflictError("A user with this email already exists.")
    organization = Organization(name=organization_name, slug=organization_slug)
    users.add(organization)
    await session.flush()
    owner = User(
        organization_id=organization.id,
        email=email.lower(),
        display_name=display_name,
        role=UserRole.OWNER,
        password_hash=hash_password(password),
    )
    users.add(owner)
    await session.flush()
    AuditService(session).record(
        "organization.bootstrapped",
        organization_id=organization.id,
        resource_type="organization",
        resource_id=organization.id,
    )
    return owner
