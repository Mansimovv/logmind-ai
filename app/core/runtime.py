"""Process-wide resources shared by the API, the Telegram bot and the worker."""

from __future__ import annotations

from dataclasses import dataclass

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.crypto import SecretBox
from app.core.database import create_engine, create_session_factory
from app.core.rate_limit import RateLimiter
from app.core.redaction import Redactor
from app.core.redis import create_redis
from app.integrations.url_safety import OutboundPolicy


@dataclass
class Runtime:
    settings: Settings
    engine: AsyncEngine
    session_factory: async_sessionmaker[AsyncSession]
    redis: Redis
    secret_box: SecretBox
    rate_limiter: RateLimiter
    outbound_policy: OutboundPolicy
    redactor: Redactor

    @classmethod
    def create(cls, settings: Settings, *, redis: Redis | None = None) -> Runtime:
        engine = create_engine(settings)
        redis = redis or create_redis(settings)
        return cls(
            settings=settings,
            engine=engine,
            session_factory=create_session_factory(engine),
            redis=redis,
            secret_box=SecretBox.from_spec(settings.credentials_encryption_keys.get_secret_value()),
            rate_limiter=RateLimiter(redis),
            outbound_policy=OutboundPolicy.from_settings(settings),
            redactor=Redactor(redact_emails=settings.redact_emails),
        )

    async def close(self) -> None:
        await self.redis.aclose()
        await self.engine.dispose()
