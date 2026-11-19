"""Enqueueing investigations onto the arq job queue (Redis)."""

from __future__ import annotations

from uuid import UUID

from arq.connections import ArqRedis, RedisSettings, create_pool

from app.core.config import Settings

RUN_INVESTIGATION = "run_investigation"


def redis_settings(settings: Settings) -> RedisSettings:
    return RedisSettings.from_dsn(settings.redis_url)


class ArqInvestigationQueue:
    def __init__(self, pool: ArqRedis) -> None:
        self._pool = pool

    @classmethod
    async def connect(cls, settings: Settings) -> ArqInvestigationQueue:
        return cls(await create_pool(redis_settings(settings)))

    async def enqueue(self, investigation_id: UUID) -> None:
        # The job id makes enqueueing idempotent: a duplicate request cannot start a second run.
        await self._pool.enqueue_job(
            RUN_INVESTIGATION, str(investigation_id), _job_id=f"investigation:{investigation_id}"
        )

    async def close(self) -> None:
        await self._pool.aclose()
