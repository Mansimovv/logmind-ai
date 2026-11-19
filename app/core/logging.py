"""Structured logging. Every handler carries the redacting filter, so secrets never reach stdout."""

from __future__ import annotations

import json
import logging
import sys
from contextvars import ContextVar
from datetime import UTC, datetime

from app.core.redaction import RedactingFilter, Redactor

request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)
investigation_id_var: ContextVar[str | None] = ContextVar("investigation_id", default=None)

# Third-party loggers that would otherwise log full request URLs or bodies at INFO.
_NOISY_LOGGERS = ("httpx2", "httpcore2", "httpx", "httpcore", "aiogram.event", "asyncio")


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if request_id := request_id_var.get():
            payload["request_id"] = request_id
        if investigation_id := investigation_id_var.get():
            payload["investigation_id"] = investigation_id
        if record.exc_text:
            payload["exception"] = record.exc_text
        elif record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


def configure_logging(
    *, level: str = "INFO", json_output: bool = True, redact_emails: bool = True
) -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.addFilter(RedactingFilter(Redactor(redact_emails=redact_emails)))
    handler.setFormatter(
        JsonFormatter()
        if json_output
        else logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    )
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level.upper())
    for name in _NOISY_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
