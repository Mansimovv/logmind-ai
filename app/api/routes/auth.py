from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, status
from fastapi.security import OAuth2PasswordRequestForm

from app.api.deps import (
    ActorDep,
    RuntimeDep,
    SessionDep,
    client_ip,
    telegram_link_service,
    user_service,
)
from app.core.errors import AuthenticationRequiredError
from app.models import User
from app.schemas.common import Page, PageParams
from app.schemas.users import TelegramLinkCode, TokenResponse, UserCreate, UserRead, UserUpdate
from app.services.users import AuthService, TelegramLinkService, UserService

router = APIRouter(tags=["auth & users"])


def user_to_read(user: User) -> UserRead:
    read = UserRead.model_validate(user)
    return read.model_copy(update={"telegram_linked": user.telegram_account is not None})


@router.post(
    "/auth/token",
    response_model=TokenResponse,
    summary="Exchange email and password for an access token",
)
async def login(
    request: Request,
    form: Annotated[OAuth2PasswordRequestForm, Depends()],
    runtime: RuntimeDep,
    session: SessionDep,
) -> TokenResponse:
    ip = client_ip(request) or "unknown"
    await runtime.rate_limiter.hit(
        f"login:{ip}", limit=runtime.settings.rate_limit_login_per_minute, window_seconds=60
    )
    try:
        token = await AuthService(session, runtime.settings).login(
            form.username, form.password, ip_address=ip
        )
    except AuthenticationRequiredError:
        await session.commit()  # keep the failed-login audit entry
        raise
    await session.commit()
    return TokenResponse(access_token=token.token, expires_at=token.expires_at)


@router.get("/auth/me", response_model=UserRead)
async def me(actor: ActorDep, users: Annotated[UserService, Depends(user_service)]) -> UserRead:
    return user_to_read(await users.get(actor.user_id))


@router.get("/users", response_model=Page[UserRead])
async def list_users(
    users: Annotated[UserService, Depends(user_service)], page: Annotated[PageParams, Depends()]
) -> Page[UserRead]:
    items, total = await users.list(limit=page.limit, offset=page.offset)
    return Page(
        items=[user_to_read(u) for u in items], total=total, limit=page.limit, offset=page.offset
    )


@router.post("/users", response_model=UserRead, status_code=status.HTTP_201_CREATED)
async def create_user(
    data: UserCreate, users: Annotated[UserService, Depends(user_service)], session: SessionDep
) -> UserRead:
    user = await users.create(data)
    await session.commit()
    return user_to_read(await users.get(user.id))


@router.patch("/users/{user_id}", response_model=UserRead)
async def update_user(
    user_id: UUID,
    data: UserUpdate,
    users: Annotated[UserService, Depends(user_service)],
    session: SessionDep,
) -> UserRead:
    user = await users.update(user_id, data)
    await session.commit()
    return user_to_read(await users.get(user.id))


@router.post(
    "/users/{user_id}/telegram-link-code",
    response_model=TelegramLinkCode,
    summary="Create a one-time code that links a Telegram account to this user",
)
async def create_telegram_link_code(
    user_id: UUID,
    actor: ActorDep,
    links: Annotated[TelegramLinkService, Depends(telegram_link_service)],
    session: SessionDep,
) -> TelegramLinkCode:
    code, expires_at = await links.create_code(actor, user_id)
    await session.commit()
    return TelegramLinkCode(
        code=code,
        expires_at=expires_at,
        instructions=f"Send /start {code} to the LogMind Telegram bot before the code expires.",
    )
