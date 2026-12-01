"""Serverless (Vercel) replacements for the worker and the polling bot: the Telegram webhook,
the investigation run endpoint the API calls on itself, and the daily maintenance cron."""

from __future__ import annotations

import hmac
from typing import Any
from uuid import UUID

from aiogram.types import Update
from fastapi import APIRouter, Depends, Request

from app.api.deps import RuntimeDep
from app.core.errors import AuthenticationRequiredError, NotFoundError
from app.investigations.runner import (
    InvestigationRunner,
    NullProgress,
    ProgressSink,
    fail_stale_investigations,
)
from app.telegram.bot import COMMANDS
from app.telegram.progress import TelegramProgress

_UPDATE_SEEN_KEY = "logmind:telegram:update:{id}"
_UPDATE_SEEN_TTL_SECONDS = 24 * 3600


def _matches(supplied: str | None, expected: str) -> bool:
    return hmac.compare_digest((supplied or "").encode(), expected.encode())


def require_internal(request: Request, runtime: RuntimeDep) -> None:
    expected = f"Bearer {runtime.settings.internal_secret}"
    if not _matches(request.headers.get("authorization"), expected):
        raise AuthenticationRequiredError("Authentication required.")


router = APIRouter(include_in_schema=False)
internal = APIRouter(prefix="/internal", dependencies=[Depends(require_internal)])


@internal.post("/investigations/{investigation_id}/run")
async def run_investigation(
    investigation_id: UUID, request: Request, runtime: RuntimeDep
) -> dict[str, str | None]:
    # The cron runs once a day on the Hobby plan, so killed runs are also reaped here; they
    # would otherwise keep counting against the organization's concurrency limit.
    await fail_stale_investigations(runtime)
    bot = request.app.state.bot
    progress: ProgressSink = TelegramProgress(bot) if bot is not None else NullProgress()
    status = await InvestigationRunner(runtime, progress=progress).run(investigation_id)
    return {"status": status.value if status else None}


@internal.get("/cron")
async def cron(request: Request, runtime: RuntimeDep) -> dict[str, Any]:
    """Reap stale investigations and (re)register the Telegram webhook. Idempotent: call it
    once by hand after the first deployment."""
    reaped = await fail_stale_investigations(runtime)
    bot = request.app.state.bot
    if bot is not None:
        await bot.set_webhook(
            f"{runtime.settings.base_url}/telegram/webhook",
            secret_token=runtime.settings.telegram_webhook_secret,
            allowed_updates=["message", "callback_query"],
        )
        await bot.set_my_commands(COMMANDS)
    return {"reaped": reaped, "telegram_webhook": bot is not None}


@router.post("/telegram/webhook")
async def telegram_webhook(request: Request, runtime: RuntimeDep) -> dict[str, bool]:
    bot = request.app.state.bot
    if bot is None:
        raise NotFoundError("Telegram is not configured.")
    if not _matches(
        request.headers.get("x-telegram-bot-api-secret-token"),
        runtime.settings.telegram_webhook_secret,
    ):
        raise AuthenticationRequiredError("Authentication required.")
    update = Update.model_validate(await request.json(), context={"bot": bot})
    # The update is handled inside this request (a chat turn can take minutes). Telegram
    # re-sends an update when the call outlasts its timeout; never handle one twice.
    seen_key = _UPDATE_SEEN_KEY.format(id=update.update_id)
    if await runtime.redis.set(seen_key, "1", nx=True, ex=_UPDATE_SEEN_TTL_SECONDS):
        await request.app.state.dispatcher.feed_update(bot, update)
    return {"ok": True}


router.include_router(internal)
