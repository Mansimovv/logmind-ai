from datetime import UTC, datetime, timedelta

import httpx2
import pytest

from app.integrations.errors import UpstreamBadRequestError, UpstreamResponseError
from app.integrations.loki.client import LokiClient, from_ns, to_ns
from tests.helpers import MockUpstream, loki_labels, loki_matrix, loki_streams

END = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)
START = END - timedelta(hours=1)


def make_client(
    upstream: MockUpstream, *, prefix: str = "", tenant: str | None = None
) -> LokiClient:
    return LokiClient(
        upstream.client("https://loki.example.com"),
        max_response_bytes=1_000_000,
        path_prefix=prefix,
        tenant_id=tenant,
    )


def test_nanosecond_conversion_is_exact() -> None:
    moment = datetime(2026, 11, 18, 12, 0, 0, 123456, tzinfo=UTC)

    assert to_ns(moment) == 1_795_003_200_123_456_000
    assert from_ns(to_ns(moment)) == moment


async def test_query_range_sends_bounded_parameters_and_merges_streams() -> None:
    t0 = to_ns(START)
    upstream = MockUpstream(
        routes={
            "/loki/api/v1/query_range": loki_streams(
                ({"service_name": "auth"}, [(t0 + 3, "c"), (t0 + 1, "a")]),
                ({"service_name": "gateway"}, [(t0 + 2, "b")]),
            )
        }
    )

    result = await make_client(upstream, tenant="team-a").query_range(
        '{service_name=~".+"} |= "error"', start=START, end=END, limit=50
    )

    request = upstream.requests[0]
    assert dict(request.url.params) == {
        "query": '{service_name=~".+"} |= "error"',
        "start": str(to_ns(START)),
        "end": str(to_ns(END)),
        "limit": "50",
        "direction": "backward",
    }
    assert request.headers["x-scope-orgid"] == "team-a"
    assert [(r.line, r.labels["service_name"]) for r in result.records] == [
        ("c", "auth"),
        ("b", "gateway"),
        ("a", "auth"),
    ]
    assert result.bytes_processed == 1234


async def test_grafana_proxy_prefix_is_prepended() -> None:
    upstream = MockUpstream(
        routes={"/api/datasources/proxy/uid/abc/loki/api/v1/labels": loki_labels("job", "app")}
    )

    labels = await make_client(upstream, prefix="/api/datasources/proxy/uid/abc").labels(
        start=START, end=END
    )

    assert labels == ["app", "job"]


async def test_metric_query_parses_matrix() -> None:
    upstream = MockUpstream(
        routes={
            "/loki/api/v1/query_range": loki_matrix(
                ({"service_name": "auth"}, [(1.0, 3), (61.0, 7)])
            )
        }
    )

    result = await make_client(upstream).query_range(
        'sum by (service_name) (count_over_time({app="x"}[1m]))',
        start=START,
        end=END,
        limit=100,
        step_seconds=60,
    )

    assert upstream.requests[0].url.params["step"] == "60s"
    assert result.result_type == "matrix"
    assert result.series[0].labels == {"service_name": "auth"}
    assert result.series[0].points == [(1.0, 3.0), (61.0, 7.0)]


async def test_parse_errors_from_loki_are_surfaced_for_the_agent() -> None:
    upstream = MockUpstream(
        routes={
            "/loki/api/v1/query_range": httpx2.Response(
                400, text="parse error at line 1, col 15: syntax error: unexpected IDENTIFIER"
            )
        }
    )

    with pytest.raises(UpstreamBadRequestError, match="unexpected IDENTIFIER"):
        await make_client(upstream).query_range('{app="x"} | bogus', start=START, end=END, limit=10)
    assert len(upstream.requests) == 1  # client errors are not retried


async def test_label_values_rejects_unsafe_label_names_before_any_request() -> None:
    upstream = MockUpstream()

    with pytest.raises(ValueError, match="invalid label name"):
        await make_client(upstream).label_values("../../admin", start=START, end=END)
    assert upstream.requests == []


async def test_oversized_responses_are_rejected() -> None:
    upstream = MockUpstream(
        routes={"/loki/api/v1/labels": httpx2.Response(200, content=b"x" * 2_000)}
    )
    client = LokiClient(upstream.client(), max_response_bytes=1_000)

    with pytest.raises(UpstreamResponseError, match="exceeds"):
        await client.labels(start=START, end=END)
