"""LogQL validation and safe query construction.

AI-generated queries are never sent to Loki unless `validate_logql` accepts them. The validator
is a lexical analyser, not a full LogQL parser: it guarantees structural properties that make a
query bounded (a concrete stream selector, bounded range vectors and offsets, a length cap, no
dashboard template variables) and leaves grammar errors to Loki, whose message is returned to the
agent so it can fix its query. LogQL itself has no write operations, so read-only-ness holds by
construction; these rules are about cost and blast radius.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from app.integrations.loki.client import LABEL_NAME_PATTERN

_DURATION_PART = re.compile(r"(\d+)(ms|s|m|h|d|w|y)")
_DURATION_FULL = re.compile(r"^(?:\d+(?:ms|s|m|h|d|w|y))+$")
_UNIT_SECONDS = {"ms": 0.001, "s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800, "y": 31536000}
_MATCHER = re.compile(
    r'^\s*([A-Za-z_][A-Za-z0-9_]*)\s*(=~|!~|!=|=)\s*("(?:[^"\\]|\\.)*"|`[^`]*`)\s*$', re.DOTALL
)
_EMPTY_COMPATIBLE_REGEXES = frozenset({"", ".*", ".*?", "^.*$", "(.*)", ".{0,}"})
_OFFSET = re.compile(r"\boffset\s+(-?[0-9a-z]+)")
_RELATIVE_TIME = re.compile(r"^now(?:\s*-\s*(\S+))?$")
_PAIRS = {")": "(", "]": "[", "}": "{"}
_MAX_SELECTORS = 8
DEFAULT_MAX_POINTS = 250


class LogQLValidationError(ValueError):
    """The query or its time range violates a guard rail; the message explains how to fix it."""


class QueryKind(StrEnum):
    LOG = "log"
    METRIC = "metric"


@dataclass(frozen=True)
class QueryLimits:
    max_length: int
    max_range: timedelta
    max_lookback: timedelta
    max_entries: int


@dataclass(frozen=True)
class ValidatedQuery:
    text: str
    kind: QueryKind
    range_vectors: tuple[timedelta, ...]


def parse_duration(text: str) -> timedelta:
    value = text.strip()
    if not _DURATION_FULL.fullmatch(value):
        raise LogQLValidationError(f"invalid duration '{text}'; use forms like 30s, 5m, 1h30m")
    seconds = sum(int(n) * _UNIT_SECONDS[unit] for n, unit in _DURATION_PART.findall(value))
    return timedelta(seconds=seconds)


def _format_duration(delta: timedelta) -> str:
    seconds = int(delta.total_seconds())
    if seconds % 3600 == 0:
        return f"{seconds // 3600}h"
    if seconds % 60 == 0:
        return f"{seconds // 60}m"
    return f"{seconds}s"


def _skip_string(query: str, start: int) -> int:
    """Return the index just past the string literal opening at `start`."""
    quote = query[start]
    i = start + 1
    while i < len(query):
        char = query[i]
        if quote == '"' and char == "\\":
            i += 2
            continue
        if char == quote:
            return i + 1
        i += 1
    raise LogQLValidationError("query contains an unterminated string literal")


def _split_top_level(content: str) -> list[str]:
    parts, current, i = [], [], 0
    while i < len(content):
        char = content[i]
        if char in '"`':
            end = _skip_string(content, i)
            current.append(content[i:end])
            i = end
            continue
        if char == ",":
            parts.append("".join(current))
            current = []
        else:
            current.append(char)
        i += 1
    parts.append("".join(current))
    return parts


def _validate_selector(content: str) -> None:
    parts = [part for part in _split_top_level(content) if part.strip()]
    if not parts:
        raise LogQLValidationError("stream selector {} is empty; add a label matcher")
    has_concrete_matcher = False
    for part in parts:
        match = _MATCHER.fullmatch(part)
        if not match:
            raise LogQLValidationError(
                f"invalid label matcher '{part.strip()}'; expected label=\"value\", "
                'label!="value", label=~"regex" or label!~"regex"'
            )
        _, operator, literal = match.groups()
        value = literal[1:-1]
        if (operator == "=" and value) or (
            operator == "=~" and value not in _EMPTY_COMPATIBLE_REGEXES
        ):
            has_concrete_matcher = True
    if not has_concrete_matcher:
        raise LogQLValidationError(
            "stream selector must contain at least one positive matcher with a non-empty value, "
            'e.g. {service_name="api"} or {app=~"api|worker"}'
        )


def _strip_strings(query: str) -> str:
    out, i = [], 0
    while i < len(query):
        if query[i] in '"`':
            i = _skip_string(query, i)
            out.append('""')
            continue
        out.append(query[i])
        i += 1
    return "".join(out)


def validate_logql(query: str, limits: QueryLimits) -> ValidatedQuery:
    text = query.strip()
    if not text:
        raise LogQLValidationError("query is empty")
    if len(text) > limits.max_length:
        raise LogQLValidationError(
            f"query is {len(text)} characters; the maximum is {limits.max_length}"
        )
    if any(ord(char) < 32 and char not in "\t\n\r" for char in text):
        raise LogQLValidationError("query contains control characters")

    stack: list[tuple[str, int]] = []
    selectors: list[str] = []
    ranges: list[str] = []
    i = 0
    while i < len(text):
        char = text[i]
        if char in '"`':
            i = _skip_string(text, i)
            continue
        if char == "$":
            raise LogQLValidationError(
                "template variables such as $__interval are not supported; use literal values"
            )
        if char in "({[":
            stack.append((char, i))
        elif char in ")}]":
            if not stack or stack[-1][0] != _PAIRS[char]:
                raise LogQLValidationError(f"unbalanced '{char}' at position {i}")
            _, start = stack.pop()
            if char == "}":
                selectors.append(text[start + 1 : i])
            elif char == "]":
                ranges.append(text[start + 1 : i])
        i += 1
    if stack:
        raise LogQLValidationError(f"unclosed '{stack[-1][0]}' at position {stack[-1][1]}")
    if not selectors:
        raise LogQLValidationError(
            'query must start from a stream selector such as {service_name="api"}'
        )
    if len(selectors) > _MAX_SELECTORS:
        raise LogQLValidationError(f"query uses more than {_MAX_SELECTORS} stream selectors")
    for selector in selectors:
        _validate_selector(selector)

    range_vectors = []
    for raw in ranges:
        if ":" in raw:
            raise LogQLValidationError("subqueries ([range:resolution]) are not supported")
        duration = parse_duration(raw)
        if duration <= timedelta(0):
            raise LogQLValidationError("range vector duration must be positive")
        if duration > limits.max_range:
            raise LogQLValidationError(
                f"range vector [{raw}] exceeds the maximum of {_format_duration(limits.max_range)}"
            )
        range_vectors.append(duration)

    for offset in _OFFSET.findall(_strip_strings(text)):
        if parse_duration(offset.lstrip("-")) > limits.max_lookback:
            raise LogQLValidationError("offset exceeds the maximum lookback window")

    kind = QueryKind.METRIC if range_vectors else QueryKind.LOG
    return ValidatedQuery(text=text, kind=kind, range_vectors=tuple(range_vectors))


def validate_time_range(
    start: datetime, end: datetime, *, now: datetime, limits: QueryLimits
) -> tuple[datetime, datetime]:
    """Return (start, end) with `end` clamped to now; reject inverted, too wide or too old
    ranges."""
    end = min(end, now)
    if start >= end:
        raise LogQLValidationError("start must be earlier than end (and not in the future)")
    if end - start > limits.max_range:
        raise LogQLValidationError(
            f"time range of {_format_duration(end - start)} exceeds the maximum of "
            f"{_format_duration(limits.max_range)}; narrow the window"
        )
    if start < now - limits.max_lookback:
        raise LogQLValidationError(
            f"start is older than the maximum lookback of {limits.max_lookback.days} days"
        )
    return start, end


def clamp_limit(limit: int | None, limits: QueryLimits, default: int) -> int:
    if limit is None:
        return min(default, limits.max_entries)
    if limit < 1:
        raise LogQLValidationError("limit must be at least 1")
    return min(limit, limits.max_entries)


def metric_step_seconds(
    start: datetime, end: datetime, max_points: int = DEFAULT_MAX_POINTS
) -> int:
    return max(1, math.ceil((end - start).total_seconds() / max_points))


def parse_time_expression(value: str, *, now: datetime) -> datetime:
    """Accept 'now', 'now-15m', 'now-1h30m' or an ISO-8601 timestamp (naive means UTC)."""
    text = value.strip()
    relative = _RELATIVE_TIME.fullmatch(text)
    if relative:
        return now - parse_duration(relative.group(1)) if relative.group(1) else now
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise LogQLValidationError(
            f"invalid time '{value}'; use ISO-8601 (2026-01-31T14:05:00Z) or 'now-30m'"
        ) from exc
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)


def quote(value: str) -> str:
    """Quote a literal for use in a LogQL string (label value or line filter)."""
    escaped = (
        value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r")
    )
    return f'"{escaped}"'


def regex_alternation(terms: list[str], *, case_insensitive: bool = True) -> str:
    """A quoted RE2 pattern matching any of the literal `terms`."""
    escaped = "|".join(re.escape(term) for term in terms if term)
    return quote(f"(?i)({escaped})" if case_insensitive else f"({escaped})")


def build_selector(
    matchers: Mapping[str, str], regex_matchers: Mapping[str, list[str]] | None = None
) -> str:
    parts = []
    for name, value in matchers.items():
        if not LABEL_NAME_PATTERN.fullmatch(name):
            raise LogQLValidationError(f"invalid label name '{name}'")
        parts.append(f"{name}={quote(value)}")
    for name, values in (regex_matchers or {}).items():
        if not LABEL_NAME_PATTERN.fullmatch(name):
            raise LogQLValidationError(f"invalid label name '{name}'")
        parts.append(f"{name}=~{quote('|'.join(re.escape(v) for v in values))}")
    if not parts:
        raise LogQLValidationError("a selector needs at least one matcher")
    return "{" + ", ".join(parts) + "}"
