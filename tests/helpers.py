"""Shared test helpers: a scriptable mock HTTP server for Grafana/Loki."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx2

from app.integrations.http import build_http_client
from app.integrations.url_safety import OutboundPolicy

Handler = Callable[[httpx2.Request], httpx2.Response]


@dataclass
class MockUpstream:
    """Routes requests by path to handlers and records every request it receives."""

    routes: dict[str, Handler | httpx2.Response | Any] = field(default_factory=dict)
    requests: list[httpx2.Request] = field(default_factory=list)

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        route = self.routes.get(request.url.path)
        if route is None:
            return httpx2.Response(404, text="not found")
        if callable(route):
            return route(request)
        if isinstance(route, httpx2.Response):
            return route
        return httpx2.Response(200, json=route)

    def transport(self) -> httpx2.MockTransport:
        return httpx2.MockTransport(self.handle)

    def client(
        self, base_url: str = "https://upstream.example.com", **headers: str
    ) -> httpx2.AsyncClient:
        async def resolver(host: str, port: int) -> list[str]:
            return ["93.184.216.34"]

        return build_http_client(
            base_url=base_url,
            policy=OutboundPolicy(),
            timeout=5,
            headers=headers,
            transport=self.transport(),
            resolver=resolver,
        )

    def paths(self) -> list[str]:
        return [r.url.path for r in self.requests]


def loki_streams(*streams: tuple[dict[str, str], list[tuple[int, str]]]) -> dict[str, Any]:
    return {
        "status": "success",
        "data": {
            "resultType": "streams",
            "result": [
                {"stream": labels, "values": [[str(ts), line] for ts, line in values]}
                for labels, values in streams
            ],
            "stats": {"summary": {"totalBytesProcessed": 1234}},
        },
    }


def loki_matrix(*series: tuple[dict[str, str], list[tuple[float, float]]]) -> dict[str, Any]:
    return {
        "status": "success",
        "data": {
            "resultType": "matrix",
            "result": [
                {"metric": labels, "values": [[ts, str(v)] for ts, v in points]}
                for labels, points in series
            ],
        },
    }


def loki_labels(*values: str) -> dict[str, Any]:
    return {"status": "success", "data": list(values)}


def json_body(request: httpx2.Request) -> Any:
    return json.loads(request.content)
