"""Read-only Grafana HTTP API client (health, auth check, datasource discovery)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx2

from app.integrations.errors import UpstreamAuthError, UpstreamResponseError
from app.integrations.http import request_json

SERVICE_NAME = "Grafana"
_UID_PATTERN = re.compile(r"^[A-Za-z0-9_\-.]{1,128}$")
# Pseudo-datasources Grafana lists in frontend settings that are not real backends.
_BUILTIN_TYPES = frozenset({"grafana", "mixed", "dashboard", "__expr__", "datasource"})
LOKI_TYPE = "loki"


@dataclass(frozen=True)
class GrafanaHealth:
    version: str | None
    database: str | None


@dataclass(frozen=True)
class GrafanaOrg:
    id: int
    name: str


@dataclass(frozen=True)
class GrafanaDatasource:
    uid: str
    name: str
    type: str
    is_default: bool
    access: str | None

    @property
    def is_loki(self) -> bool:
        return self.type == LOKI_TYPE


def validate_datasource_uid(uid: str) -> str:
    if not _UID_PATTERN.fullmatch(uid):
        raise ValueError("datasource uid may only contain letters, digits, '-', '_' and '.'")
    return uid


def loki_proxy_prefix(datasource_uid: str) -> str:
    """Path prefix under which Grafana proxies the native Loki HTTP API of a datasource."""
    return f"/api/datasources/proxy/uid/{quote(validate_datasource_uid(datasource_uid), safe='')}"


class GrafanaClient:
    def __init__(self, http: httpx2.AsyncClient, *, max_response_bytes: int) -> None:
        self._http = http
        self._max_bytes = max_response_bytes

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _get(self, path: str) -> Any:
        return await request_json(
            self._http, "GET", path, service=SERVICE_NAME, max_bytes=self._max_bytes
        )

    async def health(self) -> GrafanaHealth:
        data = await self._get("/api/health")
        if not isinstance(data, dict):
            raise UpstreamResponseError("Grafana health endpoint returned an unexpected payload")
        return GrafanaHealth(version=data.get("version"), database=data.get("database"))

    async def current_org(self) -> GrafanaOrg:
        """Authenticated call; succeeds only when the credentials are valid."""
        data = await self._get("/api/org")
        if not isinstance(data, dict) or "id" not in data:
            raise UpstreamResponseError("Grafana /api/org returned an unexpected payload")
        return GrafanaOrg(id=int(data["id"]), name=str(data.get("name", "")))

    async def list_datasources(self) -> list[GrafanaDatasource]:
        """List datasources. Least-privilege (Viewer) service accounts cannot read
        /api/datasources, so fall back to the frontend settings, which list every datasource
        the account may query."""
        try:
            data = await self._get("/api/datasources")
            entries = data if isinstance(data, list) else []
        except UpstreamAuthError as exc:
            if exc.status_code != 403:
                raise
            settings = await self._get("/api/frontend/settings")
            raw = settings.get("datasources", {}) if isinstance(settings, dict) else {}
            entries = list(raw.values()) if isinstance(raw, dict) else []
        datasources = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            uid, ds_type = entry.get("uid"), entry.get("type")
            if not uid or not ds_type or ds_type in _BUILTIN_TYPES or uid == "__expr__":
                continue
            datasources.append(
                GrafanaDatasource(
                    uid=str(uid),
                    name=str(entry.get("name") or uid),
                    type=str(ds_type),
                    is_default=bool(entry.get("isDefault", False)),
                    access=entry.get("access"),
                )
            )
        return sorted(datasources, key=lambda ds: (ds.type, ds.name))
