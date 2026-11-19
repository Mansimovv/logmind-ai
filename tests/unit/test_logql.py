from datetime import UTC, datetime, timedelta

import pytest

from app.integrations.loki.logql import (
    LogQLValidationError,
    QueryKind,
    QueryLimits,
    build_selector,
    clamp_limit,
    parse_time_expression,
    quote,
    regex_alternation,
    validate_logql,
    validate_time_range,
)

LIMITS = QueryLimits(
    max_length=500,
    max_range=timedelta(hours=24),
    max_lookback=timedelta(days=30),
    max_entries=1000,
)
NOW = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("query", "kind"),
    [
        ('{service_name="auth"} |= "error"', QueryKind.LOG),
        ('{app=~"api|worker", env!="dev"} | json | level="error"', QueryKind.LOG),
        ('{app="api"} |~ "status=(5..)" | line_format "{{.msg}} [x]"', QueryKind.LOG),
        ('sum by (service_name) (count_over_time({app="api"} |= "error" [5m]))', QueryKind.METRIC),
        ('rate({app="api"}[1m] offset 1h)', QueryKind.METRIC),
        ("{app=`api`} |= `timeout`", QueryKind.LOG),
    ],
)
def test_valid_queries(query: str, kind: QueryKind) -> None:
    assert validate_logql(query, LIMITS).kind is kind


@pytest.mark.parametrize(
    ("query", "message"),
    [
        ("", "empty"),
        ('|= "error"', "stream selector"),
        ("{}", "empty"),
        ('{app=""}', "positive matcher"),
        ('{app=~".*"}', "positive matcher"),
        ('{app!="api"}', "positive matcher"),
        ('{app="api"', "unclosed"),
        ('{app="api"}) ', "unbalanced"),
        ('{app="api} |= "x"', "invalid label matcher|unterminated"),
        ('{app="api"} |= "x', "unterminated"),
        ('count_over_time({app="api"}[48h])', "exceeds the maximum"),
        ('count_over_time({app="api"}[$__interval])', "template variables"),
        ('count_over_time({app="api"}[5m:1m])', "subqueries"),
        ('rate({app="api"}[1m] offset 90d)', "lookback"),
        ("{app api}", "invalid label matcher"),
        ('{app="api"}\x00', "control"),
    ],
)
def test_rejected_queries(query: str, message: str) -> None:
    with pytest.raises(LogQLValidationError, match=message):
        validate_logql(query, LIMITS)


def test_braces_and_dollars_inside_strings_are_not_structure() -> None:
    query = '{app="api"} |~ "price \\\\$[0-9]+ {x}" | line_format "{{.a}}"'

    assert validate_logql(query, LIMITS).kind is QueryKind.LOG


def test_length_limit() -> None:
    with pytest.raises(LogQLValidationError, match="maximum is 500"):
        validate_logql('{app="api"} |= "' + "x" * 600 + '"', LIMITS)


def test_time_range_clamps_future_end_and_rejects_wide_or_old_ranges() -> None:
    start, end = validate_time_range(
        NOW - timedelta(hours=1), NOW + timedelta(hours=1), now=NOW, limits=LIMITS
    )
    assert (start, end) == (NOW - timedelta(hours=1), NOW)

    with pytest.raises(LogQLValidationError, match="exceeds the maximum of 24h"):
        validate_time_range(NOW - timedelta(hours=30), NOW, now=NOW, limits=LIMITS)
    with pytest.raises(LogQLValidationError, match="lookback"):
        validate_time_range(
            NOW - timedelta(days=40), NOW - timedelta(days=39, hours=23), now=NOW, limits=LIMITS
        )
    with pytest.raises(LogQLValidationError, match="earlier than end"):
        validate_time_range(NOW, NOW - timedelta(minutes=5), now=NOW, limits=LIMITS)


def test_limit_is_capped_and_must_be_positive() -> None:
    assert clamp_limit(5000, LIMITS, default=100) == 1000
    assert clamp_limit(None, LIMITS, default=100) == 100
    with pytest.raises(LogQLValidationError):
        clamp_limit(0, LIMITS, default=100)


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("now", NOW),
        ("now-15m", NOW - timedelta(minutes=15)),
        ("now - 1h30m", NOW - timedelta(hours=1, minutes=30)),
        ("2026-11-18T10:00:00Z", datetime(2026, 11, 18, 10, 0, tzinfo=UTC)),
        ("2026-11-18T10:00:00", datetime(2026, 11, 18, 10, 0, tzinfo=UTC)),
        ("2026-11-18T14:00:00+04:00", datetime(2026, 11, 18, 10, 0, tzinfo=UTC)),
    ],
)
def test_time_expressions(expression: str, expected: datetime) -> None:
    assert parse_time_expression(expression, now=NOW) == expected


def test_invalid_time_expression() -> None:
    with pytest.raises(LogQLValidationError, match="invalid time"):
        parse_time_expression("yesterday", now=NOW)


def test_query_builders_escape_user_input() -> None:
    assert quote('say "hi"\\') == '"say \\"hi\\"\\\\"'
    assert regex_alternation(["a.b", 'c"d']) == '"(?i)(a\\\\.b|c\\"d)"'
    selector = build_selector({"service_name": 'au"th'}, {"app": ["a.b", "c"]})
    assert selector == '{service_name="au\\"th", app=~"a\\\\.b|c"}'
    validate_logql(selector, LIMITS)
    with pytest.raises(LogQLValidationError, match="invalid label name"):
        build_selector({'x"}|': "v"})
