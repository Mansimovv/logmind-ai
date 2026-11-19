"""Per-investigation state shared by the tools: the project's Loki connections, query guard
rails, the evidence store and a log of every query executed."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from app.core.crypto import DecryptionError
from app.integrations.factory import MissingCredentialsError
from app.integrations.loki.client import Direction, LogRecord, LokiClient, LokiQueryResult
from app.integrations.loki.labels import pick_service_label
from app.integrations.loki.logql import (
    LogQLValidationError,
    QueryKind,
    QueryLimits,
    ValidatedQuery,
    parse_time_expression,
    validate_logql,
    validate_time_range,
)
from app.investigations.evidence import EvidenceItem, EvidenceStore
from app.models import LokiConnection

ClientProvider = Callable[[LokiConnection], LokiClient]
_LABEL_DISCOVERY_WINDOW = timedelta(hours=6)


class ToolInputError(ValueError):
    """The model asked for something invalid; the message tells it how to correct the call."""


@dataclass(frozen=True)
class QueryRecord:
    tool: str
    connection: str
    query: str
    kind: str
    start: datetime
    end: datetime
    results: int
    duration_ms: int


class ToolContext:
    def __init__(
        self,
        *,
        connections: list[LokiConnection],
        client_provider: ClientProvider,
        evidence: EvidenceStore,
        limits: QueryLimits,
        default_limit: int,
        max_series: int,
        window: tuple[datetime, datetime],
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if not connections:
            raise ValueError("an investigation needs at least one Loki connection")
        self._connections = {c.id: c for c in connections}
        self._default = next((c for c in connections if c.is_default), connections[0])
        self._client_provider = client_provider
        self._clients: dict[UUID, LokiClient] = {}
        self._service_labels: dict[UUID, str | None] = {
            c.id: c.service_label for c in connections if c.service_label
        }
        self.evidence = evidence
        self.limits = limits
        self.default_limit = default_limit
        self.max_series = max_series
        self.window = window
        self.clock = clock
        self.queries: list[QueryRecord] = []
        self.current_tool = ""

    # --- connections ---------------------------------------------------------------------
    @property
    def connections(self) -> list[LokiConnection]:
        return list(self._connections.values())

    def connection(self, reference: str | None) -> LokiConnection:
        if not reference:
            return self._default
        text = reference.strip()
        for connection in self._connections.values():
            if str(connection.id) == text or connection.name.lower() == text.lower():
                return connection
        names = ", ".join(f"{c.name} ({c.id})" for c in self._connections.values())
        raise ToolInputError(f"unknown connection '{text[:80]}'; available: {names}")

    def connection_by_id(self, connection_id: UUID) -> LokiConnection:
        return self._connections[connection_id]

    def client(self, connection: LokiConnection) -> LokiClient:
        if connection.id not in self._clients:
            try:
                self._clients[connection.id] = self._client_provider(connection)
            except (MissingCredentialsError, DecryptionError) as exc:
                raise ToolInputError(
                    f"connection '{connection.name}' has unusable credentials; it cannot be queried"
                ) from exc
        return self._clients[connection.id]

    async def service_label(self, connection: LokiConnection) -> str | None:
        if connection.id not in self._service_labels:
            now = self.clock()
            labels = await self.client(connection).labels(
                start=now - _LABEL_DISCOVERY_WINDOW, end=now
            )
            self._service_labels[connection.id] = pick_service_label(labels)
        return self._service_labels[connection.id]

    async def require_service_label(self, connection: LokiConnection) -> str:
        label = await self.service_label(connection)
        if label is None:
            raise ToolInputError(
                f"no service label is known for '{connection.name}'; call discover_labels and "
                "use query_logql with an explicit stream selector"
            )
        return label

    async def aclose(self) -> None:
        for client in self._clients.values():
            await client.aclose()
        self._clients.clear()

    # --- time & queries --------------------------------------------------------------------
    def time_range(self, start: str | None, end: str | None) -> tuple[datetime, datetime]:
        now = self.clock()
        begin = parse_time_expression(start, now=now) if start else self.window[0]
        finish = parse_time_expression(end, now=now) if end else self.window[1]
        return validate_time_range(begin, finish, now=now, limits=self.limits)

    def validate(self, query: str, *, expect: QueryKind | None = None) -> ValidatedQuery:
        validated = validate_logql(query, self.limits)
        if expect is not None and validated.kind is not expect:
            raise LogQLValidationError(
                f"expected a {expect.value} query, got a {validated.kind.value} query"
            )
        return validated

    async def query_range(
        self,
        connection: LokiConnection,
        query: ValidatedQuery,
        *,
        start: datetime,
        end: datetime,
        limit: int,
        direction: Direction = "backward",
        step_seconds: int | None = None,
        start_ns: int | None = None,
        end_ns: int | None = None,
    ) -> LokiQueryResult:
        started = time.monotonic()
        result = await self.client(connection).query_range(
            query.text,
            start=start_ns if start_ns is not None else start,
            end=end_ns if end_ns is not None else end,
            limit=limit,
            direction=direction,
            step_seconds=step_seconds,
        )
        self._record(connection, query, start, end, result, started)
        return result

    async def query_instant(
        self, connection: LokiConnection, query: ValidatedQuery, *, at: datetime
    ) -> LokiQueryResult:
        started = time.monotonic()
        result = await self.client(connection).query_instant(
            query.text, at=at, limit=self.max_series
        )
        self._record(connection, query, at, at, result, started)
        return result

    def _record(
        self,
        connection: LokiConnection,
        query: ValidatedQuery,
        start: datetime,
        end: datetime,
        result: LokiQueryResult,
        started: float,
    ) -> None:
        self.queries.append(
            QueryRecord(
                tool=self.current_tool,
                connection=connection.name,
                query=query.text,
                kind=query.kind.value,
                start=start,
                end=end,
                results=len(result.records) if query.kind is QueryKind.LOG else len(result.series),
                duration_ms=int((time.monotonic() - started) * 1000),
            )
        )

    def register(self, connection: LokiConnection, records: list[LogRecord]) -> list[EvidenceItem]:
        label = self._service_labels.get(connection.id)
        items = []
        for record in records:
            item = self.evidence.add(record, connection_id=connection.id, service_label=label)
            if item is not None:
                items.append(item)
        return items
