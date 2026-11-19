"""Fixed-window rate limiting backed by Redis (shared by every API and bot replica)."""

from __future__ import annotations

import time
from collections.abc import Callable

from redis.asyncio import Redis

from app.core.errors import RateLimitedError


class RateLimiter:
    def __init__(self, redis: Redis, *, clock: Callable[[], float] = time.time) -> None:
        self._redis = redis
        self._clock = clock

    async def hit(self, key: str, *, limit: int, window_seconds: int) -> None:
        """Count one event for `key`; raise RateLimitedError once `limit` is exceeded."""
        now = self._clock()
        window = int(now // window_seconds)
        redis_key = f"logmind:ratelimit:{key}:{window}"
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.incr(redis_key)
            pipe.expire(redis_key, window_seconds + 1)
            count, _ = await pipe.execute()
        if int(count) > limit:
            retry_after = max(1, int(window_seconds - (now % window_seconds)))
            raise RateLimitedError(
                "Too many requests. Please slow down.", retry_after_seconds=retry_after
            )
