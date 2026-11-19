from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from uuid import UUID

import httpx2
import pytest

from app.core.runtime import Runtime
from app.integrations.factory import ConnectionClientFactory
from app.main import create_app
from tests.factories import PASSWORD, Tenant, seed_tenant
from tests.fakes import FakeLoki
from tests.helpers import MockUpstream


@dataclass
class FakeQueue:
    enqueued: list[UUID] = field(default_factory=list)

    async def enqueue(self, investigation_id: UUID) -> None:
        self.enqueued.append(investigation_id)


@dataclass
class Upstreams:
    """Mock Grafana and Loki servers, dispatched by Host header (the SSRF guard pins IPs)."""

    grafana: MockUpstream = field(default_factory=MockUpstream)
    loki: FakeLoki = field(default_factory=FakeLoki)

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        host = request.headers.get("host", "")
        if host.startswith("grafana."):
            if "/api/datasources/proxy/" in request.url.path:
                return self.loki.handle(request)
            return self.grafana.handle(request)
        if host.startswith("loki."):
            return self.loki.handle(request)
        return httpx2.Response(502, text="unexpected host")


@dataclass
class API:
    client: httpx2.AsyncClient
    runtime: Runtime
    queue: FakeQueue
    upstreams: Upstreams
    tenant: Tenant

    async def token(self, email: str) -> dict[str, str]:
        response = await self.client.post(
            "/api/v1/auth/token", data={"username": email, "password": PASSWORD}
        )
        assert response.status_code == 200, response.text
        return {"Authorization": f"Bearer {response.json()['access_token']}"}


@pytest.fixture
async def api(runtime: Runtime) -> AsyncIterator[API]:
    upstreams = Upstreams()

    async def resolver(host: str, port: int) -> list[str]:
        return ["93.184.216.34"]

    clients = ConnectionClientFactory(
        runtime.settings,
        runtime.outbound_policy,
        runtime.secret_box,
        transport=httpx2.MockTransport(upstreams.handle),
        resolver=resolver,
    )
    queue = FakeQueue()
    app = create_app(runtime=runtime, queue=queue, client_factory=clients)
    tenant = await seed_tenant(runtime)
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        yield API(client, runtime, queue, upstreams, tenant)
