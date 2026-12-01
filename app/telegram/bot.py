"""aiogram wiring: middleware (session, account resolution, rate limiting), command handlers,
the /connect conversation, and the polling entry point."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import time
from collections.abc import Awaitable, Callable
from html import escape
from typing import Any
from uuid import UUID

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.redis import RedisStorage
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    TelegramObject,
)

from app.ai.providers.base import ImageInput
from app.core.config import Settings, get_settings
from app.core.errors import AppError, RateLimitedError
from app.core.logging import configure_logging
from app.core.runtime import Runtime
from app.models import TelegramAccount
from app.services.actor import Actor
from app.services.investigations import InvestigationQueue
from app.services.users import TelegramLinkService
from app.telegram.formatting import split_message
from app.telegram.service import HELP_TEXT, Reply, TelegramBotService
from app.workers.queue import ArqInvestigationQueue

logger = logging.getLogger(__name__)
router = Router(name="logmind")
_MIN_QUESTION_CHARS = 5
_MIN_STAGE_EDIT_INTERVAL_SECONDS = 3.0
_MAX_IMAGE_BYTES = 5 * 1024 * 1024

COMMANDS = [
    BotCommand(command="projects", description="Choose the active project"),
    BotCommand(command="connections", description="Grafana/Loki connections"),
    BotCommand(command="connect", description="Add a connection (admins)"),
    BotCommand(command="status", description="Connection health and running work"),
    BotCommand(command="errors", description="Quick error scan without AI"),
    BotCommand(command="analyze", description="Full investigation with a report"),
    BotCommand(command="history", description="Recent investigations"),
    BotCommand(command="settings", description="Account and AI settings"),
    BotCommand(command="cancel", description="Cancel the current action"),
    BotCommand(command="help", description="How to use LogMind"),
]


class ConnectFlow(StatesGroup):
    kind = State()
    url = State()
    token = State()


def keyboard(reply: Reply) -> InlineKeyboardMarkup | None:
    if not reply.buttons:
        return None
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=label, callback_data=data) for label, data in row]
            for row in reply.buttons
        ]
    )


async def answer(message: Message, reply: Reply) -> Message:
    return await message.answer(reply.text, reply_markup=keyboard(reply))


class ContextMiddleware(BaseMiddleware):
    """Per update: rate limit, open a DB session, resolve the linked account, commit."""

    def __init__(self, runtime: Runtime, queue: InvestigationQueue) -> None:
        self._runtime = runtime
        self._queue = queue

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = data.get("event_from_user")
        if user is None:
            return None
        try:
            await self._runtime.rate_limiter.hit(
                f"telegram:{user.id}",
                limit=self._runtime.settings.rate_limit_telegram_per_minute,
                window_seconds=60,
            )
        except RateLimitedError:
            if isinstance(event, Message):
                await event.answer("Too many messages; please wait a minute.")
            return None
        async with self._runtime.session_factory() as session:
            resolved = await TelegramLinkService(
                session, self._runtime.redis, self._runtime.settings
            ).resolve(user.id)
            data["svc"] = TelegramBotService(session, self._runtime, self._queue)
            data["actor"], data["account"] = resolved if resolved else (None, None)
            try:
                result = await handler(event, data)
            except AppError as exc:
                await session.rollback()
                text = f"⚠️ {exc.message}"
                if isinstance(event, Message):
                    await event.answer(text, parse_mode=None)
                elif isinstance(event, CallbackQuery) and event.message:
                    await event.message.answer(text, parse_mode=None)
                return None
            except Exception:
                await session.rollback()
                raise
            await session.commit()
            return result


def _linked(
    actor: Actor | None, account: TelegramAccount | None
) -> tuple[Actor, TelegramAccount] | None:
    return (actor, account) if actor is not None and account is not None else None


# --- commands -----------------------------------------------------------------------------------
@router.message(CommandStart())
async def cmd_start(
    message: Message, command: CommandObject, svc: TelegramBotService, actor: Actor | None
) -> None:
    if command.args:
        if message.from_user is None:
            return
        reply = await svc.link(
            command.args,
            telegram_user_id=message.from_user.id,
            chat_id=message.chat.id,
            username=message.from_user.username,
        )
        with contextlib.suppress(TelegramBadRequest):
            await message.delete()  # the link code is single-use, but keep chats clean
        await answer(message, reply)
    elif actor is None:
        await answer(message, svc.unlinked())
    else:
        await message.answer(HELP_TEXT)


@router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    await message.answer(HELP_TEXT)


@router.message(Command("cancel"))
async def cmd_cancel(
    message: Message,
    state: FSMContext,
    svc: TelegramBotService,
    actor: Actor | None,
    account: TelegramAccount | None,
) -> None:
    if await state.get_state() is not None:
        await state.clear()
        await message.answer("Cancelled.")
        return
    if not (linked := _linked(actor, account)):
        await answer(message, svc.unlinked())
        return
    await answer(message, await svc.cancel_latest(linked[0]))


@router.message(Command("projects"))
async def cmd_projects(
    message: Message, svc: TelegramBotService, actor: Actor | None, account: TelegramAccount | None
) -> None:
    if not (linked := _linked(actor, account)):
        await answer(message, svc.unlinked())
        return
    await answer(message, await svc.projects(*linked))


@router.message(Command("connections"))
async def cmd_connections(
    message: Message, svc: TelegramBotService, actor: Actor | None, account: TelegramAccount | None
) -> None:
    if not (linked := _linked(actor, account)):
        await answer(message, svc.unlinked())
        return
    await answer(message, await svc.connections(*linked))


@router.message(Command("status"))
async def cmd_status(
    message: Message, svc: TelegramBotService, actor: Actor | None, account: TelegramAccount | None
) -> None:
    if not (linked := _linked(actor, account)):
        await answer(message, svc.unlinked())
        return
    await answer(message, await svc.status(*linked))


@router.message(Command("errors"))
async def cmd_errors(
    message: Message,
    command: CommandObject,
    svc: TelegramBotService,
    actor: Actor | None,
    account: TelegramAccount | None,
) -> None:
    if not (linked := _linked(actor, account)):
        await answer(message, svc.unlinked())
        return
    minutes = int(command.args) if command.args and command.args.strip().isdigit() else 60
    await answer(message, await svc.errors(*linked, minutes))


@router.message(Command("history"))
async def cmd_history(message: Message, svc: TelegramBotService, actor: Actor | None) -> None:
    if actor is None:
        await answer(message, svc.unlinked())
        return
    await answer(message, await svc.history(actor))


@router.message(Command("settings"))
async def cmd_settings(
    message: Message, svc: TelegramBotService, actor: Actor | None, account: TelegramAccount | None
) -> None:
    if not (linked := _linked(actor, account)):
        await answer(message, svc.unlinked())
        return
    await answer(message, await svc.settings(*linked))


@router.message(Command("analyze"))
async def cmd_analyze(
    message: Message,
    command: CommandObject,
    svc: TelegramBotService,
    actor: Actor | None,
    account: TelegramAccount | None,
) -> None:
    if not command.args:
        await message.answer("Usage: /analyze &lt;describe the problem&gt;")
        return
    await _investigate(message, command.args, svc, actor, account)


# --- /connect conversation ----------------------------------------------------------------------
@router.message(Command("connect"))
async def cmd_connect(
    message: Message,
    state: FSMContext,
    svc: TelegramBotService,
    actor: Actor | None,
    account: TelegramAccount | None,
) -> None:
    if not (linked := _linked(actor, account)):
        await answer(message, svc.unlinked())
        return
    linked[0].require_manage()
    await state.set_state(ConnectFlow.kind)
    await answer(
        message,
        Reply(
            "What do you want to connect?",
            [
                [("Grafana (service account)", "connect:grafana")],
                [("Loki (direct URL)", "connect:loki")],
            ],
        ),
    )


@router.callback_query(ConnectFlow.kind, F.data.startswith("connect:"))
async def connect_kind(callback: CallbackQuery, state: FSMContext) -> None:
    kind = (callback.data or "").split(":", 1)[1]
    await state.update_data(kind=kind)
    await state.set_state(ConnectFlow.url)
    await callback.answer()
    if callback.message:
        example = "https://grafana.example.com" if kind == "grafana" else "https://loki.example.com"
        await callback.message.answer(f"Send the base URL, e.g. <code>{example}</code>")


@router.message(ConnectFlow.url, F.text)
async def connect_url(message: Message, state: FSMContext) -> None:
    await state.update_data(url=(message.text or "").strip())
    await state.set_state(ConnectFlow.token)
    kind = (await state.get_data()).get("kind")
    prompt = (
        "Send a Grafana service account token with the Viewer role."
        if kind == "grafana"
        else "Send a bearer token for Loki, or <code>-</code> if it needs no authentication."
    )
    await message.answer(f"{prompt}\nYour message will be deleted right after it is read.")


@router.message(ConnectFlow.token, F.text)
async def connect_token(
    message: Message,
    state: FSMContext,
    svc: TelegramBotService,
    actor: Actor | None,
    account: TelegramAccount | None,
) -> None:
    raw = (message.text or "").strip()
    with contextlib.suppress(TelegramBadRequest):
        await message.delete()  # never leave credentials in the chat history
    data = await state.get_data()
    await state.clear()
    if not (linked := _linked(actor, account)):
        await answer(message, svc.unlinked())
        return
    token = None if raw in ("", "-") else raw
    progress = await message.answer("Testing the connection…")
    reply = await svc.connect(
        *linked, kind=str(data.get("kind")), url=str(data.get("url")), token=token
    )
    await progress.edit_text(reply.text)


# --- callbacks ----------------------------------------------------------------------------------
@router.callback_query(F.data.startswith("project:"))
async def cb_project(
    callback: CallbackQuery,
    svc: TelegramBotService,
    actor: Actor | None,
    account: TelegramAccount | None,
) -> None:
    await callback.answer()
    if (linked := _linked(actor, account)) and callback.message:
        reply = await svc.select_project(*linked, UUID((callback.data or "").split(":", 1)[1]))
        await callback.message.answer(reply.text)


@router.callback_query(F.data.startswith("run:"))
async def cb_run(
    callback: CallbackQuery,
    svc: TelegramBotService,
    actor: Actor | None,
    account: TelegramAccount | None,
) -> None:
    await callback.answer()
    if not (linked := _linked(actor, account)) or not isinstance(callback.message, Message):
        return
    question = await svc.pop_pending_question(linked[1])
    if question is None:
        await callback.message.answer("That question has expired; please send it again.")
        return
    await svc.select_project(*linked, UUID((callback.data or "").split(":", 1)[1]))
    await _investigate(callback.message, question, svc, actor, account)


@router.callback_query(F.data.startswith("report:"))
async def cb_report(callback: CallbackQuery, svc: TelegramBotService, actor: Actor | None) -> None:
    await callback.answer()
    if actor is None or not callback.message:
        return
    for chunk in await svc.report_messages(actor, UUID((callback.data or "").split(":", 1)[1])):
        await callback.message.answer(chunk)


# --- free text and images = chat ----------------------------------------------------------------
@router.message(F.text & ~F.text.startswith("/"))
async def free_text(
    message: Message, svc: TelegramBotService, actor: Actor | None, account: TelegramAccount | None
) -> None:
    await _chat(message, message.text or "", [], svc, actor, account)


@router.message(F.photo)
async def photo(
    message: Message,
    bot: Bot,
    svc: TelegramBotService,
    actor: Actor | None,
    account: TelegramAccount | None,
) -> None:
    if not message.photo:
        return
    # Sizes are sorted ascending; Telegram re-encodes photos as JPEG.
    largest = next(
        (p for p in reversed(message.photo) if (p.file_size or 0) <= _MAX_IMAGE_BYTES), None
    )
    if largest is None:
        await message.answer("That image is too large; please send a smaller one.")
        return
    buffer = await bot.download(largest)
    if buffer is None:
        await message.answer("I could not download that image; please try again.")
        return
    text = message.caption or "Look at this image and help with what it shows."
    await _chat(message, text, [ImageInput("image/jpeg", buffer.read())], svc, actor, account)


async def _chat(
    message: Message,
    text: str,
    images: list[ImageInput],
    svc: TelegramBotService,
    actor: Actor | None,
    account: TelegramAccount | None,
) -> None:
    if not (linked := _linked(actor, account)):
        await answer(message, svc.unlinked())
        return
    status = await message.answer("🔎 Thinking…")
    last_edit = 0.0

    async def on_stage(stage: str) -> None:
        nonlocal last_edit
        now = time.monotonic()
        if now - last_edit < _MIN_STAGE_EDIT_INTERVAL_SECONDS:
            return
        last_edit = now
        with contextlib.suppress(TelegramAPIError):
            await status.edit_text(f"🔎 {escape(stage)}…")

    try:
        reply = await svc.chat(*linked, text, on_stage=on_stage, images=images)
    finally:
        with contextlib.suppress(TelegramAPIError):
            await status.delete()
    for chunk in split_message(reply.text):
        try:
            await message.answer(chunk)
        except TelegramBadRequest:  # the model's HTML did not parse; send it as plain text
            await message.answer(chunk, parse_mode=None)


async def _investigate(
    message: Message,
    question: str,
    svc: TelegramBotService,
    actor: Actor | None,
    account: TelegramAccount | None,
) -> None:
    if not (linked := _linked(actor, account)):
        await answer(message, svc.unlinked())
        return
    question = question.strip()
    if len(question) < _MIN_QUESTION_CHARS:
        await message.answer("Please describe the problem in a sentence.")
        return
    target = await svc.resolve_project_for_question(*linked, question)
    if isinstance(target, Reply):
        await answer(message, target)
        return
    status = await message.answer(f"Queued investigation for <b>{escape(target.name)}</b>…")
    try:
        await svc.start_investigation(
            linked[0], target, question, chat_id=message.chat.id, message_id=status.message_id
        )
    except AppError as exc:
        await status.edit_text(f"⚠️ {exc.message}", parse_mode=None)


# --- entry point --------------------------------------------------------------------------------
def build_dispatcher(
    runtime: Runtime, queue: InvestigationQueue, storage: RedisStorage | None = None
) -> Dispatcher:
    dispatcher = Dispatcher(storage=storage) if storage else Dispatcher()
    middleware = ContextMiddleware(runtime, queue)
    dispatcher.message.outer_middleware(middleware)
    dispatcher.callback_query.outer_middleware(middleware)
    dispatcher.include_router(router)
    return dispatcher


def create_bot(settings: Settings) -> Bot:
    if settings.telegram_bot_token is None:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not set")
    return Bot(
        settings.telegram_bot_token.get_secret_value(),
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )


_WEBHOOK_MARKER_KEY = "logmind:telegram:webhook"


async def register_webhook(bot: Bot, runtime: Runtime, *, force: bool = False) -> None:
    """Point Telegram at this deployment. A Redis marker makes repeated cold starts a no-op."""
    settings = runtime.settings
    url = f"{settings.base_url}/telegram/webhook"
    marker = hashlib.sha256(f"{url}|{settings.telegram_webhook_secret}".encode()).hexdigest()
    if not force and await runtime.redis.get(_WEBHOOK_MARKER_KEY) == marker:
        return
    await bot.set_webhook(
        url,
        secret_token=settings.telegram_webhook_secret,
        allowed_updates=["message", "callback_query"],
    )
    await bot.set_my_commands(COMMANDS)
    await runtime.redis.set(_WEBHOOK_MARKER_KEY, marker)


async def run_bot() -> None:
    settings = get_settings()
    configure_logging(
        level=settings.log_level,
        json_output=settings.log_json,
        redact_emails=settings.redact_emails,
    )
    runtime = Runtime.create(settings)
    queue = await ArqInvestigationQueue.connect(settings)
    storage = RedisStorage.from_url(settings.redis_url)
    bot = create_bot(settings)
    try:
        # Polling fails with 409 Conflict while a webhook is registered for the token.
        await bot.delete_webhook(drop_pending_updates=False)
        await bot.set_my_commands(COMMANDS)
        await runtime.redis.set("logmind:bot:heartbeat", "1", ex=120)
        heartbeat = asyncio.create_task(_heartbeat(runtime))
        try:
            await build_dispatcher(runtime, queue, storage).start_polling(bot, handle_signals=True)
        finally:
            heartbeat.cancel()
    finally:
        await bot.session.close()
        await storage.close()
        await queue.close()
        await runtime.close()


async def _heartbeat(runtime: Runtime) -> None:
    """Lets the container health check confirm the bot loop is alive."""
    while True:
        try:
            await runtime.redis.set("logmind:bot:heartbeat", "1", ex=120)
        except Exception:
            logger.warning("bot heartbeat failed", exc_info=True)
        await asyncio.sleep(30)


def main() -> None:
    asyncio.run(run_bot())


if __name__ == "__main__":
    main()
