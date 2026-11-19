"""The evidence store: every log entry the agent sees gets a stable reference (E1, E2, ...).

The model may only cite references; timestamps and log text shown to users are always read
from this store, never from model output. That is how LogMind avoids invented log entries.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from app.core.redaction import Redactor
from app.integrations.loki.client import LogRecord, from_ns
from app.integrations.loki.labels import service_of
from app.investigations.processing import extract_exception, extract_level, signature_of

DEFAULT_MAX_ITEMS = 5000
DEFAULT_MAX_LINE_CHARS = 1500


@dataclass(frozen=True, slots=True)
class EvidenceItem:
    ref: str
    connection_id: UUID
    timestamp_ns: int
    labels: dict[str, str]
    service: str | None
    level: str | None
    exception: str | None
    signature: str
    line: str

    @property
    def timestamp(self) -> datetime:
        return from_ns(self.timestamp_ns)


class EvidenceStore:
    def __init__(
        self,
        redactor: Redactor,
        *,
        max_items: int = DEFAULT_MAX_ITEMS,
        max_line_chars: int = DEFAULT_MAX_LINE_CHARS,
    ) -> None:
        self._redactor = redactor
        self._max_items = max_items
        self._max_line_chars = max_line_chars
        self._items: dict[str, EvidenceItem] = {}
        self._keys: dict[tuple[UUID, int, str, tuple[tuple[str, str], ...]], str] = {}
        self.dropped = 0

    def add(
        self, record: LogRecord, *, connection_id: UUID, service_label: str | None = None
    ) -> EvidenceItem | None:
        """Register a record (redacted and truncated); returns the existing item for duplicates
        and None once the store is full."""
        key = (
            connection_id,
            record.timestamp_ns,
            record.line,
            tuple(sorted(record.labels.items())),
        )
        if (existing := self._keys.get(key)) is not None:
            return self._items[existing]
        if len(self._items) >= self._max_items:
            self.dropped += 1
            return None
        line = self._redactor.redact(record.line)
        if len(line) > self._max_line_chars:
            line = line[: self._max_line_chars] + " …[truncated]"
        labels = {k: self._redactor.redact(v) for k, v in record.labels.items()}
        service = service_of(labels, service_label)
        level = extract_level(line, labels)
        ref = f"E{len(self._items) + 1}"
        item = EvidenceItem(
            ref=ref,
            connection_id=connection_id,
            timestamp_ns=record.timestamp_ns,
            labels=labels,
            service=service,
            level=level,
            exception=extract_exception(line),
            signature=signature_of(service, level, line),
            line=line,
        )
        self._items[ref] = item
        self._keys[key] = ref
        return item

    def get(self, ref: str) -> EvidenceItem | None:
        return self._items.get(ref.strip().upper())

    def __contains__(self, ref: object) -> bool:
        return isinstance(ref, str) and ref.strip().upper() in self._items

    def __len__(self) -> int:
        return len(self._items)

    def __iter__(self) -> Iterator[EvidenceItem]:
        return iter(self._items.values())
