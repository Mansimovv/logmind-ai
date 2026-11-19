import httpx2
import pytest

from app.integrations.errors import UpstreamAuthError, UpstreamUnavailableError
from app.integrations.grafana.client import GrafanaClient, loki_proxy_prefix
from tests.helpers import MockUpstream


def make_client(upstream: MockUpstream) -> GrafanaClient:
    http = upstream.client("https://grafana.example.com", Authorization="Bearer glsa_test")
    return GrafanaClient(http, max_response_bytes=1_000_000)


async def test_health_and_org_send_service_account_token() -> None:
    upstream = MockUpstream(
        routes={
            "/api/health": {"database": "ok", "version": "11.3.0"},
            "/api/org": {"id": 1, "name": "Main Org."},
        }
    )
    client = make_client(upstream)

    health = await client.health()
    org = await client.current_org()

    assert (health.version, health.database) == ("11.3.0", "ok")
    assert (org.id, org.name) == (1, "Main Org.")
    assert all(r.headers["authorization"] == "Bearer glsa_test" for r in upstream.requests)


async def test_invalid_token_raises_auth_error() -> None:
    upstream = MockUpstream(
        routes={"/api/org": httpx2.Response(401, json={"message": "invalid API key"})}
    )

    with pytest.raises(UpstreamAuthError, match="rejected the credentials"):
        await make_client(upstream).current_org()


async def test_datasource_discovery_filters_builtins_and_marks_loki() -> None:
    upstream = MockUpstream(
        routes={
            "/api/datasources": [
                {
                    "uid": "loki-prod",
                    "name": "Loki",
                    "type": "loki",
                    "isDefault": True,
                    "access": "proxy",
                },
                {"uid": "prom", "name": "Prometheus", "type": "prometheus", "isDefault": False},
                {"uid": "grafana", "name": "-- Grafana --", "type": "grafana"},
                {"name": "no uid", "type": "loki"},
            ]
        }
    )

    datasources = await make_client(upstream).list_datasources()

    assert [(d.uid, d.type, d.is_loki, d.is_default) for d in datasources] == [
        ("loki-prod", "loki", True, True),
        ("prom", "prometheus", False, False),
    ]


async def test_viewer_token_falls_back_to_frontend_settings() -> None:
    upstream = MockUpstream(
        routes={
            "/api/datasources": httpx2.Response(403, json={"message": "permission denied"}),
            "/api/frontend/settings": {
                "datasources": {
                    "Loki": {"uid": "abc", "name": "Loki", "type": "loki", "isDefault": False},
                    "-- Mixed --": {"uid": "-- Mixed --", "type": "mixed"},
                }
            },
        }
    )

    datasources = await make_client(upstream).list_datasources()

    assert [(d.uid, d.name, d.type) for d in datasources] == [("abc", "Loki", "loki")]
    assert upstream.paths() == ["/api/datasources", "/api/frontend/settings"]


async def test_server_errors_are_retried_then_reported() -> None:
    upstream = MockUpstream(routes={"/api/health": httpx2.Response(503, text="maintenance")})

    with pytest.raises(UpstreamUnavailableError, match="503"):
        await make_client(upstream).health()
    assert len(upstream.requests) == 3


def test_proxy_prefix_rejects_path_traversal_in_uid() -> None:
    assert loki_proxy_prefix("loki-prod") == "/api/datasources/proxy/uid/loki-prod"
    with pytest.raises(ValueError, match="uid"):
        loki_proxy_prefix("../../admin")
