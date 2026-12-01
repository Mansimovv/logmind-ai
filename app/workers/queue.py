"""Enqueueing investigations: the arq job queue (Redis), or an HTTP self-call on Vercel."""

from __future__ import annotations

import contextlib
from uuid import UUID

import httpx2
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


class HttpInvestigationQueue:
    """Serverless stand-in for the worker: every investigation runs in its own request to this
    deployment (`POST /internal/investigations/{id}/run`)."""

    def __init__(self, settings: Settings, *, transport: httpx2.AsyncBaseTransport | None = None):
        self._client = httpx2.AsyncClient(
            base_url=settings.base_url,
            headers={"Authorization": f"Bearer {settings.internal_secret}"},
            timeout=httpx2.Timeout(10, read=2),
            transport=transport,
            trust_env=False,
        )

    async def enqueue(self, investigation_id: UUID) -> None:
        # The run outlives this request. A response within the read timeout is an early
        # rejection; no response means the run was accepted and is in progress.
        with contextlib.suppress(httpx2.ReadTimeout):
            response = await self._client.post(f"/internal/investigations/{investigation_id}/run")
            response.raise_for_status()

    async def close(self) -> None:
        await self._client.aclose()
