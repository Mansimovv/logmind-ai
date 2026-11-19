"""The investigation tools. All are read-only: they only issue Loki read APIs (query, labels,
label values) through validated, bounded queries. Log lines enter the evidence store (redacted)
before anything is returned to the model, and results are summarised rather than dumped."""

from __future__ import annotations

import statistics
import time
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.ai.tools.context import ToolContext, ToolInputError
from app.ai.tools.registry import Tool, ToolOutput
from app.integrations.errors import IntegrationError
from app.integrations.loki.client import LABEL_NAME_PATTERN, MetricSeries, from_ns
from app.integrations.loki.labels import NON_INDEX_LABEL_HINTS, STREAM_IDENTITY_LABELS
from app.integrations.loki.logql import (
    QueryKind,
    build_selector,
    clamp_limit,
    metric_step_seconds,
    quote,
    regex_alternation,
    validate_time_range,
)
from app.investigations.evidence import EvidenceItem
from app.investigations.processing import (
    LogGroup,
    extract_correlation_ids,
    extract_status_code,
    group_entries,
)
from app.models import LokiConnection

ERROR_LINE_FILTER = "|~ " + quote(
    r"(?i)(error|exception|fatal|panic|critical|traceback|failed|failure|timed? ?out|refused"
    r"|denied|unavailable|\b5\d\d\b)"
)
_LINE_CHARS = 500
_SAMPLE_CHARS = 300
_MAX_ENTRIES_SHOWN = 40
_MAX_GROUPS_SHOWN = 15
_MAX_SERVICES_SHOWN = 200
_MAX_POINTS_SHOWN = 12
_CONTEXT_SPAN = timedelta(hours=1)

Term = Annotated[str, Field(min_length=1, max_length=200)]
ServiceName = Annotated[str, Field(min_length=1, max_length=200)]
TIME_HELP = (
    "ISO-8601 (2026-01-31T14:05:00Z) or relative ('now-2h'). Defaults to the investigation window."
)
CONNECTION_HELP = "Loki connection id or name. Defaults to the project's default connection."


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _Scoped(_Args):
    connection: str | None = Field(default=None, description=CONNECTION_HELP)
    start: str | None = Field(default=None, description=TIME_HELP)
    end: str | None = Field(default=None, description=TIME_HELP)


# --- formatting helpers -------------------------------------------------------------------
def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _iso_seconds(epoch_seconds: float) -> str:
    return _iso(datetime.fromtimestamp(epoch_seconds, UTC))


def _entry(item: EvidenceItem, *, target: bool = False) -> dict[str, Any]:
    data: dict[str, Any] = {
        "ref": item.ref,
        "ts": _iso(item.timestamp),
        "service": item.service,
        "level": item.level,
        "line": item.line[:_LINE_CHARS],
    }
    if target:
        data["target"] = True
    return data


def _group(group: LogGroup) -> dict[str, Any]:
    return {
        "service": group.service,
        "level": group.level,
        "exception": group.exception,
        "count": group.count,
        "first": _iso(from_ns(group.first_ns)),
        "last": _iso(from_ns(group.last_ns)),
        "refs": group.refs,
        "sample": group.sample_line[:_SAMPLE_CHARS],
    }


def _streams(items: list[EvidenceItem]) -> list[dict[str, str]]:
    seen: list[dict[str, str]] = []
    for item in items:
        if item.labels not in seen:
            seen.append(item.labels)
        if len(seen) >= 10:
            break
    return seen


def _is_relevant_error(item: EvidenceItem, *, include_warnings: bool) -> bool:
    status = extract_status_code(item.line)
    if item.exception or (status is not None and status >= 500):
        return True
    if item.level in ("debug", "info"):
        return False
    return include_warnings or item.level != "warn"


async def _selector(ctx: ToolContext, connection: LokiConnection, services: list[str]) -> str:
    label = await ctx.require_service_label(connection)
    if not services:
        return f'{{{label}=~".+"}}'
    if len(services) == 1:
        return build_selector({label: services[0]})
    return build_selector({}, {label: services})


def _line_filters(contains: list[str], any_of: list[str], exclude: list[str]) -> str:
    parts = [f"|~ {regex_alternation([term])}" for term in contains]
    if any_of:
        parts.append(f"|~ {regex_alternation(any_of)}")
    if exclude:
        parts.append(f"!~ {regex_alternation(exclude)}")
    return " ".join(parts)


def _seconds(delta: timedelta) -> str:
    return f"{max(1, int(delta.total_seconds()))}s"


def _summarize_series(series: MetricSeries) -> dict[str, Any]:
    points = series.points
    if not points:
        return {"labels": series.labels, "points": 0}
    peak_ts, peak = max(points, key=lambda p: p[1])
    first_nonzero = next((ts for ts, value in points if value > 0), None)
    stride = max(1, len(points) // _MAX_POINTS_SHOWN)
    return {
        "labels": series.labels,
        "points": len(points),
        "sum_of_points": round(sum(v for _, v in points), 3),
        "max": round(peak, 3),
        "max_at": _iso_seconds(peak_ts),
        "first_nonzero_at": _iso_seconds(first_nonzero) if first_nonzero is not None else None,
        "last": round(points[-1][1], 3),
        "samples": [[_iso_seconds(ts), round(v, 3)] for ts, v in points[::stride]],
    }


def _densify(
    points: list[tuple[float, float]], start: datetime, end: datetime, step: int
) -> list[tuple[float, float]]:
    """Loki omits empty steps from range results. Restore them as zeros on the query's step grid
    so trends and spikes are measured over time, not over the non-empty buckets only."""
    origin = start.timestamp()
    values = [0.0] * (int((end.timestamp() - origin) // step) + 1)
    for ts, value in points:
        index = round((ts - origin) / step)
        if 0 <= index < len(values):
            values[index] = value
    return [(origin + index * step, value) for index, value in enumerate(values)]


def _spike_start(points: list[tuple[float, float]]) -> str | None:
    """First bucket clearly above the series' usual level (3x the median and at least 3)."""
    if len(points) < 4:
        return None
    baseline = statistics.median(v for _, v in points)
    threshold = max(3.0, baseline * 3)
    return next((_iso_seconds(ts) for ts, v in points if v >= threshold), None)


def _trend(points: list[tuple[float, float]]) -> str:
    if len(points) < 4:
        return "insufficient data"
    half = len(points) // 2
    first, second = sum(v for _, v in points[:half]), sum(v for _, v in points[half:])
    if first == 0 and second == 0:
        return "none"
    if first == 0 or second / max(first, 1e-9) >= 1.5:
        return "increasing"
    if second / first <= 0.67:
        return "decreasing"
    return "stable"


# --- discover_services -----------------------------------------------------------------------
class DiscoverServicesArgs(_Args):
    connection: str | None = Field(default=None, description=CONNECTION_HELP)
    include_volume: bool = Field(
        default=True, description="Also count log lines and error-like lines per service."
    )


async def discover_services(ctx: ToolContext, args: DiscoverServicesArgs) -> ToolOutput:
    connection = ctx.connection(args.connection)
    label = await ctx.require_service_label(connection)
    start, end = ctx.window
    names = await ctx.client(connection).label_values(label, start=start, end=end)
    services: dict[str, dict[str, Any]] = {name: {"name": name} for name in names}
    if args.include_volume and names:
        duration = _seconds(end - start)
        base = f'{{{label}=~".+"}}'
        for key, query in (
            ("lines", f"sum by ({label}) (count_over_time({base} [{duration}]))"),
            (
                "error_like_lines",
                f"sum by ({label}) (count_over_time({base} {ERROR_LINE_FILTER} [{duration}]))",
            ),
        ):
            result = await ctx.query_instant(
                connection, ctx.validate(query, expect=QueryKind.METRIC), at=end
            )
            for series in result.series:
                name = series.labels.get(label)
                if name in services and series.points:
                    services[name][key] = int(series.points[-1][1])
    ranked = sorted(
        services.values(),
        key=lambda s: (-s.get("error_like_lines", 0), -s.get("lines", 0), s["name"]),
    )
    return ToolOutput(
        data={
            "connection": connection.name,
            "service_label": label,
            "window": [_iso(start), _iso(end)],
            "service_count": len(ranked),
            "services": ranked[:_MAX_SERVICES_SHOWN],
        },
        summary=f"{len(ranked)} services via label '{label}' on {connection.name}",
    )


# --- discover_labels -------------------------------------------------------------------------
class DiscoverLabelsArgs(_Args):
    connection: str | None = Field(default=None, description=CONNECTION_HELP)
    label: str | None = Field(
        default=None,
        max_length=128,
        description="Return values of this label instead of label names.",
    )
    selector: str | None = Field(
        default=None,
        max_length=500,
        description='Optional stream selector to scope the lookup, e.g. {namespace="prod"}.',
    )


async def discover_labels(ctx: ToolContext, args: DiscoverLabelsArgs) -> ToolOutput:
    connection = ctx.connection(args.connection)
    start, end = ctx.window
    selector = None
    if args.selector:
        selector = args.selector.strip()
        if not (selector.startswith("{") and selector.endswith("}")):
            raise ToolInputError('selector must be a bare stream selector such as {app="api"}')
        ctx.validate(selector, expect=QueryKind.LOG)
    client = ctx.client(connection)
    if args.label:
        if not LABEL_NAME_PATTERN.fullmatch(args.label):
            raise ToolInputError(f"invalid label name '{args.label[:64]}'")
        values = await client.label_values(args.label, start=start, end=end, query=selector)
        return ToolOutput(
            data={
                "label": args.label,
                "value_count": len(values),
                "values": values[:_MAX_SERVICES_SHOWN],
            },
            summary=f"{len(values)} values for label '{args.label}'",
        )
    labels = await client.labels(start=start, end=end, query=selector)
    return ToolOutput(
        data={"labels": labels, "service_label": await ctx.service_label(connection)},
        summary=f"{len(labels)} labels on {connection.name}",
    )


# --- search_logs -----------------------------------------------------------------------------
class SearchLogsArgs(_Scoped):
    services: list[ServiceName] = Field(
        default_factory=list, max_length=20, description="Services to search; empty means all."
    )
    contains: list[Term] = Field(
        default_factory=list,
        max_length=10,
        description="Every term must appear (case-insensitive).",
    )
    any_of: list[Term] = Field(
        default_factory=list,
        max_length=20,
        description="At least one term must appear (case-insensitive).",
    )
    exclude: list[Term] = Field(
        default_factory=list, max_length=10, description="Drop lines containing any of these terms."
    )
    limit: int | None = Field(default=None, ge=1, description="Maximum entries to fetch.")
    direction: Literal["backward", "forward"] = Field(
        default="backward", description="backward returns newest first."
    )


async def _run_log_query(
    ctx: ToolContext,
    connection: LokiConnection,
    query: str,
    *,
    start: datetime,
    end: datetime,
    limit: int,
    direction: Literal["backward", "forward"],
) -> dict[str, Any]:
    validated = ctx.validate(query, expect=QueryKind.LOG)
    result = await ctx.query_range(
        connection, validated, start=start, end=end, limit=limit, direction=direction
    )
    items = ctx.register(connection, result.records)
    return {
        "query": validated.text,
        "window": [_iso(start), _iso(end)],
        "returned": len(items),
        "limit_reached": len(result.records) >= limit,
        "entries": [_entry(item) for item in items[:_MAX_ENTRIES_SHOWN]],
        "patterns": [_group(g) for g in group_entries(items)[:10]],
        "streams": _streams(items),
    }


async def search_logs(ctx: ToolContext, args: SearchLogsArgs) -> ToolOutput:
    connection = ctx.connection(args.connection)
    start, end = ctx.time_range(args.start, args.end)
    query = " ".join(
        part
        for part in (
            await _selector(ctx, connection, args.services),
            _line_filters(args.contains, args.any_of, args.exclude),
        )
        if part
    )
    limit = clamp_limit(args.limit, ctx.limits, ctx.default_limit)
    data = await _run_log_query(
        ctx, connection, query, start=start, end=end, limit=limit, direction=args.direction
    )
    return ToolOutput(data=data, summary=f"{data['returned']} entries for {data['query']}")


# --- query_logql -----------------------------------------------------------------------------
class QueryLogQLArgs(_Scoped):
    query: str = Field(
        min_length=3,
        max_length=2000,
        description=(
            'A LogQL log query ({app="api"} |= "timeout") or metric query '
            '(sum by (app) (count_over_time({app=~".+"} |= "error" [5m]))). Must start '
            "from a concrete stream selector; Grafana template variables are not allowed."
        ),
    )
    limit: int | None = Field(default=None, ge=1, description="Maximum entries for log queries.")
    direction: Literal["backward", "forward"] = "backward"


async def query_logql(ctx: ToolContext, args: QueryLogQLArgs) -> ToolOutput:
    connection = ctx.connection(args.connection)
    start, end = ctx.time_range(args.start, args.end)
    validated = ctx.validate(args.query)
    if validated.kind is QueryKind.LOG:
        limit = clamp_limit(args.limit, ctx.limits, ctx.default_limit)
        data = await _run_log_query(
            ctx,
            connection,
            validated.text,
            start=start,
            end=end,
            limit=limit,
            direction=args.direction,
        )
        return ToolOutput(data=data, summary=f"{data['returned']} entries for {validated.text}")
    step = metric_step_seconds(start, end, 100)
    result = await ctx.query_range(
        connection, validated, start=start, end=end, limit=ctx.max_series, step_seconds=step
    )
    series = sorted(result.series, key=lambda s: -sum(v for _, v in s.points))
    return ToolOutput(
        data={
            "query": validated.text,
            "window": [_iso(start), _iso(end)],
            "step_seconds": step,
            "series_count": len(series),
            "series": [_summarize_series(s) for s in series[: ctx.max_series]],
        },
        summary=f"{len(series)} series for {validated.text}",
    )


# --- filter_errors ---------------------------------------------------------------------------
class FilterErrorsArgs(_Scoped):
    services: list[ServiceName] = Field(
        default_factory=list, max_length=20, description="Services to scan; empty means all."
    )
    contains: list[Term] = Field(
        default_factory=list, max_length=10, description="Only errors containing every term."
    )
    include_warnings: bool = Field(default=False, description="Also keep warning-level lines.")
    limit: int | None = Field(default=None, ge=1, description="Maximum entries to scan.")


async def filter_errors(ctx: ToolContext, args: FilterErrorsArgs) -> ToolOutput:
    connection = ctx.connection(args.connection)
    start, end = ctx.time_range(args.start, args.end)
    query = " ".join(
        part
        for part in (
            await _selector(ctx, connection, args.services),
            ERROR_LINE_FILTER,
            _line_filters(args.contains, [], []),
        )
        if part
    )
    limit = clamp_limit(args.limit, ctx.limits, max(ctx.default_limit, 300))
    validated = ctx.validate(query, expect=QueryKind.LOG)
    result = await ctx.query_range(connection, validated, start=start, end=end, limit=limit)
    items = ctx.register(connection, result.records)
    errors = [
        item for item in items if _is_relevant_error(item, include_warnings=args.include_warnings)
    ]
    groups = group_entries(errors)
    return ToolOutput(
        data={
            "query": validated.text,
            "window": [_iso(start), _iso(end)],
            "scanned": len(items),
            "limit_reached": len(result.records) >= limit,
            "errors": len(errors),
            "distinct_patterns": len(groups),
            "patterns": [_group(g) for g in groups[:_MAX_GROUPS_SHOWN]],
        },
        summary=f"{len(errors)} errors in {len(groups)} patterns",
    )


# --- analyze_errors --------------------------------------------------------------------------
class AnalyzeErrorsArgs(_Scoped):
    services: list[ServiceName] = Field(
        default_factory=list, max_length=20, description="Services to analyse; empty means all."
    )


async def analyze_errors(ctx: ToolContext, args: AnalyzeErrorsArgs) -> ToolOutput:
    connection = ctx.connection(args.connection)
    label = await ctx.require_service_label(connection)
    start, end = ctx.time_range(args.start, args.end)
    selector = await _selector(ctx, connection, args.services)
    step = max(60, metric_step_seconds(start, end, 60))
    rate_query = ctx.validate(
        f"sum by ({label}) (count_over_time({selector} {ERROR_LINE_FILTER} [{step}s]))",
        expect=QueryKind.METRIC,
    )
    volume_query = ctx.validate(
        f"sum by ({label}) (count_over_time({selector} [{_seconds(end - start)}]))",
        expect=QueryKind.METRIC,
    )
    rates = await ctx.query_range(
        connection, rate_query, start=start, end=end, limit=ctx.max_series, step_seconds=step
    )
    volumes = await ctx.query_instant(connection, volume_query, at=end)
    volume_by_service = {s.labels.get(label): s.points[-1][1] for s in volumes.series if s.points}

    per_service: list[dict[str, Any]] = []
    for series in rates.series:
        name = series.labels.get(label)
        total = sum(v for _, v in series.points)
        lines = volume_by_service.get(name)
        peak = max(series.points, key=lambda p: p[1]) if series.points else None
        timeline = _densify(series.points, start, end, step)
        per_service.append(
            {
                "service": name,
                "error_like_lines": int(total),
                "total_lines": int(lines) if lines is not None else None,
                "error_ratio": round(total / lines, 4) if lines else None,
                "peak_per_bucket": int(peak[1]) if peak else 0,
                "peak_at": _iso_seconds(peak[0]) if peak else None,
                "spike_started_at": _spike_start(timeline),
                "trend": _trend(timeline),
            }
        )
    per_service.sort(key=lambda s: -s["error_like_lines"])

    sample_query = ctx.validate(f"{selector} {ERROR_LINE_FILTER}", expect=QueryKind.LOG)
    samples = await ctx.query_range(
        connection, sample_query, start=start, end=end, limit=min(300, ctx.limits.max_entries)
    )
    errors = [
        i
        for i in ctx.register(connection, samples.records)
        if _is_relevant_error(i, include_warnings=False)
    ]
    groups = group_entries(errors)
    return ToolOutput(
        data={
            "window": [_iso(start), _iso(end)],
            "bucket_seconds": step,
            "services": per_service[:50],
            "top_patterns_in_sample": [_group(g) for g in groups[:10]],
            "sampled_errors": len(errors),
            "note": (
                "error_like_lines counts lines matching an error keyword filter; patterns come"
                " from a sample."
            ),
        },
        summary=f"error statistics for {len(per_service)} services, {len(groups)} sampled patterns",
    )


# --- compare_logs ----------------------------------------------------------------------------
class CompareLogsArgs(_Scoped):
    services: list[ServiceName] = Field(
        default_factory=list, max_length=20, description="Services to compare; empty means all."
    )
    query: str | None = Field(
        default=None,
        max_length=2000,
        description="Optional LogQL log query to compare instead of services.",
    )
    errors_only: bool = Field(
        default=True, description="Compare only error-like lines (ignored when query is set)."
    )
    baseline_start: str | None = Field(
        default=None,
        description="Baseline window start. Defaults to the equally long window before start.",
    )
    baseline_end: str | None = Field(
        default=None, description="Baseline window end. Defaults to start."
    )


async def compare_logs(ctx: ToolContext, args: CompareLogsArgs) -> ToolOutput:
    connection = ctx.connection(args.connection)
    start, end = ctx.time_range(args.start, args.end)
    now = ctx.clock()
    if args.baseline_start or args.baseline_end:
        base_start, base_end = ctx.time_range(
            args.baseline_start or args.start, args.baseline_end or _iso(start)
        )
    else:
        base_start, base_end = validate_time_range(
            start - (end - start), start, now=now, limits=ctx.limits
        )
    if args.query:
        log_query = ctx.validate(args.query, expect=QueryKind.LOG).text
    else:
        selector = await _selector(ctx, connection, args.services)
        log_query = f"{selector} {ERROR_LINE_FILTER}" if args.errors_only else selector

    windows = {"incident": (start, end), "baseline": (base_start, base_end)}
    summary: dict[str, Any] = {}
    grouped: dict[str, dict[str, LogGroup]] = {}
    limit = min(300, ctx.limits.max_entries)
    for name, (w_start, w_end) in windows.items():
        count_query = ctx.validate(
            f"sum(count_over_time({log_query} [{_seconds(w_end - w_start)}]))",
            expect=QueryKind.METRIC,
        )
        counted = await ctx.query_instant(connection, count_query, at=w_end)
        total = (
            int(counted.series[0].points[-1][1])
            if counted.series and counted.series[0].points
            else 0
        )
        sample = await ctx.query_range(
            connection,
            ctx.validate(log_query, expect=QueryKind.LOG),
            start=w_start,
            end=w_end,
            limit=limit,
        )
        items = ctx.register(connection, sample.records)
        grouped[name] = {g.signature: g for g in group_entries(items)}
        summary[name] = {
            "window": [_iso(w_start), _iso(w_end)],
            "total_lines": total,
            "sampled": len(items),
        }

    incident, baseline = grouped["incident"], grouped["baseline"]
    base_total = summary["baseline"]["total_lines"]
    inc_total = summary["incident"]["total_lines"]
    new = [incident[s] for s in incident if s not in baseline]
    gone = [baseline[s] for s in baseline if s not in incident]
    persisting = [
        {**_group(incident[s]), "baseline_sample_count": baseline[s].count}
        for s in incident
        if s in baseline
    ]
    return ToolOutput(
        data={
            "query": log_query,
            **summary,
            "change_ratio": round(inc_total / base_total, 3) if base_total else None,
            "new_patterns": [
                _group(g) for g in sorted(new, key=lambda g: -g.count)[:_MAX_GROUPS_SHOWN]
            ],
            "disappeared_patterns": [_group(g) for g in sorted(gone, key=lambda g: -g.count)[:5]],
            "persisting_patterns": sorted(persisting, key=lambda g: -g["count"])[:10],
            "note": "total_lines are exact counts; pattern counts come from samples of up to "
            f"{limit} lines per window.",
        },
        summary=f"incident {inc_total} vs baseline {base_total} lines; {len(new)} new patterns",
    )


# --- correlate_errors ------------------------------------------------------------------------
class CorrelateErrorsArgs(_Args):
    connection: str | None = Field(default=None, description=CONNECTION_HELP)
    identifier: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z0-9\-_.:]{4,128}$",
        description="A trace, request or correlation id to follow across services.",
    )
    ref: str | None = Field(
        default=None,
        pattern=r"^[Ee]\d{1,5}$",
        description=(
            "An evidence reference. Its ids are followed; without ids, errors near its timestamp"
            " are correlated."
        ),
    )
    window_seconds: int = Field(
        default=300, ge=10, le=3600, description="Half-width of the time-proximity window."
    )

    @model_validator(mode="after")
    def _need_one(self) -> Self:
        if not self.identifier and not self.ref:
            raise ValueError("provide identifier or ref")
        return self


async def correlate_errors(ctx: ToolContext, args: CorrelateErrorsArgs) -> ToolOutput:
    item = ctx.evidence.get(args.ref) if args.ref else None
    if args.ref and item is None:
        raise ToolInputError(f"unknown evidence reference '{args.ref}'")
    connection = (
        ctx.connection(args.connection)
        if args.connection or item is None
        else ctx.connection_by_id(item.connection_id)
    )
    label = await ctx.require_service_label(connection)
    now = ctx.clock()
    ids = (
        [args.identifier]
        if args.identifier
        else [v for _, v in extract_correlation_ids(item.line, item.labels)][:3]
        if item
        else []
    )

    if ids:
        if item is not None:
            start, end = validate_time_range(
                item.timestamp - _CONTEXT_SPAN,
                item.timestamp + _CONTEXT_SPAN,
                now=now,
                limits=ctx.limits,
            )
        else:
            start, end = ctx.window
        timeline: list[EvidenceItem] = []
        for identifier in ids:
            query = ctx.validate(f'{{{label}=~".+"}} |= {quote(identifier)}', expect=QueryKind.LOG)
            result = await ctx.query_range(
                connection, query, start=start, end=end, limit=200, direction="forward"
            )
            timeline.extend(ctx.register(connection, result.records))
        timeline.sort(key=lambda i: i.timestamp_ns)
        services: dict[str, int] = {}
        for entry in timeline:
            services[entry.service or "unknown"] = services.get(entry.service or "unknown", 0) + 1
        first_error = next(
            (e for e in timeline if _is_relevant_error(e, include_warnings=False)), None
        )
        return ToolOutput(
            data={
                "mode": "identifier",
                "identifiers": ids,
                "window": [_iso(start), _iso(end)],
                "services": services,
                "first_error": _entry(first_error) if first_error else None,
                "timeline": [
                    _entry(e, target=item is not None and e.ref == item.ref) for e in timeline[:60]
                ],
            },
            summary=f"{len(timeline)} entries across {len(services)} services for {len(ids)} ids",
        )

    if item is None:  # unreachable: the arguments require identifier or ref
        raise ToolInputError("provide identifier or ref")
    window = timedelta(seconds=args.window_seconds)
    start, end = validate_time_range(
        item.timestamp - window, item.timestamp + window, now=now, limits=ctx.limits
    )
    query = ctx.validate(f'{{{label}=~".+"}} {ERROR_LINE_FILTER}', expect=QueryKind.LOG)
    result = await ctx.query_range(
        connection, query, start=start, end=end, limit=min(300, ctx.limits.max_entries)
    )
    errors = [
        e
        for e in ctx.register(connection, result.records)
        if e.ref != item.ref and _is_relevant_error(e, include_warnings=False)
    ]
    by_service: dict[str, list[EvidenceItem]] = {}
    for entry in errors:
        by_service.setdefault(entry.service or "unknown", []).append(entry)
    related = [
        {
            "service": service,
            "errors": len(entries),
            "first": _iso(min(e.timestamp for e in entries)),
            "patterns": [_group(g) for g in group_entries(entries)[:3]],
        }
        for service, entries in sorted(
            by_service.items(), key=lambda kv: min(e.timestamp_ns for e in kv[1])
        )
    ]
    return ToolOutput(
        data={
            "mode": "time_proximity",
            "note": "no correlation ids found in the entry; showing errors near its timestamp",
            "anchor": _entry(item, target=True),
            "window": [_iso(start), _iso(end)],
            "related_services": related[:20],
        },
        summary=f"{len(errors)} nearby errors in {len(related)} services around {item.ref}",
    )


# --- get_log_context -------------------------------------------------------------------------
class GetLogContextArgs(_Args):
    ref: str = Field(
        pattern=r"^[Ee]\d{1,5}$", description="Evidence reference of the entry, e.g. E12."
    )
    before: int = Field(default=10, ge=0, le=50, description="Lines before the entry.")
    after: int = Field(default=10, ge=0, le=50, description="Lines after the entry.")


async def get_log_context(ctx: ToolContext, args: GetLogContextArgs) -> ToolOutput:
    item = ctx.evidence.get(args.ref)
    if item is None:
        raise ToolInputError(f"unknown evidence reference '{args.ref}'")
    connection = ctx.connection_by_id(item.connection_id)
    matchers = {name: value for name in STREAM_IDENTITY_LABELS if (value := item.labels.get(name))}
    if not matchers:
        matchers = {
            k: v
            for k, v in item.labels.items()
            if k not in NON_INDEX_LABEL_HINTS and LABEL_NAME_PATTERN.fullmatch(k) and v
        }
    if not matchers:
        raise ToolInputError("the entry has no stream labels to select its stream by")
    selector = ctx.validate(build_selector(matchers), expect=QueryKind.LOG)
    now = ctx.clock()
    start, end = validate_time_range(
        item.timestamp - _CONTEXT_SPAN, item.timestamp + _CONTEXT_SPAN, now=now, limits=ctx.limits
    )
    collected: dict[str, EvidenceItem] = {}
    if args.before:
        before = await ctx.query_range(
            connection,
            selector,
            start=start,
            end=end,
            end_ns=item.timestamp_ns + 1,
            limit=args.before + 1,
        )
        collected.update({i.ref: i for i in ctx.register(connection, before.records)})
    if args.after:
        after = await ctx.query_range(
            connection,
            selector,
            start=start,
            end=end,
            start_ns=item.timestamp_ns,
            limit=args.after + 1,
            direction="forward",
        )
        collected.update({i.ref: i for i in ctx.register(connection, after.records)})
    collected[item.ref] = item
    lines = sorted(collected.values(), key=lambda i: (i.timestamp_ns, int(i.ref[1:])))
    return ToolOutput(
        data={
            "stream": matchers,
            "entries": [_entry(i, target=i.ref == item.ref) for i in lines],
        },
        summary=f"{len(lines) - 1} context lines around {item.ref}",
    )


# --- get_connection_health -------------------------------------------------------------------
class ConnectionHealthArgs(_Args):
    connection: str | None = Field(
        default=None, description="Connection id or name; omit to check all project connections."
    )


async def get_connection_health(ctx: ToolContext, args: ConnectionHealthArgs) -> ToolOutput:
    connections = [ctx.connection(args.connection)] if args.connection else ctx.connections
    now = ctx.clock()
    results = []
    for connection in connections:
        started = time.monotonic()
        entry: dict[str, Any] = {
            "id": str(connection.id),
            "name": connection.name,
            "mode": connection.mode.value,
            "stored_status": connection.status.value,
            "last_checked_at": _iso(connection.last_checked_at)
            if connection.last_checked_at
            else None,
        }
        try:
            labels = await ctx.client(connection).labels(start=now - timedelta(minutes=15), end=now)
        except (IntegrationError, ToolInputError) as exc:
            entry.update(
                reachable=False,
                error=exc.message if isinstance(exc, IntegrationError) else str(exc),
            )
        else:
            entry.update(reachable=True, labels_last_15m=len(labels))
        entry["latency_ms"] = int((time.monotonic() - started) * 1000)
        results.append(entry)
    healthy = sum(1 for r in results if r.get("reachable"))
    return ToolOutput(
        data={"connections": results}, summary=f"{healthy}/{len(results)} connections reachable"
    )


TOOLS: list[Tool] = [
    Tool(
        "discover_services",
        (
            "List the services emitting logs in the investigation window, with log and error-like"
            " line volume per service. Start here when the question does not name a service."
        ),
        DiscoverServicesArgs,
        discover_services,
    ),
    Tool(
        "discover_labels",
        (
            "List Loki label names, or the values of one label, optionally scoped by a stream"
            " selector. Use it to learn how streams are labelled before writing LogQL."
        ),
        DiscoverLabelsArgs,
        discover_labels,
    ),
    Tool(
        "search_logs",
        (
            "Search log lines by service and keywords without writing LogQL. Returns entries with"
            " evidence references and grouped patterns."
        ),
        SearchLogsArgs,
        search_logs,
    ),
    Tool(
        "query_logql",
        (
            "Run a validated, read-only LogQL log or metric query. Use for parsers (| json, |"
            " logfmt), label filters, or aggregations the other tools do not cover."
        ),
        QueryLogQLArgs,
        query_logql,
    ),
    Tool(
        "filter_errors",
        (
            "Fetch error-like lines (errors, exceptions, fatal, 5xx, timeouts) and group them into"
            " distinct patterns with counts and first/last occurrence."
        ),
        FilterErrorsArgs,
        filter_errors,
    ),
    Tool(
        "analyze_errors",
        (
            "Error statistics per service over time: counts, error ratio, peak bucket, when a"
            " spike started and the trend, plus the top patterns in a sample."
        ),
        AnalyzeErrorsArgs,
        analyze_errors,
    ),
    Tool(
        "compare_logs",
        (
            "Compare an incident window with a baseline window: exact line totals, change ratio,"
            " and patterns that are new, persisting or gone."
        ),
        CompareLogsArgs,
        compare_logs,
    ),
    Tool(
        "correlate_errors",
        (
            "Follow a trace/request/correlation id across services, or (given only an evidence ref"
            " without ids) find errors in other services close to that entry's time."
        ),
        CorrelateErrorsArgs,
        correlate_errors,
    ),
    Tool(
        "get_log_context",
        (
            "Fetch the lines before and after one evidence entry in the same stream, e.g. to see"
            " what preceded an exception."
        ),
        GetLogContextArgs,
        get_log_context,
    ),
    Tool(
        "get_connection_health",
        (
            "Check that the project's Loki connections are reachable. Use when queries fail or"
            " return nothing unexpectedly."
        ),
        ConnectionHealthArgs,
        get_connection_health,
    ),
]
