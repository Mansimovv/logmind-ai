"""End-to-end API tests: auth, roles, tenant isolation, credential handling, connections and the
investigation lifecycle. Grafana, Loki and the AI model are mocked."""

import json
from datetime import UTC, datetime, timedelta

import httpx2
from sqlalchemy import select

from app.integrations.loki.client import to_ns
from app.investigations.runner import InvestigationRunner
from app.models import AuditLog, ConnectionSecret
from tests.api.conftest import API
from tests.factories import seed_tenant
from tests.fakes import FakeConversation, FakeProvider, text_turn, tool_turn

GRAFANA_TOKEN = "glsa_supersecretserviceaccounttoken_1234"
LOKI_TOKEN = "loki-bearer-secret-value-987"


async def test_health_endpoints(api: API) -> None:
    live = await api.client.get("/health/live")
    ready = await api.client.get("/health/ready")

    assert live.json() == {"status": "ok"}
    assert ready.status_code == 200 and ready.json()["checks"] == {"database": "ok", "redis": "ok"}
    assert live.headers["x-content-type-options"] == "nosniff" and live.headers["x-request-id"]


async def test_authentication_is_required_and_bad_logins_are_audited(api: API) -> None:
    anonymous = await api.client.get("/api/v1/projects")
    bad = await api.client.post(
        "/api/v1/auth/token", data={"username": "owner@acme.test", "password": "wrong-password"}
    )
    forged = await api.client.get("/api/v1/projects", headers={"Authorization": "Bearer not-a-jwt"})

    assert (
        anonymous.status_code == 401
        and anonymous.json()["error"]["code"] == "authentication_required"
    )
    assert bad.status_code == 401 and forged.status_code == 401
    async with api.runtime.session_factory() as session:
        actions = list(await session.scalars(select(AuditLog.action)))
    assert "auth.login_failed" in actions


async def test_roles_are_enforced(api: API) -> None:
    viewer = await api.token("viewer@acme.test")
    member = await api.token("member@acme.test")

    create = await api.client.post("/api/v1/projects", json={"name": "Payments"}, headers=viewer)
    users = await api.client.get("/api/v1/users", headers=member)
    start = await api.client.post(
        f"/api/v1/projects/{api.tenant.project.id}/investigations",
        json={"question": "Why is checkout slow?"},
        headers=viewer,
    )

    assert create.status_code == 403 and users.status_code == 403
    assert start.status_code == 403
    assert api.queue.enqueued == []


async def test_validation_errors_never_echo_submitted_values(api: API) -> None:
    owner = await api.token("owner@acme.test")

    response = await api.client.post(
        "/api/v1/users",
        json={"email": "new@example.com", "display_name": "New", "password": "pw-9chars"},
        headers=owner,
    )

    assert response.status_code == 422
    assert "pw-9chars" not in response.text
    assert response.json()["error"]["details"]["errors"][0]["location"] == ["body", "password"]


async def test_tenants_cannot_see_each_others_resources(api: API) -> None:
    other = await seed_tenant(api.runtime, slug="globex")
    intruder = await api.token(f"owner@{other.organization.slug}.test")
    project_id = api.tenant.project.id

    responses = [
        await api.client.get(f"/api/v1/projects/{project_id}", headers=intruder),
        await api.client.get(f"/api/v1/projects/{project_id}/loki-connections", headers=intruder),
        await api.client.get(f"/api/v1/loki-connections/{api.tenant.loki.id}", headers=intruder),
        await api.client.post(
            f"/api/v1/projects/{project_id}/investigations",
            json={"question": "anything wrong?"},
            headers=intruder,
        ),
    ]
    listing = await api.client.get("/api/v1/projects", headers=intruder)

    assert [r.status_code for r in responses] == [404, 404, 404, 404]
    assert [p["slug"] for p in listing.json()["items"]] == ["shop"]  # only its own project
    assert listing.json()["items"][0]["id"] == str(other.project.id)


async def test_grafana_credentials_are_encrypted_and_never_returned(api: API) -> None:
    owner = await api.token("owner@acme.test")

    created = await api.client.post(
        f"/api/v1/projects/{api.tenant.project.id}/grafana-connections",
        json={
            "name": "grafana-prod",
            "base_url": "https://grafana.example.com/",
            "token": GRAFANA_TOKEN,
        },
        headers=owner,
    )
    listed = await api.client.get(
        f"/api/v1/projects/{api.tenant.project.id}/grafana-connections", headers=owner
    )
    audit = await api.client.get("/api/v1/audit-logs", headers=owner)

    assert created.status_code == 201, created.text
    body = created.json()
    assert body["has_credentials"] is True and body["base_url"] == "https://grafana.example.com"
    for response in (created, listed, audit):
        assert GRAFANA_TOKEN not in response.text
    async with api.runtime.session_factory() as session:
        secret = await session.scalar(select(ConnectionSecret))
    assert secret is not None and GRAFANA_TOKEN.encode() not in secret.ciphertext
    decrypted = api.runtime.secret_box.decrypt_json(
        secret.ciphertext,
        associated_data=ConnectionSecret.associated_data("grafana", secret.grafana_connection_id),
    )
    assert decrypted == {"token": GRAFANA_TOKEN}


async def test_outbound_policy_blocks_internal_targets(api: API) -> None:
    owner = await api.token("owner@acme.test")

    response = await api.client.post(
        f"/api/v1/projects/{api.tenant.project.id}/grafana-connections",
        json={"name": "metadata", "base_url": "http://169.254.169.254", "token": "x"},
        headers=owner,
    )

    assert response.status_code == 422


async def test_grafana_test_and_datasource_discovery_create_proxy_loki_connections(
    api: API,
) -> None:
    owner = await api.token("owner@acme.test")
    api.upstreams.grafana.routes.update(
        {
            "/api/health": {"database": "ok", "version": "11.3.0"},
            "/api/org": {"id": 1, "name": "Main Org."},
            "/api/datasources": [
                {
                    "uid": "loki-main",
                    "name": "Loki",
                    "type": "loki",
                    "isDefault": True,
                    "access": "proxy",
                },
                {"uid": "prom", "name": "Prometheus", "type": "prometheus"},
            ],
        }
    )
    created = await api.client.post(
        f"/api/v1/projects/{api.tenant.project.id}/grafana-connections",
        json={
            "name": "grafana-prod",
            "base_url": "https://grafana.example.com",
            "token": GRAFANA_TOKEN,
        },
        headers=owner,
    )
    grafana_id = created.json()["id"]

    tested = await api.client.post(f"/api/v1/grafana-connections/{grafana_id}/test", headers=owner)
    discovered = await api.client.post(
        f"/api/v1/grafana-connections/{grafana_id}/discover-datasources", json={}, headers=owner
    )

    assert tested.json()["status"] == "healthy" and tested.json()["version"] == "11.3.0"
    assert all(
        r.headers["authorization"] == f"Bearer {GRAFANA_TOKEN}"
        for r in api.upstreams.grafana.requests
    )
    result = discovered.json()
    assert {d["uid"] for d in result["datasources"]} == {"loki-main", "prom"}
    proxy = result["created_loki_connections"][0]
    assert (
        proxy["mode"] == "grafana_proxy"
        and proxy["datasource_uid"] == "loki-main"
        and proxy["has_credentials"]
    )

    api.upstreams.loki.streams.append(
        ({"app": "api"}, [(to_ns(datetime.now(UTC) - timedelta(minutes=5)), "level=info ok")])
    )
    tested_loki = await api.client.post(
        f"/api/v1/loki-connections/{proxy['id']}/test", headers=owner
    )
    assert tested_loki.json()["status"] == "healthy", tested_loki.text


async def test_direct_loki_connection_test_and_service_discovery(api: API) -> None:
    owner = await api.token("owner@acme.test")
    now = datetime.now(UTC)
    api.upstreams.loki.streams.extend(
        [
            ({"service_name": "checkout"}, [(to_ns(now - timedelta(minutes=3)), "ok")]),
            ({"service_name": "payments"}, [(to_ns(now - timedelta(minutes=2)), "ok")]),
        ]
    )
    created = await api.client.post(
        f"/api/v1/projects/{api.tenant.project.id}/loki-connections",
        json={
            "name": "loki-direct",
            "mode": "direct",
            "base_url": "https://loki.example.com",
            "auth_method": "bearer",
            "token": LOKI_TOKEN,
        },
        headers=owner,
    )
    connection_id = created.json()["id"]

    tested = await api.client.post(f"/api/v1/loki-connections/{connection_id}/test", headers=owner)
    services = await api.client.post(
        f"/api/v1/loki-connections/{connection_id}/discover-services", headers=owner
    )

    assert created.status_code == 201 and LOKI_TOKEN not in created.text
    assert tested.json()["status"] == "healthy"
    assert services.json()["service_label"] == "service_name"
    assert sorted(s["label_value"] for s in services.json()["services"]) == ["checkout", "payments"]


async def test_investigation_lifecycle_through_the_api(api: API) -> None:
    member = await api.token("member@acme.test")
    now = datetime.now(UTC)
    api.upstreams.loki.streams.append(
        (
            {"app": "api", "pod": "api-1"},
            [
                (
                    to_ns(now - timedelta(minutes=10)),
                    'level=error msg="checkout failed: TimeoutError"',
                )
            ],
        )
    )

    started = await api.client.post(
        f"/api/v1/projects/{api.tenant.project.id}/investigations",
        json={"question": "Why does checkout fail?"},
        headers=member,
    )
    assert started.status_code == 202, started.text
    investigation_id = started.json()["id"]
    assert started.json()["status"] == "queued" and api.queue.enqueued == [
        __import__("uuid").UUID(investigation_id)
    ]

    def report(conversation: FakeConversation) -> str:
        refs = conversation.result_payloads()[0]["patterns"][0]["refs"]
        return json.dumps(
            {
                "summary": "Checkout times out.",
                "evidence_sufficient": True,
                "confidence": "medium",
                "affected_services": ["api"],
                "observations": [{"statement": "TimeoutError in api", "evidence_refs": refs}],
                "hypotheses": [],
                "unknowns": ["Which dependency is slow"],
                "recommendations": [
                    {
                        "action": "Inspect upstream latency",
                        "rationale": "timeouts",
                        "priority": "high",
                    }
                ],
            }
        )

    provider = FakeProvider([tool_turn(("filter_errors", {})), text_turn(report)])
    clients = api.client._transport.app.state.client_factory  # type: ignore[attr-defined]
    runner = InvestigationRunner(
        api.runtime, provider_factory=lambda _s, _p: provider, client_factory=clients
    )
    await runner.run(__import__("uuid").UUID(investigation_id))

    detail = await api.client.get(f"/api/v1/investigations/{investigation_id}", headers=member)
    report_response = await api.client.get(
        f"/api/v1/investigations/{investigation_id}/report", headers=member
    )
    usage = await api.client.get("/api/v1/usage", headers=member)

    assert detail.json()["status"] == "completed" and len(detail.json()["steps"]) == 3
    body = report_response.json()
    assert body["summary"] == "Checkout times out." and body["origin"] == "agent"
    assert body["evidence"][0]["line"] == 'level=error msg="checkout failed: TimeoutError"'
    assert usage.json()["investigations"] == 1 and usage.json()["totals"]["requests"] == 2


async def test_queued_investigation_can_be_cancelled(api: API) -> None:
    member = await api.token("member@acme.test")
    started = await api.client.post(
        f"/api/v1/projects/{api.tenant.project.id}/investigations",
        json={"question": "Is anything broken?"},
        headers=member,
    )

    cancelled = await api.client.post(
        f"/api/v1/investigations/{started.json()['id']}/cancel", headers=member
    )
    again = await api.client.post(
        f"/api/v1/investigations/{started.json()['id']}/cancel", headers=member
    )

    assert cancelled.json()["status"] == "cancelled"
    assert again.status_code == 422


async def test_investigation_rate_limit(api: API) -> None:
    member = await api.token("member@acme.test")
    api.runtime.settings.rate_limit_investigations_per_hour = 1
    api.runtime.settings.investigation_max_concurrent_per_org = 10
    url = f"/api/v1/projects/{api.tenant.project.id}/investigations"

    first = await api.client.post(url, json={"question": "first question"}, headers=member)
    second = await api.client.post(url, json={"question": "second question"}, headers=member)

    assert first.status_code == 202
    assert second.status_code == 429 and int(second.headers["retry-after"]) > 0


async def test_ai_config_resolution_and_budget_clamping(api: API) -> None:
    owner = await api.token("owner@acme.test")
    project_id = api.tenant.project.id

    put = await api.client.put(
        "/api/v1/ai-config",
        json={"provider": "openai", "model": "gpt-5", "max_tool_calls": 200},
        headers=owner,
    )
    effective = await api.client.get(
        f"/api/v1/projects/{project_id}/ai-config/effective", headers=owner
    )

    assert put.status_code == 200, put.text
    body = effective.json()
    assert (body["provider"], body["model"], body["source"]) == ("openai", "gpt-5", "organization")
    assert (
        body["max_tool_calls"] == api.runtime.settings.investigation_max_tool_calls
    )  # clamped to server limit


async def test_telegram_link_code_is_issued_for_self(api: API) -> None:
    member = await api.token("member@acme.test")

    own = await api.client.post(
        f"/api/v1/users/{api.tenant.member.id}/telegram-link-code", headers=member
    )
    other = await api.client.post(
        f"/api/v1/users/{api.tenant.owner.id}/telegram-link-code", headers=member
    )

    assert own.status_code == 200 and len(own.json()["code"]) == 10
    assert other.status_code == 403


async def test_openapi_documents_the_api(api: API) -> None:
    response = await api.client.get("/openapi.json")

    paths = response.json()["paths"]
    assert "/api/v1/projects/{project_id}/investigations" in paths
    assert "/api/v1/investigations/{investigation_id}/report" in paths
    assert isinstance(api.client, httpx2.AsyncClient)
