"""arq worker: runs investigations and reaps ones orphaned by crashes.

Start with `arq app.workers.main.WorkerSettings`.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from arq import cron, func

from app.core.config import get_settings
from app.core.logging import configure_logging
from app.core.runtime import Runtime
from app.investigations.runner import InvestigationRunner, NullProgress, ProgressSink
from app.repositories.investigations import InvestigationRepository
from app.telegram.bot import create_bot
from app.telegram.progress import TelegramProgress
from app.workers.queue import RUN_INVESTIGATION, redis_settings

logger = logging.getLogger(__name__)
_STALE_GRACE = timedelta(minutes=10)
_settings = get_settings()


async def startup(ctx: dict[str, Any]) -> None:
    configure_logging(
        level=_settings.log_level,
        json_output=_settings.log_json,
        redact_emails=_settings.redact_emails,
    )
    ctx["runtime"] = Runtime.create(_settings)
    ctx["bot"] = None
    if _settings.telegram_bot_token is not None:
        ctx["bot"] = create_bot(_settings)


async def shutdown(ctx: dict[str, Any]) -> None:
    if ctx.get("bot") is not None:
        await ctx["bot"].session.close()
    await ctx["runtime"].close()


async def run_investigation(ctx: dict[str, Any], investigation_id: str) -> str | None:
    progress: ProgressSink = NullProgress()
    if ctx.get("bot") is not None:
        progress = TelegramProgress(ctx["bot"])
    status = await InvestigationRunner(ctx["runtime"], progress=progress).run(
        UUID(investigation_id)
    )
    return status.value if status else None


async def reap_stale_investigations(ctx: dict[str, Any]) -> int:
    runtime: Runtime = ctx["runtime"]
    now = datetime.now(UTC)
    cutoff = now - timedelta(seconds=_settings.investigation_max_duration_seconds) - _STALE_GRACE
    async with runtime.session_factory() as session:
        count = await InvestigationRepository(session).fail_stale(started_before=cutoff, now=now)
        await session.commit()
    if count:
        logger.warning("marked %d stale investigations as failed", count)
    return count


class WorkerSettings:
    functions = [
        func(
            run_investigation,
            name=RUN_INVESTIGATION,
            timeout=_settings.investigation_max_duration_seconds + 180,
            max_tries=1,  # a crashed run is reaped, never silently re-run
        )
    ]
    cron_jobs = [cron(reap_stale_investigations, minute=set(range(0, 60, 5)), run_at_startup=True)]
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = redis_settings(_settings)
    max_jobs = _settings.worker_max_jobs
    health_check_interval = 30
