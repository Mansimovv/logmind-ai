"""Deterministic log processing: message extraction, normalisation, signatures, grouping and
identifier extraction. Grouping is what keeps AI cost bounded: the model sees one sample per
distinct error shape instead of thousands of near-identical lines."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Protocol

from app.integrations.loki.labels import LEVEL_LABELS

_NORMALIZERS: tuple[tuple[re.Pattern[str], str], ...] = (
    # key=value identifiers (request_id=abc, traceId: "x") differ per request.
    (re.compile(r"""\b(\w*?(?:_id|Id|ID))(["']?\s*[=:]\s*["']?)[\w\-.:]+"""), r"\1\2<id>"),
    (
        re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I),
        "<uuid>",
    ),
    (
        re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?"),
        "<ts>",
    ),
    (re.compile(r"\b\d{2}:\d{2}:\d{2}(?:[.,]\d+)?\b"), "<time>"),
    (re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b"), "<ip>"),
    (re.compile(r"\b0x[0-9a-f]+\b", re.I), "<hex>"),
    (re.compile(r"\b[0-9a-f]{12,}\b", re.I), "<hex>"),
    (re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b"), "<email>"),
    (re.compile(r"\*\*\*@[\w.-]+"), "<email>"),
    (re.compile(r"\b\d+\.\d+(?:[a-zµ]{1,3})?\b", re.I), "<n>"),
    # Long numbers vary per request; 1-3 digit numbers (status codes, ports) carry meaning.
    (re.compile(r"\b\d{4,}(?:[a-zµ]{1,3})?\b", re.I), "<n>"),
    (re.compile(r"\s+"), " "),
)
_MESSAGE_KEYS = ("msg", "message", "error", "err", "exception", "event", "log")
_JSON_LEVEL_KEYS = ("level", "severity", "levelname", "lvl", "log.level", "loglevel")
_LOGFMT_LEVEL = re.compile(r"\b(?:level|lvl|severity)=\"?(\w+)", re.I)
_PLAIN_LEVEL = re.compile(
    r"\b(TRACE|DEBUG|INFO|NOTICE|WARN|WARNING|ERROR|ERR|CRITICAL|CRIT|FATAL|PANIC|EMERG|ALERT|SEVERE)\b"
)
_EXCEPTION = re.compile(
    r"\b([A-Z][A-Za-z0-9_]*(?:Error|Exception|Fault|Timeout|Refused|Exceeded|Denied))\b"
)
_STATUS = re.compile(
    r"(?i)(?:\bstatus(?:_code)?|\bhttp_status|\bcode)[\"']?\s*[=:]\s*[\"']?([1-5]\d\d)\b"
    r"|\"\s([1-5]\d\d)\s\d+"  # combined access log: "GET /x HTTP/1.1" 500 1234
)
_CORRELATION_ID = re.compile(
    r"(?i)[\"']?\b(trace[_-]?id|span[_-]?id|request[_-]?id|req[_-]?id|correlation[_-]?id"
    r"|x-request-id|x-correlation-id|traceparent)\b[\"']?\s*[:=]\s*[\"']?"
    r"([A-Za-z0-9][A-Za-z0-9\-_.:]{5,127})"
)
_ID_KIND = {
    "trace": "trace_id",
    "span": "span_id",
    "request": "request_id",
    "req": "request_id",
    "correlation": "correlation_id",
    "x-request": "request_id",
    "x-correlation": "correlation_id",
}
_LEVEL_ALIASES = {
    "trace": "debug",
    "debug": "debug",
    "info": "info",
    "information": "info",
    "notice": "info",
    "warn": "warn",
    "warning": "warn",
    "error": "error",
    "err": "error",
    "severe": "error",
    "critical": "fatal",
    "crit": "fatal",
    "fatal": "fatal",
    "panic": "fatal",
    "emerg": "fatal",
    "alert": "fatal",
}
ERROR_LEVELS = frozenset({"error", "fatal"})
_SIGNATURE_CHARS = 300


def _parse_json(line: str) -> dict[str, object] | None:
    stripped = line.lstrip()
    if not stripped.startswith("{"):
        return None
    try:
        value = json.loads(stripped)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def extract_message(line: str) -> str:
    data = _parse_json(line)
    if data:
        parts = [str(data[key]) for key in _MESSAGE_KEYS if data.get(key)]
        if parts:
            return " | ".join(parts)
    return line


def normalize_message(message: str) -> str:
    for pattern, replacement in _NORMALIZERS:
        message = pattern.sub(replacement, message)
    return message.strip()


def extract_level(line: str, labels: Mapping[str, str]) -> str | None:
    for key in LEVEL_LABELS:
        if value := labels.get(key):
            return _LEVEL_ALIASES.get(value.lower(), value.lower())
    data = _parse_json(line)
    if data:
        for key in _JSON_LEVEL_KEYS:
            if isinstance(data.get(key), str):
                level = str(data[key]).lower()
                return _LEVEL_ALIASES.get(level, level)
    if match := _LOGFMT_LEVEL.search(line):
        level = match.group(1).lower()
        return _LEVEL_ALIASES.get(level, level)
    if match := _PLAIN_LEVEL.search(line[:200]):
        return _LEVEL_ALIASES.get(match.group(1).lower())
    if "Traceback (most recent call last)" in line:
        return "error"
    return None


def extract_exception(line: str) -> str | None:
    match = _EXCEPTION.search(line)
    return match.group(1) if match else None


def extract_status_code(line: str) -> int | None:
    match = _STATUS.search(line)
    if not match:
        return None
    return int(match.group(1) or match.group(2))


def extract_correlation_ids(
    line: str, labels: Mapping[str, str] | None = None
) -> list[tuple[str, str]]:
    found: dict[str, str] = {}
    for key, value in (labels or {}).items():
        lowered = key.lower().replace("-", "_")
        if lowered in ("trace_id", "traceid", "request_id", "correlation_id") and value:
            found.setdefault(value, "trace_id" if "trace" in lowered else lowered)
    for match in _CORRELATION_ID.finditer(line):
        raw_kind = re.split(r"[_-]?id\b", match.group(1).lower())[0]
        kind = "trace_id" if raw_kind == "traceparent" else _ID_KIND.get(raw_kind, "request_id")
        value = match.group(2).rstrip(".:")
        if raw_kind == "traceparent":  # W3C: version-traceid-spanid-flags
            pieces = value.split("-")
            value = pieces[1] if len(pieces) == 4 else value
        found.setdefault(value, kind)
    return [(kind, value) for value, kind in found.items()]


def signature_of(service: str | None, level: str | None, line: str) -> str:
    message = normalize_message(extract_message(line))[:_SIGNATURE_CHARS]
    basis = f"{service or ''}|{level or ''}|{message}"
    return hashlib.sha1(basis.encode("utf-8"), usedforsecurity=False).hexdigest()[:12]


@dataclass
class LogGroup:
    signature: str
    service: str | None
    level: str | None
    exception: str | None
    count: int
    first_ns: int
    last_ns: int
    sample_ref: str
    sample_line: str
    refs: list[str] = field(default_factory=list)


class Groupable(Protocol):
    """What `group_entries` consumes (EvidenceItem satisfies it)."""

    @property
    def ref(self) -> str: ...
    @property
    def signature(self) -> str: ...
    @property
    def service(self) -> str | None: ...
    @property
    def level(self) -> str | None: ...
    @property
    def exception(self) -> str | None: ...
    @property
    def timestamp_ns(self) -> int: ...
    @property
    def line(self) -> str: ...


def group_entries(entries: Iterable[Groupable], *, max_refs: int = 3) -> list[LogGroup]:
    groups: dict[str, LogGroup] = {}
    for entry in entries:
        group = groups.get(entry.signature)
        if group is None:
            groups[entry.signature] = LogGroup(
                signature=entry.signature,
                service=entry.service,
                level=entry.level,
                exception=entry.exception,
                count=1,
                first_ns=entry.timestamp_ns,
                last_ns=entry.timestamp_ns,
                sample_ref=entry.ref,
                sample_line=entry.line,
                refs=[entry.ref],
            )
            continue
        group.count += 1
        group.first_ns = min(group.first_ns, entry.timestamp_ns)
        group.last_ns = max(group.last_ns, entry.timestamp_ns)
        if len(group.refs) < max_refs and entry.ref not in group.refs:
            group.refs.append(entry.ref)
    return sorted(groups.values(), key=lambda g: (-g.count, g.first_ns))


def is_error_like(level: str | None, exception: str | None, line: str) -> bool:
    if level in ERROR_LEVELS or exception:
        return True
    status = extract_status_code(line)
    return status is not None and status >= 500
