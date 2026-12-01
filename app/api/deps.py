"""FastAPI dependencies: runtime access, per-request DB session, authentication and services."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends, Request
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AuthenticationRequiredError
from app.core.runtime import Runtime
from app.core.security import InvalidTokenError, decode_access_token
from app.integrations.factory import ConnectionClientFactory
from app.services.actor import Actor
from app.services.ai_config import AIConfigService
from app.services.connections import ConnectionService
from app.services.investigations import InvestigationQueue, InvestigationService
from app.services.projects import ProjectService
from app.services.usage import UsageService
from app.services.users import AuthService, TelegramLinkService, UserService

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/auth/token", auto_error=False)


def get_runtime(request: Request) -> Runtime:
    runtime: Runtime = request.app.state.runtime
    return runtime


def get_queue(request: Request) -> InvestigationQueue:
    queue: InvestigationQueue = request.app.state.queue
    return queue


RuntimeDep = Annotated[Runtime, Depends(get_runtime)]


async def get_session(runtime: RuntimeDep) -> AsyncIterator[AsyncSession]:
    """One session per request. Routes commit explicitly after a successful write, so a
    response is never sent for a change that failed to commit."""
    async with runtime.session_factory() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise


SessionDep = Annotated[AsyncSession, Depends(get_session)]


def client_ip(request: Request) -> str | None:
    if request.app.state.runtime.settings.vercel:
        # Vercel overwrites this header, so the client cannot spoof it.
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            return forwarded.split(",")[0].strip()
    return request.client.host if request.client else None


async def get_actor(
    request: Request,
    runtime: RuntimeDep,
    session: SessionDep,
    token: Annotated[str | None, Depends(oauth2_scheme)],
) -> Actor:
    if not token:
        raise AuthenticationRequiredError("Authentication required.")
    try:
        claims = decode_access_token(
            token, secret=runtime.settings.jwt_secret_key.get_secret_value()
        )
    except InvalidTokenError as exc:
        raise AuthenticationRequiredError("Invalid or expired access token.") from exc
    user = await AuthService(session, runtime.settings).resolve_token_user(
        claims.user_id, claims.organization_id
    )
    await runtime.rate_limiter.hit(
        f"api:user:{user.id}", limit=runtime.settings.rate_limit_api_per_minute, window_seconds=60
    )
    return Actor.from_user(user, ip_address=client_ip(request))


ActorDep = Annotated[Actor, Depends(get_actor)]


def project_service(session: SessionDep, actor: ActorDep) -> ProjectService:
    return ProjectService(session, actor)


def user_service(session: SessionDep, actor: ActorDep) -> UserService:
    return UserService(session, actor)


def telegram_link_service(session: SessionDep, runtime: RuntimeDep) -> TelegramLinkService:
    return TelegramLinkService(session, runtime.redis, runtime.settings)


def connection_service(
    request: Request, session: SessionDep, actor: ActorDep, runtime: RuntimeDep
) -> ConnectionService:
    clients: ConnectionClientFactory = getattr(
        request.app.state, "client_factory", None
    ) or ConnectionClientFactory(runtime.settings, runtime.outbound_policy, runtime.secret_box)
    return ConnectionService(
        session,
        actor,
        settings=runtime.settings,
        secret_box=runtime.secret_box,
        policy=runtime.outbound_policy,
        clients=clients,
    )


def investigation_service(
    session: SessionDep,
    actor: ActorDep,
    runtime: RuntimeDep,
    queue: Annotated[InvestigationQueue, Depends(get_queue)],
) -> InvestigationService:
    return InvestigationService(
        session,
        actor,
        settings=runtime.settings,
        redis=runtime.redis,
        rate_limiter=runtime.rate_limiter,
        queue=queue,
    )


def ai_config_service(session: SessionDep, actor: ActorDep, runtime: RuntimeDep) -> AIConfigService:
    return AIConfigService(session, actor, runtime.settings)


def usage_service(session: SessionDep, actor: ActorDep) -> UsageService:
    return UsageService(session, actor)
