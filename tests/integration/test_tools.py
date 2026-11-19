"""The investigation tools against an in-memory Loki (no real Loki or Grafana)."""

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.ai.providers.base import ToolCall
from app.ai.tools.context import ToolContext
from app.ai.tools.log_tools import TOOLS
from app.ai.tools.registry import ToolRegistry, fit_to_budget
from app.core.redaction import Redactor
from app.integrations.loki.client import to_ns
from app.integrations.loki.logql import QueryLimits
from app.investigations.evidence import EvidenceStore
from app.models import LokiConnection
from app.models.enums import ConnectionStatus, LokiAuthMethod, LokiMode, StepStatus
from tests.fakes import FakeLoki, fake_loki_client

NOW = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)


def at(hour: int, minute: int, second: int = 0) -> int:
    return to_ns(NOW.replace(hour=hour, minute=minute, second=second))


def scenario() -> FakeLoki:
    api = {"app": "api", "namespace": "prod", "pod": "api-1"}
    db = {"app": "db-proxy", "namespace": "prod", "pod": "dbp-1"}
    worker = {"app": "worker", "namespace": "prod", "pod": "wrk-1"}
    return FakeLoki(
        streams=[
            (
                api,
                [
                    (at(11, 10), 'level=info msg="GET /health 200"'),
                    (
                        at(11, 40),
                        (
                            'level=error msg="POST /orders failed" status=500'
                            ' request_id=req-7f3a9c err="db: connection refused"'
                        ),
                    ),
                    (
                        at(11, 40, 5),
                        (
                            'level=error msg="POST /orders failed" status=500'
                            ' request_id=req-8b21aa err="db: connection refused"'
                        ),
                    ),
                    (at(11, 41), 'level=info msg="retrying"'),
                ],
            ),
            (
                db,
                [
                    (
                        at(11, 39, 58),
                        (
                            'level=error msg="pool exhausted: too many connections"'
                            " request_id=req-7f3a9c"
                        ),
                    ),
                    (
                        at(11, 39, 59),
                        '{"level":"error","message":"ConnectionRefusedError: '
                        'connect ECONNREFUSED 10.0.0.5:5432"}',
                    ),
                ],
            ),
            (
                worker,
                [
                    (at(10, 30), 'level=error msg="job failed: TimeoutError"'),
                    (at(11, 20), 'level=info msg="job done"'),
                ],
            ),
        ]
    )


def make_connection(**overrides: Any) -> LokiConnection:
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "project_id": uuid.uuid4(),
        "name": "prod-loki",
        "mode": LokiMode.DIRECT,
        "base_url": "https://loki.example.com",
        "auth_method": LokiAuthMethod.NONE,
        "service_label": "app",
        "status": ConnectionStatus.HEALTHY,
        "is_default": True,
        "verify_tls": True,
    }
    values.update(overrides)
    return LokiConnection(**values)


def make_context(fake: FakeLoki, connection: LokiConnection | None = None) -> ToolContext:
    return ToolContext(
        connections=[connection or make_connection()],
        client_provider=lambda _conn: fake_loki_client(fake),
        evidence=EvidenceStore(Redactor()),
        limits=QueryLimits(
            max_length=2000,
            max_range=timedelta(hours=24),
            max_lookback=timedelta(days=30),
            max_entries=1000,
        ),
        default_limit=200,
        max_series=50,
        window=(NOW - timedelta(hours=1), NOW),
        clock=lambda: NOW,
    )


registry = ToolRegistry(TOOLS, max_result_chars=12_000)


async def call(ctx: ToolContext, name: str, **args: Any) -> tuple[StepStatus, dict[str, Any]]:
    execution = await registry.execute(ToolCall(id="c1", name=name, arguments=args), ctx)
    return execution.status, json.loads(execution.content)


def test_registry_exposes_the_ten_specified_tools() -> None:
    assert registry.names == sorted(
        [
            "search_logs",
            "query_logql",
            "discover_services",
            "discover_labels",
            "filter_errors",
            "compare_logs",
            "correlate_errors",
            "get_log_context",
            "analyze_errors",
            "get_connection_health",
        ]
    )
    for spec in registry.specs():
        assert spec.input_schema["type"] == "object" and "$ref" not in json.dumps(spec.input_schema)


async def test_filter_errors_groups_patterns_and_registers_evidence() -> None:
    ctx = make_context(scenario())

    status, data = await call(ctx, "filter_errors")

    assert status is StepStatus.OK
    assert data["errors"] == 4  # info lines dropped even though they matched no keyword
    api_group = next(p for p in data["patterns"] if p["service"] == "api")
    assert api_group["count"] == 2  # differing request ids normalise to one pattern
    assert all(ref in ctx.evidence for ref in api_group["refs"])
    assert ctx.queries[0].query.startswith('{app=~".+"} |~ "(?i)(error|')


async def test_search_logs_builds_escaped_logql_from_structured_arguments() -> None:
    fake = scenario()
    ctx = make_context(fake)

    status, data = await call(
        ctx, "search_logs", services=["api", "db-proxy"], any_of=["refused"], exclude=["health"]
    )

    assert status is StepStatus.OK
    assert data["query"] == '{app=~"api|db\\\\-proxy"} |~ "(?i)(refused)" !~ "(?i)(health)"'
    assert {e["service"] for e in data["entries"]} == {"api", "db-proxy"}
    assert data["returned"] == 3


@pytest.mark.parametrize(
    "query",
    [
        '{app=~".*"}',
        "{}",
        'sum(rate({app="api"}[30d]))',
        'sum(count_over_time({app="api"}[$__interval]))',
    ],
)
async def test_query_logql_rejects_unsafe_queries_without_calling_loki(query: str) -> None:
    fake = scenario()
    ctx = make_context(fake)

    status, data = await call(ctx, "query_logql", query=query)

    assert status is StepStatus.REJECTED
    assert data["error"]
    assert fake.queries == []


async def test_query_logql_metric_query_is_summarised() -> None:
    ctx = make_context(scenario())

    status, data = await call(
        ctx, "query_logql", query='sum by (app) (count_over_time({app=~".+"} |= "error" [60s]))'
    )

    assert status is StepStatus.OK
    totals = {s["labels"]["app"]: s["sum_of_points"] for s in data["series"]}
    assert totals["api"] >= 2 and totals["db-proxy"] >= 2


async def test_get_log_context_returns_neighbouring_lines_of_the_same_stream() -> None:
    ctx = make_context(scenario())
    _, errors = await call(ctx, "search_logs", services=["api"], contains=["req-7f3a9c"])
    ref = errors["entries"][0]["ref"]

    status, data = await call(ctx, "get_log_context", ref=ref, before=1, after=1)

    assert status is StepStatus.OK
    lines = [(e["line"], e.get("target", False)) for e in data["entries"]]
    assert lines[0][0] == 'level=info msg="GET /health 200"'
    assert lines[1][1] is True and "req-7f3a9c" in lines[1][0]
    assert "req-8b21aa" in lines[2][0]
    assert data["stream"] == {"namespace": "prod", "pod": "api-1", "app": "api"}


async def test_correlate_errors_follows_request_ids_across_services() -> None:
    ctx = make_context(scenario())
    _, errors = await call(ctx, "search_logs", services=["api"], contains=["req-7f3a9c"])

    status, data = await call(ctx, "correlate_errors", ref=errors["entries"][0]["ref"])

    assert status is StepStatus.OK
    assert data["mode"] == "identifier" and data["identifiers"] == ["req-7f3a9c"]
    assert data["services"] == {"db-proxy": 1, "api": 1}
    assert data["first_error"]["service"] == "db-proxy"


async def test_correlate_errors_falls_back_to_time_proximity() -> None:
    ctx = make_context(scenario())
    _, found = await call(ctx, "search_logs", services=["db-proxy"], contains=["ECONNREFUSED"])

    _status, data = await call(
        ctx, "correlate_errors", ref=found["entries"][0]["ref"], window_seconds=60
    )

    assert data["mode"] == "time_proximity"
    assert {s["service"] for s in data["related_services"]} == {"api", "db-proxy"}


async def test_compare_logs_reports_new_and_disappeared_patterns() -> None:
    ctx = make_context(scenario())

    status, data = await call(ctx, "compare_logs")

    assert status is StepStatus.OK
    assert data["incident"]["total_lines"] == 4
    assert data["baseline"]["total_lines"] == 1
    assert data["change_ratio"] == 4.0
    assert {p["service"] for p in data["new_patterns"]} == {"api", "db-proxy"}
    assert data["disappeared_patterns"][0]["service"] == "worker"


async def test_analyze_errors_reports_per_service_statistics() -> None:
    ctx = make_context(scenario())

    status, data = await call(ctx, "analyze_errors")

    assert status is StepStatus.OK
    by_service = {s["service"]: s for s in data["services"]}
    assert by_service["api"]["error_like_lines"] == 2
    assert by_service["api"]["total_lines"] == 4
    assert by_service["api"]["error_ratio"] == 0.5
    assert data["top_patterns_in_sample"]


async def test_analyze_errors_measures_trend_over_time_not_over_non_empty_buckets() -> None:
    # Loki omits empty steps from range results: a quiet first half followed by a steady error
    # rate yields only same-valued points, which must still read as an increase with a spike.
    lines = [
        (at(11, minute, second), 'level=error msg="checkout failed" err="timeout"')
        for minute in range(45, 60)
        for second in (5, 25, 45)
    ]
    ctx = make_context(FakeLoki(streams=[({"app": "api"}, lines)]))

    status, data = await call(ctx, "analyze_errors")

    assert status is StepStatus.OK
    (api,) = data["services"]
    assert api["error_like_lines"] == 45
    assert api["trend"] == "increasing"
    assert "2026-11-18T11:45:00Z" <= api["spike_started_at"] <= "2026-11-18T11:47:00Z"


async def test_discover_services_ranks_by_error_volume() -> None:
    ctx = make_context(scenario())

    _, data = await call(ctx, "discover_services")

    assert [s["name"] for s in data["services"]] == ["api", "db-proxy", "worker"]
    assert data["services"][0] == {"name": "api", "lines": 4, "error_like_lines": 2}


async def test_connection_health_reports_unreachable_loki() -> None:
    fake = scenario()
    fake.fail_with = 503
    ctx = make_context(fake)

    status, data = await call(ctx, "get_connection_health")

    assert status is StepStatus.OK
    assert data["connections"][0]["reachable"] is False


async def test_upstream_errors_and_bad_arguments_become_tool_errors() -> None:
    fake = scenario()
    ctx = make_context(fake)

    unknown_arg_status, unknown = await call(ctx, "search_logs", servics=["api"])
    bad_conn_status, bad_conn = await call(ctx, "search_logs", connection="nope")
    fake.fail_with = 502
    upstream_status, upstream = await call(ctx, "filter_errors")

    assert unknown_arg_status is StepStatus.REJECTED and "servics" in unknown["error"]
    assert bad_conn_status is StepStatus.REJECTED and "unknown connection" in bad_conn["error"]
    assert upstream_status is StepStatus.ERROR and "transient" in upstream["error"]


async def test_evidence_is_redacted_before_reaching_the_model() -> None:
    fake = FakeLoki(
        streams=[
            (
                {"app": "api"},
                [(at(11, 30), "level=error login failed password=hunter2 user=bob@example.com")],
            )
        ]
    )
    ctx = make_context(fake)

    _, data = await call(ctx, "filter_errors")

    line = data["patterns"][0]["sample"]
    assert "hunter2" not in line and "bob@example.com" not in line


def test_fit_to_budget_shrinks_lists_and_keeps_valid_json() -> None:
    payload = {"entries": [{"line": "x" * 200} for _ in range(200)], "query": "q"}

    text = fit_to_budget(payload, 5_000)

    decoded = json.loads(text)
    assert len(text) <= 5_000
    assert decoded["truncated"] and 1 <= len(decoded["entries"]) < 200
