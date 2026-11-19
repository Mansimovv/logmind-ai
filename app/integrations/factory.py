"""Builds authenticated, SSRF-guarded Grafana/Loki clients from stored connections.

Decrypted credentials exist only inside client request headers for the lifetime of a client.
"""

from __future__ import annotations

import base64
from typing import Any

import httpx2

from app.core.config import Settings
from app.core.crypto import SecretBox
from app.integrations.grafana.client import GrafanaClient, loki_proxy_prefix
from app.integrations.http import Resolver, build_http_client
from app.integrations.loki.client import LokiClient
from app.integrations.url_safety import OutboundPolicy
from app.models.connection import ConnectionSecret, GrafanaConnection, LokiConnection
from app.models.enums import GrafanaAuthMethod, LokiAuthMethod, LokiMode

GRAFANA_OWNER = "grafana"
LOKI_OWNER = "loki"


class MissingCredentialsError(ValueError):
    pass


def _basic(username: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode("ascii")


def _auth_header(method: str, secret: dict[str, Any]) -> dict[str, str]:
    if method in (GrafanaAuthMethod.SERVICE_ACCOUNT_TOKEN, LokiAuthMethod.BEARER):
        token = secret.get("token")
        if not token:
            raise MissingCredentialsError("token credential is missing")
        return {"Authorization": f"Bearer {token}"}
    if method in (GrafanaAuthMethod.BASIC, LokiAuthMethod.BASIC):
        username, password = secret.get("username"), secret.get("password")
        if not username or password is None:
            raise MissingCredentialsError("username/password credential is missing")
        return {"Authorization": _basic(str(username), str(password))}
    return {}


class ConnectionClientFactory:
    def __init__(
        self,
        settings: Settings,
        policy: OutboundPolicy,
        secret_box: SecretBox,
        *,
        transport: httpx2.AsyncBaseTransport | None = None,
        resolver: Resolver | None = None,
    ) -> None:
        self._settings = settings
        self._policy = policy
        self._box = secret_box
        # Injected in tests; production uses a real transport per client.
        self._transport = transport
        self._resolver = resolver

    def decrypt(
        self, secret: ConnectionSecret | None, owner_kind: str, owner_id: Any
    ) -> dict[str, Any]:
        if secret is None:
            return {}
        return self._box.decrypt_json(
            secret.ciphertext,
            associated_data=ConnectionSecret.associated_data(owner_kind, owner_id),
        )

    def _http(
        self, base_url: str, *, verify_tls: bool, headers: dict[str, str]
    ) -> httpx2.AsyncClient:
        return build_http_client(
            base_url=base_url,
            policy=self._policy,
            timeout=self._settings.http_timeout_seconds,
            verify_tls=verify_tls,
            headers=headers,
            transport=self._transport,
            resolver=self._resolver,
        )

    def grafana(self, connection: GrafanaConnection) -> GrafanaClient:
        secret = self.decrypt(connection.secret, GRAFANA_OWNER, connection.id)
        http = self._http(
            connection.base_url,
            verify_tls=connection.verify_tls,
            headers=_auth_header(connection.auth_method, secret),
        )
        return GrafanaClient(http, max_response_bytes=self._settings.http_max_response_bytes)

    def loki(self, connection: LokiConnection) -> LokiClient:
        if connection.mode is LokiMode.GRAFANA_PROXY:
            grafana = connection.grafana_connection
            if grafana is None or connection.datasource_uid is None:
                raise MissingCredentialsError("grafana proxy connection is incomplete")
            secret = self.decrypt(grafana.secret, GRAFANA_OWNER, grafana.id)
            http = self._http(
                grafana.base_url,
                verify_tls=grafana.verify_tls,
                headers=_auth_header(grafana.auth_method, secret),
            )
            prefix = loki_proxy_prefix(connection.datasource_uid)
        else:
            if connection.base_url is None:
                raise MissingCredentialsError("direct Loki connection has no URL")
            secret = self.decrypt(connection.secret, LOKI_OWNER, connection.id)
            http = self._http(
                connection.base_url,
                verify_tls=connection.verify_tls,
                headers=_auth_header(connection.auth_method, secret),
            )
            prefix = ""
        return LokiClient(
            http,
            max_response_bytes=self._settings.http_max_response_bytes,
            path_prefix=prefix,
            tenant_id=connection.tenant_id,
        )
