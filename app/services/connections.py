"""Grafana and Loki connection management: CRUD, credential storage, connection testing and
datasource/service discovery."""

from __future__ import annotations

import time
import uuid
from collections.abc import Awaitable, Callable
from contextlib import aclosing
from datetime import UTC, datetime, timedelta
from typing import Any, TypeVar
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.crypto import DecryptionError, SecretBox
from app.core.errors import (
    AppError,
    ConflictError,
    NotFoundError,
    UpstreamServiceError,
    ValidationFailedError,
)
from app.integrations.errors import IntegrationError, UnsafeDestinationError
from app.integrations.factory import (
    GRAFANA_OWNER,
    LOKI_OWNER,
    ConnectionClientFactory,
    MissingCredentialsError,
)
from app.integrations.grafana.client import validate_datasource_uid
from app.integrations.loki.labels import pick_service_label
from app.integrations.url_safety import OutboundPolicy, UnsafeURLError, validate_base_url
from app.models import (
    ConnectionSecret,
    DataSource,
    GrafanaConnection,
    LokiConnection,
    Service,
)
from app.models.enums import (
    ConnectionStatus,
    GrafanaAuthMethod,
    LokiAuthMethod,
    LokiMode,
)
from app.repositories.connections import ConnectionRepository
from app.schemas.connections import (
    CheckResult,
    ConnectionTestResult,
    DatasourceDiscoveryResult,
    DataSourceRead,
    GrafanaConnectionCreate,
    GrafanaConnectionRead,
    GrafanaConnectionUpdate,
    LokiConnectionCreate,
    LokiConnectionRead,
    LokiConnectionUpdate,
)
from app.services.actor import Actor
from app.services.audit import AuditService
from app.services.projects import ProjectService

_DISCOVERY_WINDOW = timedelta(hours=6)
_MAX_SERVICES_PER_LABEL = 500
_ERROR_CHARS = 500

T = TypeVar("T")


def _fields(
    connection: object, model: type[GrafanaConnectionRead | LokiConnectionRead]
) -> dict[str, Any]:
    return {
        name: getattr(connection, name) for name in model.model_fields if name != "has_credentials"
    }


def grafana_to_read(connection: GrafanaConnection) -> GrafanaConnectionRead:
    return GrafanaConnectionRead(
        **_fields(connection, GrafanaConnectionRead), has_credentials=connection.secret is not None
    )


def loki_to_read(connection: LokiConnection) -> LokiConnectionRead:
    if connection.mode is LokiMode.GRAFANA_PROXY:
        grafana = connection.grafana_connection
        has_credentials = grafana is not None and grafana.secret is not None
    else:
        has_credentials = connection.secret is not None
    return LokiConnectionRead(
        **_fields(connection, LokiConnectionRead), has_credentials=has_credentials
    )


def _to_upstream_error(exc: Exception) -> AppError:
    if isinstance(exc, UnsafeDestinationError):
        return ValidationFailedError(f"Blocked by outbound network policy: {exc.message}")
    if isinstance(exc, IntegrationError):
        return UpstreamServiceError(exc.message)
    return ValidationFailedError(f"Stored credentials are unusable: {exc}")


class ConnectionService:
    def __init__(
        self,
        session: AsyncSession,
        actor: Actor,
        *,
        settings: Settings,
        secret_box: SecretBox,
        policy: OutboundPolicy,
        clients: ConnectionClientFactory,
    ) -> None:
        self._session = session
        self._actor = actor
        self._settings = settings
        self._box = secret_box
        self._policy = policy
        self._clients = clients
        self._repo = ConnectionRepository(session)
        self._projects = ProjectService(session, actor)
        self._audit = AuditService(session)

    # --- helpers --------------------------------------------------------------------------
    def _validate_url(self, url: str) -> str:
        try:
            return validate_base_url(url, self._policy)
        except UnsafeURLError as exc:
            raise ValidationFailedError(str(exc)) from exc

    def _store_secret(
        self,
        owner_kind: str,
        owner_id: UUID,
        payload: dict[str, str],
        existing: ConnectionSecret | None,
    ) -> ConnectionSecret:
        ciphertext = self._box.encrypt_json(
            payload, associated_data=ConnectionSecret.associated_data(owner_kind, owner_id)
        )
        secret = existing or ConnectionSecret(
            grafana_connection_id=owner_id if owner_kind == GRAFANA_OWNER else None,
            loki_connection_id=owner_id if owner_kind == LOKI_OWNER else None,
        )
        secret.ciphertext = ciphertext
        secret.key_id = self._box.primary_key_id
        return secret

    @staticmethod
    async def _timed_check(
        name: str, check: Callable[[], Awaitable[T]]
    ) -> tuple[CheckResult, T | None]:
        started = time.monotonic()
        try:
            value = await check()
        except (IntegrationError, MissingCredentialsError, DecryptionError, ValueError) as exc:
            message = exc.message if isinstance(exc, IntegrationError) else str(exc)
            elapsed = int((time.monotonic() - started) * 1000)
            return CheckResult(
                name=name, ok=False, detail=message[:_ERROR_CHARS], duration_ms=elapsed
            ), None
        elapsed = int((time.monotonic() - started) * 1000)
        return CheckResult(name=name, ok=True, detail="ok", duration_ms=elapsed), value

    # --- Grafana ----------------------------------------------------------------------------
    async def get_grafana(self, connection_id: UUID) -> GrafanaConnection:
        connection = await self._repo.get_grafana(self._actor.organization_id, connection_id)
        if connection is None:
            raise NotFoundError("Grafana connection not found.")
        return connection

    async def list_grafana(self, project_id: UUID) -> list[GrafanaConnection]:
        project = await self._projects.get(project_id)
        return await self._repo.list_grafana(project.id)

    async def create_grafana(
        self, project_id: UUID, data: GrafanaConnectionCreate
    ) -> GrafanaConnection:
        self._actor.require_manage()
        project = await self._projects.get(project_id)
        connection = GrafanaConnection(
            id=uuid.uuid4(),
            project_id=project.id,
            name=data.name.strip(),
            base_url=self._validate_url(data.base_url),
            auth_method=data.auth_method,
            verify_tls=data.verify_tls,
            status=ConnectionStatus.UNKNOWN,
        )
        connection.secret = self._store_secret(
            GRAFANA_OWNER, connection.id, data.secret_payload(), None
        )
        self._repo.add(connection)
        await self._flush_unique(
            "A Grafana connection with this name already exists in the project."
        )
        self._audit.record(
            "grafana_connection.created",
            actor=self._actor,
            resource_type="grafana_connection",
            resource_id=connection.id,
            details={"base_url": connection.base_url, "auth_method": connection.auth_method.value},
        )
        return connection

    async def update_grafana(
        self, connection_id: UUID, data: GrafanaConnectionUpdate
    ) -> GrafanaConnection:
        self._actor.require_manage()
        connection = await self.get_grafana(connection_id)
        changes: dict[str, Any] = {}
        if data.name is not None:
            connection.name = changes["name"] = data.name.strip()
        if data.base_url is not None:
            connection.base_url = changes["base_url"] = self._validate_url(data.base_url)
        if data.verify_tls is not None:
            connection.verify_tls = changes["verify_tls"] = data.verify_tls
        method = data.auth_method or connection.auth_method
        if data.auth_method is not None and data.auth_method is not connection.auth_method:
            if not data.has_any_credential():
                raise ValidationFailedError("Changing auth_method requires new credentials.")
            connection.auth_method = data.auth_method
            changes["auth_method"] = data.auth_method.value
        if data.has_any_credential():
            payload = data.secret_payload()
            if method is GrafanaAuthMethod.SERVICE_ACCOUNT_TOKEN and "token" not in payload:
                raise ValidationFailedError("A token is required for service_account_token auth.")
            if method is GrafanaAuthMethod.BASIC and not {"username", "password"} <= payload.keys():
                raise ValidationFailedError("username and password are required for basic auth.")
            connection.secret = self._store_secret(
                GRAFANA_OWNER, connection.id, payload, connection.secret
            )
            changes["credentials"] = "rotated"
        if changes:
            connection.status = ConnectionStatus.UNKNOWN
        await self._flush_unique(
            "A Grafana connection with this name already exists in the project."
        )
        self._audit.record(
            "grafana_connection.updated",
            actor=self._actor,
            resource_type="grafana_connection",
            resource_id=connection.id,
            details=changes,
        )
        return connection

    async def delete_grafana(self, connection_id: UUID) -> None:
        self._actor.require_manage()
        connection = await self.get_grafana(connection_id)
        project_id = connection.project_id
        await self._repo.delete(connection)
        await self._repo.flush()
        await self._ensure_default_loki(project_id)
        self._audit.record(
            "grafana_connection.deleted",
            actor=self._actor,
            resource_type="grafana_connection",
            resource_id=connection_id,
        )

    async def test_grafana(self, connection_id: UUID) -> ConnectionTestResult:
        connection = await self.get_grafana(connection_id)
        checks: list[CheckResult] = []
        version = None
        try:
            client = self._clients.grafana(connection)
        except (MissingCredentialsError, DecryptionError) as exc:
            checks.append(CheckResult(name="credentials", ok=False, detail=str(exc), duration_ms=0))
        else:
            async with aclosing(client):
                health_check, health = await self._timed_check("reachability", client.health)
                checks.append(health_check)
                if health is not None:
                    version = health.version
                    auth_check, _ = await self._timed_check("authentication", client.current_org)
                    checks.append(auth_check)
                    if auth_check.ok:
                        ds_check, datasources = await self._timed_check(
                            "datasource_access", client.list_datasources
                        )
                        if datasources is not None:
                            loki_count = sum(1 for d in datasources if d.is_loki)
                            ds_check.detail = f"{len(datasources)} datasources, {loki_count} Loki"
                        checks.append(ds_check)

        status = self._status_from_checks(
            checks, critical=("reachability", "authentication", "credentials")
        )
        connection.status = status
        connection.grafana_version = version or connection.grafana_version
        connection.last_checked_at = datetime.now(UTC)
        connection.last_error = next((c.detail for c in checks if not c.ok), None)
        self._audit.record(
            "grafana_connection.tested",
            actor=self._actor,
            resource_type="grafana_connection",
            resource_id=connection.id,
            details={"status": status.value},
        )
        return ConnectionTestResult(
            connection_id=connection.id, status=status, version=version, checks=checks
        )

    async def discover_datasources(
        self, connection_id: UUID, *, create_loki_connections: bool
    ) -> DatasourceDiscoveryResult:
        self._actor.require_manage()
        connection = await self.get_grafana(connection_id)
        try:
            async with aclosing(self._clients.grafana(connection)) as client:
                discovered = await client.list_datasources()
        except (IntegrationError, MissingCredentialsError, DecryptionError) as exc:
            raise _to_upstream_error(exc) from exc

        existing = {ds.uid: ds for ds in await self._repo.list_datasources(connection.id)}
        seen_uids = set()
        rows: list[DataSource] = []
        for item in discovered:
            seen_uids.add(item.uid)
            row = existing.get(item.uid) or DataSource(
                grafana_connection_id=connection.id, uid=item.uid
            )
            row.name, row.type, row.is_default, row.access = (
                item.name,
                item.type,
                item.is_default,
                item.access,
            )
            if item.uid not in existing:
                self._repo.add(row)
            rows.append(row)
        for uid, stale in existing.items():
            if uid not in seen_uids:
                await self._repo.delete(stale)

        created: list[LokiConnection] = []
        if create_loki_connections:
            for item in discovered:
                if not item.is_loki or await self._repo.find_proxy_connection(
                    connection.id, item.uid
                ):
                    continue
                loki = LokiConnection(
                    id=uuid.uuid4(),
                    project_id=connection.project_id,
                    name=f"{connection.name} / {item.name}"[:120],
                    mode=LokiMode.GRAFANA_PROXY,
                    grafana_connection_id=connection.id,
                    datasource_uid=validate_datasource_uid(item.uid),
                    auth_method=LokiAuthMethod.NONE,
                    verify_tls=connection.verify_tls,
                    status=ConnectionStatus.UNKNOWN,
                )
                loki.grafana_connection = connection
                self._repo.add(loki)
                created.append(loki)
        await self._flush_unique("A Loki connection with a generated name already exists.")
        await self._ensure_default_loki(connection.project_id)
        self._audit.record(
            "grafana_connection.discovered",
            actor=self._actor,
            resource_type="grafana_connection",
            resource_id=connection.id,
            details={"datasources": len(rows), "loki_connections_created": len(created)},
        )
        return DatasourceDiscoveryResult(
            datasources=[DataSourceRead.model_validate(row) for row in rows],
            created_loki_connections=[loki_to_read(loki) for loki in created],
        )

    async def list_datasources(self, connection_id: UUID) -> list[DataSource]:
        connection = await self.get_grafana(connection_id)
        return await self._repo.list_datasources(connection.id)

    # --- Loki -------------------------------------------------------------------------------
    async def get_loki(self, connection_id: UUID) -> LokiConnection:
        connection = await self._repo.get_loki(self._actor.organization_id, connection_id)
        if connection is None:
            raise NotFoundError("Loki connection not found.")
        return connection

    async def list_loki(self, project_id: UUID) -> list[LokiConnection]:
        project = await self._projects.get(project_id)
        return await self._repo.list_loki(project.id)

    async def create_loki(self, project_id: UUID, data: LokiConnectionCreate) -> LokiConnection:
        self._actor.require_manage()
        project = await self._projects.get(project_id)
        connection = LokiConnection(
            id=uuid.uuid4(),
            project_id=project.id,
            name=data.name.strip(),
            mode=data.mode,
            auth_method=data.auth_method,
            tenant_id=data.tenant_id,
            verify_tls=data.verify_tls,
            service_label=data.service_label,
            status=ConnectionStatus.UNKNOWN,
            is_default=False,
        )
        if data.mode is LokiMode.GRAFANA_PROXY:
            if data.grafana_connection_id is None or data.datasource_uid is None:
                raise ValidationFailedError(
                    "grafana_proxy needs grafana_connection_id and datasource_uid."
                )
            grafana = await self.get_grafana(data.grafana_connection_id)
            if grafana.project_id != project.id:
                raise ValidationFailedError(
                    "The Grafana connection belongs to a different project."
                )
            try:
                connection.datasource_uid = validate_datasource_uid(data.datasource_uid)
            except ValueError as exc:
                raise ValidationFailedError(str(exc)) from exc
            connection.grafana_connection_id = grafana.id
            connection.grafana_connection = grafana
        else:
            if data.base_url is None:
                raise ValidationFailedError("direct connections need base_url.")
            connection.base_url = self._validate_url(data.base_url)
            if data.has_any_credential():
                connection.secret = self._store_secret(
                    LOKI_OWNER, connection.id, data.secret_payload(), None
                )
        self._repo.add(connection)
        await self._flush_unique("A Loki connection with this name already exists in the project.")
        if data.is_default:
            await self._set_default(connection)
        else:
            await self._ensure_default_loki(project.id)
        self._audit.record(
            "loki_connection.created",
            actor=self._actor,
            resource_type="loki_connection",
            resource_id=connection.id,
            details={"mode": connection.mode.value, "base_url": connection.base_url},
        )
        return connection

    async def update_loki(self, connection_id: UUID, data: LokiConnectionUpdate) -> LokiConnection:
        self._actor.require_manage()
        connection = await self.get_loki(connection_id)
        changes = data.model_dump(exclude_unset=True, exclude={"token", "username", "password"})
        is_direct = connection.mode is LokiMode.DIRECT
        if not is_direct and (
            {"base_url", "auth_method"} & changes.keys() or data.has_any_credential()
        ):
            raise ValidationFailedError(
                "grafana_proxy connections use the Grafana connection's URL and credentials."
            )
        if data.name is not None:
            connection.name = data.name.strip()
        if data.base_url is not None:
            connection.base_url = self._validate_url(data.base_url)
        if "tenant_id" in changes:
            connection.tenant_id = data.tenant_id
        if data.verify_tls is not None:
            connection.verify_tls = data.verify_tls
        if "service_label" in changes:
            connection.service_label = data.service_label
        method = data.auth_method or connection.auth_method
        if is_direct and (data.auth_method is not None or data.has_any_credential()):
            payload = data.secret_payload()
            if method is LokiAuthMethod.NONE:
                if payload:
                    raise ValidationFailedError(
                        "Credentials were supplied but auth_method is 'none'."
                    )
                connection.secret = None
            elif method is LokiAuthMethod.BEARER and "token" not in payload:
                raise ValidationFailedError("A token is required for bearer authentication.")
            elif method is LokiAuthMethod.BASIC and not {"username", "password"} <= payload.keys():
                raise ValidationFailedError(
                    "username and password are required for basic authentication."
                )
            else:
                connection.secret = self._store_secret(
                    LOKI_OWNER, connection.id, payload, connection.secret
                )
            connection.auth_method = method
        connection.status = (
            ConnectionStatus.UNKNOWN if changes or data.has_any_credential() else connection.status
        )
        await self._flush_unique("A Loki connection with this name already exists in the project.")
        if data.is_default:
            await self._set_default(connection)
        self._audit.record(
            "loki_connection.updated",
            actor=self._actor,
            resource_type="loki_connection",
            resource_id=connection.id,
            details={k: str(v) for k, v in changes.items()}
            | ({"credentials": "rotated"} if data.has_any_credential() else {}),
        )
        return connection

    async def delete_loki(self, connection_id: UUID) -> None:
        self._actor.require_manage()
        connection = await self.get_loki(connection_id)
        project_id = connection.project_id
        await self._repo.delete(connection)
        await self._repo.flush()
        await self._ensure_default_loki(project_id)
        self._audit.record(
            "loki_connection.deleted",
            actor=self._actor,
            resource_type="loki_connection",
            resource_id=connection_id,
        )

    async def test_loki(self, connection_id: UUID) -> ConnectionTestResult:
        connection = await self.get_loki(connection_id)
        now = datetime.now(UTC)
        start = now - _DISCOVERY_WINDOW
        checks: list[CheckResult] = []
        version = None
        try:
            client = self._clients.loki(connection)
        except (MissingCredentialsError, DecryptionError, ValueError) as exc:
            checks.append(CheckResult(name="credentials", ok=False, detail=str(exc), duration_ms=0))
        else:
            async with aclosing(client):
                labels_check, labels = await self._timed_check(
                    "label_access", lambda: client.labels(start=start, end=now)
                )
                checks.append(labels_check)
                if labels is not None:
                    labels_check.detail = f"{len(labels)} labels visible"
                    service_label = connection.service_label or pick_service_label(labels)
                    if service_label and connection.service_label is None:
                        connection.service_label = service_label
                    probe_label = service_label or next(iter(labels), None)
                    if probe_label:
                        query_check, result = await self._timed_check(
                            "query_access",
                            lambda: client.query_range(
                                f'{{{probe_label}=~".+"}}',
                                start=now - timedelta(minutes=15),
                                end=now,
                                limit=1,
                            ),
                        )
                        if result is not None:
                            query_check.detail = (
                                f"query succeeded ({len(result.records)} sample entries)"
                            )
                        checks.append(query_check)
                    else:
                        checks.append(
                            CheckResult(
                                name="query_access",
                                ok=False,
                                detail=(
                                    "no labels found in the last 6 hours; is anything shipping"
                                    " logs?"
                                ),
                                duration_ms=0,
                            )
                        )
                version_check, version = await self._timed_check("version", client.build_version)
                if not version_check.ok:
                    version = None  # optional endpoint; often blocked by proxies

        status = self._status_from_checks(checks, critical=("label_access", "credentials"))
        connection.status = status
        connection.loki_version = version or connection.loki_version
        connection.last_checked_at = datetime.now(UTC)
        connection.last_error = next((c.detail for c in checks if not c.ok), None)
        self._audit.record(
            "loki_connection.tested",
            actor=self._actor,
            resource_type="loki_connection",
            resource_id=connection.id,
            details={"status": status.value},
        )
        return ConnectionTestResult(
            connection_id=connection.id, status=status, version=version, checks=checks
        )

    async def discover_services(self, connection_id: UUID) -> tuple[str | None, list[Service]]:
        connection = await self.get_loki(connection_id)
        now = datetime.now(UTC)
        start = now - _DISCOVERY_WINDOW
        try:
            async with aclosing(self._clients.loki(connection)) as client:
                labels = await client.labels(start=start, end=now)
                label = connection.service_label or pick_service_label(labels)
                if label is None:
                    return None, []
                values = await client.label_values(label, start=start, end=now)
        except (IntegrationError, MissingCredentialsError, DecryptionError) as exc:
            raise _to_upstream_error(exc) from exc
        connection.service_label = connection.service_label or label
        services = await self._repo.upsert_services(
            project_id=connection.project_id,
            loki_connection_id=connection.id,
            label_name=label,
            values=values[:_MAX_SERVICES_PER_LABEL],
            seen_at=now,
        )
        await self._repo.flush()
        return label, services

    async def list_services(self, project_id: UUID) -> list[Service]:
        project = await self._projects.get(project_id)
        return await self._repo.list_services(project.id)

    # --- defaults & integrity ------------------------------------------------------------------
    async def _set_default(self, connection: LokiConnection) -> None:
        await self._repo.clear_default_loki(connection.project_id, except_id=connection.id)
        await self._repo.flush()
        connection.is_default = True
        await self._repo.flush()

    async def _ensure_default_loki(self, project_id: UUID) -> None:
        connections = await self._repo.list_loki(project_id)
        if connections and not any(c.is_default for c in connections):
            connections[0].is_default = True
            await self._repo.flush()

    async def _flush_unique(self, message: str) -> None:
        try:
            await self._repo.flush()
        except IntegrityError as exc:
            raise ConflictError(message) from exc

    @staticmethod
    def _status_from_checks(
        checks: list[CheckResult], *, critical: tuple[str, ...]
    ) -> ConnectionStatus:
        if not checks:
            return ConnectionStatus.UNKNOWN
        if any(not c.ok and c.name in critical for c in checks):
            return ConnectionStatus.FAILING
        if any(not c.ok and c.name != "version" for c in checks):
            return ConnectionStatus.DEGRADED
        return ConnectionStatus.HEALTHY
