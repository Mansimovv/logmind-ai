"""Connection schemas. Credentials are write-only: they appear in Create/Update payloads as
SecretStr and are never part of any Read model."""

from __future__ import annotations

from datetime import datetime
from typing import Self
from uuid import UUID

from pydantic import BaseModel, Field, SecretStr, model_validator

from app.models.enums import ConnectionStatus, GrafanaAuthMethod, LokiAuthMethod, LokiMode
from app.schemas.common import APIModel

_NAME = Field(min_length=1, max_length=120)
_LABEL_PATTERN = r"^[A-Za-z_][A-Za-z0-9_]*$"


class CredentialsInput(BaseModel):
    token: SecretStr | None = Field(default=None, max_length=4096)
    username: str | None = Field(default=None, max_length=255)
    password: SecretStr | None = Field(default=None, max_length=1024)

    def has_any_credential(self) -> bool:
        return any(v is not None for v in (self.token, self.username, self.password))

    def secret_payload(self) -> dict[str, str]:
        payload: dict[str, str] = {}
        if self.token is not None:
            payload["token"] = self.token.get_secret_value()
        if self.username is not None:
            payload["username"] = self.username
        if self.password is not None:
            payload["password"] = self.password.get_secret_value()
        return payload


class GrafanaConnectionCreate(CredentialsInput):
    name: str = _NAME
    base_url: str = Field(min_length=1, max_length=2048)
    auth_method: GrafanaAuthMethod = GrafanaAuthMethod.SERVICE_ACCOUNT_TOKEN
    verify_tls: bool = True

    @model_validator(mode="after")
    def _check_credentials(self) -> Self:
        if self.auth_method is GrafanaAuthMethod.SERVICE_ACCOUNT_TOKEN and self.token is None:
            raise ValueError("token is required for service_account_token authentication")
        if self.auth_method is GrafanaAuthMethod.BASIC and (
            self.username is None or self.password is None
        ):
            raise ValueError("username and password are required for basic authentication")
        return self


class GrafanaConnectionUpdate(CredentialsInput):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    base_url: str | None = Field(default=None, min_length=1, max_length=2048)
    auth_method: GrafanaAuthMethod | None = None
    verify_tls: bool | None = None


class GrafanaConnectionRead(APIModel):
    id: UUID
    project_id: UUID
    name: str
    base_url: str
    auth_method: GrafanaAuthMethod
    verify_tls: bool
    status: ConnectionStatus
    last_checked_at: datetime | None
    last_error: str | None
    grafana_version: str | None
    has_credentials: bool
    created_at: datetime
    updated_at: datetime


class LokiConnectionCreate(CredentialsInput):
    name: str = _NAME
    mode: LokiMode
    base_url: str | None = Field(default=None, min_length=1, max_length=2048)
    grafana_connection_id: UUID | None = None
    datasource_uid: str | None = Field(default=None, max_length=128)
    auth_method: LokiAuthMethod = LokiAuthMethod.NONE
    tenant_id: str | None = Field(default=None, max_length=128)
    verify_tls: bool = True
    is_default: bool = False
    service_label: str | None = Field(default=None, max_length=128, pattern=_LABEL_PATTERN)

    @model_validator(mode="after")
    def _check_mode(self) -> Self:
        if self.mode is LokiMode.DIRECT:
            if self.base_url is None:
                raise ValueError("base_url is required for direct mode")
            if self.auth_method is LokiAuthMethod.BEARER and self.token is None:
                raise ValueError("token is required for bearer authentication")
            if self.auth_method is LokiAuthMethod.BASIC and (
                self.username is None or self.password is None
            ):
                raise ValueError("username and password are required for basic authentication")
            if self.auth_method is LokiAuthMethod.NONE and self.has_any_credential():
                raise ValueError("credentials were supplied but auth_method is 'none'")
        else:
            if self.grafana_connection_id is None or not self.datasource_uid:
                raise ValueError(
                    "grafana_connection_id and datasource_uid are required for grafana_proxy mode"
                )
            if self.base_url is not None or self.has_any_credential():
                raise ValueError(
                    "grafana_proxy mode uses the Grafana connection's URL and credentials"
                )
        return self


class LokiConnectionUpdate(CredentialsInput):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    base_url: str | None = Field(default=None, min_length=1, max_length=2048)
    auth_method: LokiAuthMethod | None = None
    tenant_id: str | None = Field(default=None, max_length=128)
    verify_tls: bool | None = None
    is_default: bool | None = None
    service_label: str | None = Field(default=None, max_length=128, pattern=_LABEL_PATTERN)


class LokiConnectionRead(APIModel):
    id: UUID
    project_id: UUID
    name: str
    mode: LokiMode
    base_url: str | None
    grafana_connection_id: UUID | None
    datasource_uid: str | None
    auth_method: LokiAuthMethod
    tenant_id: str | None
    verify_tls: bool
    is_default: bool
    service_label: str | None
    status: ConnectionStatus
    last_checked_at: datetime | None
    last_error: str | None
    loki_version: str | None
    has_credentials: bool
    created_at: datetime
    updated_at: datetime


class CheckResult(BaseModel):
    name: str
    ok: bool
    detail: str
    duration_ms: int


class ConnectionTestResult(BaseModel):
    connection_id: UUID
    status: ConnectionStatus
    version: str | None
    checks: list[CheckResult]


class DataSourceRead(APIModel):
    id: UUID
    grafana_connection_id: UUID
    uid: str
    name: str
    type: str
    is_default: bool
    access: str | None


class DatasourceDiscoveryRequest(BaseModel):
    create_loki_connections: bool = Field(
        default=True,
        description="Create grafana_proxy Loki connections for discovered Loki datasources.",
    )


class DatasourceDiscoveryResult(BaseModel):
    datasources: list[DataSourceRead]
    created_loki_connections: list[LokiConnectionRead]


class ServiceRead(APIModel):
    id: UUID
    loki_connection_id: UUID
    label_name: str
    label_value: str
    last_seen_at: datetime | None


class ServiceDiscoveryResult(BaseModel):
    service_label: str | None
    services: list[ServiceRead]
