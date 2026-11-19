"""Sensitive-data redaction applied to log lines before they reach the AI, the database or our
own logs. Patterns favour false positives over leaks: a redacted UUID costs little, a leaked
token costs a lot.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Mapping
from typing import Any

REDACTED = "[REDACTED]"

_SENSITIVE_KEY_NAMES = (
    r"password|passwd|pwd|pass|secret|client[_-]?secret|token|access[_-]?token|refresh[_-]?token"
    r"|id[_-]?token|api[_-]?key|apikey|x-api-key|private[_-]?key|access[_-]?key|secret[_-]?key"
    r"|session[_-]?id|sessionid|cookie|set-cookie|auth|credentials?|signature"
)


def _redact_auth_header(match: re.Match[str]) -> str:
    scheme = match.group(2)
    return f"{match.group(1)}{scheme} {REDACTED}" if scheme else f"{match.group(1)}{REDACTED}"


_Replacement = str | Callable[[re.Match[str]], str]

_PATTERNS: tuple[tuple[re.Pattern[str], _Replacement], ...] = (
    # PEM private keys (multi-line blocks)
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)",
            re.DOTALL,
        ),
        "[REDACTED PRIVATE KEY]",
    ),
    # Authorization header values: "Authorization: Bearer xyz", "authorization=Basic abc"
    (
        re.compile(
            r"(?i)(\bauthorization\b[\"']?\s*[:=]\s*[\"']?)(?:(bearer|basic|token|digest)\s+)?"
            r"[^\s\"',;}]+"
        ),
        _redact_auth_header,
    ),
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9\-._~+/]{8,}=*"), r"\1 " + REDACTED),
    # JSON Web Tokens
    (
        re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\b"),
        REDACTED,
    ),
    # Well-known credential formats
    (re.compile(r"\bglsa_[A-Za-z0-9_]{20,}\b"), REDACTED),  # Grafana service account
    (re.compile(r"\bglc_[A-Za-z0-9+/=_-]{20,}"), REDACTED),  # Grafana Cloud
    (re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}\b"), REDACTED),  # OpenAI / Anthropic
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b"), REDACTED),  # GitHub
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b"), REDACTED),  # Slack
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), REDACTED),  # AWS access key id
    (re.compile(r"\b\d{8,10}:AA[A-Za-z0-9_-]{30,}\b"), REDACTED),  # Telegram bot token
    # Credentials embedded in URLs: scheme://user:pass@host
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s:@]+:[^/\s@]+@"), r"\1" + REDACTED + "@"),
    # key=value / "key": "value" pairs with sensitive keys
    (
        re.compile(
            rf"(?i)([\"']?\b(?:{_SENSITIVE_KEY_NAMES})\b[\"']?\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;&}}\]]+)"
        ),
        r"\1" + REDACTED,
    ),
)

_EMAIL = re.compile(r"\b([A-Za-z0-9._%+-])[A-Za-z0-9._%+-]*@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b")
_CARD_CANDIDATE = re.compile(r"\b(?:\d[ -]?){12,18}\d\b")


def _luhn_valid(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char)
        if index % 2 == 1:
            value *= 2
            if value > 9:
                value -= 9
        total += value
    return total % 10 == 0


def _mask_card(match: re.Match[str]) -> str:
    digits = re.sub(r"\D", "", match.group(0))
    if 13 <= len(digits) <= 19 and _luhn_valid(digits):
        return "[REDACTED CARD]"
    return match.group(0)


class Redactor:
    def __init__(self, *, redact_emails: bool = True, extra_literals: tuple[str, ...] = ()) -> None:
        self._redact_emails = redact_emails
        # Exact secret values known to the process (e.g. tokens being used for the current
        # request) are scrubbed even when they do not match any pattern.
        self._literals = tuple(sorted({s for s in extra_literals if len(s) >= 6}, key=len))[::-1]

    def with_literals(self, *literals: str) -> Redactor:
        return Redactor(redact_emails=self._redact_emails, extra_literals=self._literals + literals)

    def redact(self, text: str) -> str:
        if not text:
            return text
        for literal in self._literals:
            text = text.replace(literal, REDACTED)
        for pattern, replacement in _PATTERNS:
            text = pattern.sub(replacement, text)
        text = _CARD_CANDIDATE.sub(_mask_card, text)
        if self._redact_emails:
            text = _EMAIL.sub(r"\1***@\2", text)
        return text

    def redact_value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.redact(value)
        if isinstance(value, Mapping):
            return self.redact_mapping(value)
        if isinstance(value, list | tuple):
            return [self.redact_value(item) for item in value]
        return value

    def redact_mapping(self, data: Mapping[str, Any]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in data.items():
            if _SENSITIVE_KEY.search(str(key)):
                result[key] = REDACTED
            else:
                result[key] = self.redact_value(value)
        return result


_SENSITIVE_KEY = re.compile(rf"(?i)^(?:{_SENSITIVE_KEY_NAMES})$|password|secret|token|api[_-]?key")

default_redactor = Redactor()


class RedactingFilter(logging.Filter):
    """Scrubs secrets from every log record emitted by the application, including arguments
    interpolated into the message and exception text, so a careless log call cannot leak a
    token."""

    def __init__(self, redactor: Redactor | None = None) -> None:
        super().__init__()
        self._redactor = redactor or default_redactor

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except (TypeError, ValueError):
            message = str(record.msg)
        record.msg = self._redactor.redact(message)
        record.args = None
        if record.exc_info and not record.exc_text:
            formatter = logging.Formatter()
            record.exc_text = self._redactor.redact(formatter.formatException(record.exc_info))
        elif record.exc_text:
            record.exc_text = self._redactor.redact(record.exc_text)
        return True
