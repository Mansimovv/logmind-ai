"""Read-only Loki HTTP API client. Works against Loki directly or through Grafana's datasource
proxy, which exposes the same API under a path prefix.

Queries reaching this client must already be validated (app.integrations.loki.logql); the
client only enforces protocol-level safety (label-name syntax, bounded responses).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import httpx2

from app.integrations.errors import UpstreamResponseError
from app.integrations.http import request_json

SERVICE_NAME = "Loki"
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
LABEL_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

Direction = Literal["backward", "forward"]


def to_ns(moment: datetime | int) -> int:
    """Nanoseconds since the epoch. Integers pass through: they already are nanoseconds, and
    datetimes cannot carry sub-microsecond precision (needed to re-select an exact entry)."""
    if isinstance(moment, int):
        return moment
    if moment.tzinfo is None:
        raise ValueError("timestamps must be timezone-aware")
    return (moment - _EPOCH) // timedelta(microseconds=1) * 1000


def from_ns(nanoseconds: int) -> datetime:
    return _EPOCH + timedelta(microseconds=nanoseconds // 1000)


@dataclass(frozen=True, slots=True)
class LogRecord:
    timestamp_ns: int
    line: str
    labels: dict[str, str]

    @property
    def timestamp(self) -> datetime:
        return from_ns(self.timestamp_ns)


@dataclass(frozen=True, slots=True)
class MetricSeries:
    labels: dict[str, str]
    points: list[tuple[float, float]]


@dataclass
class LokiQueryResult:
    result_type: str
    records: list[LogRecord] = field(default_factory=list)
    series: list[MetricSeries] = field(default_factory=list)
    bytes_processed: int | None = None


def _parse_float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise UpstreamResponseError("Loki returned a non-numeric sample") from exc


def parse_query_response(payload: Any, *, direction: Direction = "backward") -> LokiQueryResult:
    if not isinstance(payload, dict) or payload.get("status") != "success":
        raise UpstreamResponseError("Loki returned an unsuccessful or malformed query response")
    data = payload.get("data") or {}
    result_type = str(data.get("resultType", ""))
    raw_results = data.get("result") or []
    summary = (data.get("stats") or {}).get("summary") or {}
    result = LokiQueryResult(
        result_type=result_type, bytes_processed=summary.get("totalBytesProcessed")
    )

    if result_type == "streams":
        for stream in raw_results:
            labels = {str(k): str(v) for k, v in (stream.get("stream") or {}).items()}
            for value in stream.get("values") or []:
                if len(value) < 2:
                    continue
                result.records.append(LogRecord(int(value[0]), str(value[1]), labels))
        result.records.sort(key=lambda r: r.timestamp_ns, reverse=direction == "backward")
    elif result_type == "matrix":
        for series in raw_results:
            points = [(_parse_float(ts), _parse_float(v)) for ts, v in series.get("values") or []]
            result.series.append(MetricSeries(dict(series.get("metric") or {}), points))
    elif result_type == "vector":
        for sample in raw_results:
            ts, value = sample.get("value") or (0, 0)
            result.series.append(
                MetricSeries(
                    dict(sample.get("metric") or {}), [(_parse_float(ts), _parse_float(value))]
                )
            )
    elif result_type == "scalar":
        ts, value = raw_results or (0, 0)
        result.series.append(MetricSeries({}, [(_parse_float(ts), _parse_float(value))]))
    else:
        raise UpstreamResponseError(f"Loki returned unsupported result type '{result_type}'")
    return result


class LokiClient:
    def __init__(
        self,
        http: httpx2.AsyncClient,
        *,
        max_response_bytes: int,
        path_prefix: str = "",
        tenant_id: str | None = None,
    ) -> None:
        self._http = http
        self._max_bytes = max_response_bytes
        self._prefix = path_prefix.rstrip("/")
        self._headers = {"X-Scope-OrgID": tenant_id} if tenant_id else None

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        return await request_json(
            self._http,
            "GET",
            f"{self._prefix}/loki/api/v1/{path}",
            service=SERVICE_NAME,
            max_bytes=self._max_bytes,
            params=params,
            headers=self._headers,
        )

    async def query_range(
        self,
        query: str,
        *,
        start: datetime | int,
        end: datetime | int,
        limit: int,
        direction: Direction = "backward",
        step_seconds: int | None = None,
    ) -> LokiQueryResult:
        params: dict[str, Any] = {
            "query": query,
            "start": str(to_ns(start)),
            "end": str(to_ns(end)),
            "limit": str(limit),
            "direction": direction,
        }
        if step_seconds is not None:
            params["step"] = f"{step_seconds}s"
        return parse_query_response(await self._get("query_range", params), direction=direction)

    async def query_instant(self, query: str, *, at: datetime, limit: int) -> LokiQueryResult:
        params = {"query": query, "time": str(to_ns(at)), "limit": str(limit)}
        return parse_query_response(await self._get("query", params))

    async def labels(
        self, *, start: datetime, end: datetime, query: str | None = None
    ) -> list[str]:
        params = {"start": str(to_ns(start)), "end": str(to_ns(end))}
        if query:
            params["query"] = query
        return self._string_list(await self._get("labels", params))

    async def label_values(
        self, name: str, *, start: datetime, end: datetime, query: str | None = None
    ) -> list[str]:
        if not LABEL_NAME_PATTERN.fullmatch(name):
            raise ValueError(f"invalid label name '{name}'")
        params = {"start": str(to_ns(start)), "end": str(to_ns(end))}
        if query:
            params["query"] = query
        return self._string_list(await self._get(f"label/{name}/values", params))

    async def build_version(self) -> str | None:
        data = await self._get("status/buildinfo")
        return str(data.get("version")) if isinstance(data, dict) and data.get("version") else None

    @staticmethod
    def _string_list(payload: Any) -> list[str]:
        if not isinstance(payload, dict) or payload.get("status") != "success":
            raise UpstreamResponseError("Loki returned a malformed label response")
        return sorted(str(item) for item in payload.get("data") or [])
