"""Investigation progress and results delivered to Telegram from the worker."""

from __future__ import annotations

import contextlib
import logging
import time

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest

from app.models import Investigation, InvestigationReport
from app.telegram.formatting import (
    format_failure,
    format_progress,
    format_report,
    format_status_line,
    split_message,
)

logger = logging.getLogger(__name__)
_MIN_EDIT_INTERVAL_SECONDS = 4.0


class TelegramProgress:
    """Edits the investigation's status message (throttled) and sends the final report."""

    def __init__(self, bot: Bot) -> None:
        self._bot = bot
        self._last_edit: dict[str, float] = {}
        self._started: dict[str, float] = {}

    @staticmethod
    def _target(investigation: Investigation) -> tuple[int, int] | None:
        if investigation.telegram_chat_id is None or investigation.telegram_message_id is None:
            return None
        return investigation.telegram_chat_id, investigation.telegram_message_id

    async def update(self, investigation: Investigation, stage: str) -> None:
        target = self._target(investigation)
        if target is None:
            return
        key = str(investigation.id)
        now = time.monotonic()
        self._started.setdefault(key, now)
        if now - self._last_edit.get(key, 0.0) < _MIN_EDIT_INTERVAL_SECONDS:
            return
        self._last_edit[key] = now
        with contextlib.suppress(TelegramBadRequest):  # e.g. "message is not modified"
            try:
                await self._bot.edit_message_text(
                    format_progress(investigation, stage, now - self._started[key]),
                    chat_id=target[0],
                    message_id=target[1],
                )
            except TelegramAPIError:
                logger.warning("could not update the Telegram progress message", exc_info=True)

    async def finished(
        self, investigation: Investigation, report: InvestigationReport | None
    ) -> None:
        key = str(investigation.id)
        self._last_edit.pop(key, None)
        self._started.pop(key, None)
        target = self._target(investigation)
        if target is None:
            return
        chat_id, message_id = target
        try:
            with contextlib.suppress(TelegramBadRequest):
                await self._bot.edit_message_text(
                    format_status_line(investigation), chat_id=chat_id, message_id=message_id
                )
            text = (
                format_report(investigation, report)
                if report is not None
                else format_failure(investigation)
            )
            for chunk in split_message(text):
                await self._bot.send_message(chat_id, chunk, reply_to_message_id=message_id)
        except TelegramAPIError:
            logger.warning("could not deliver the investigation result to Telegram", exc_info=True)
