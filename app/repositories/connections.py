"""Connection data access, scoped through the owning project's organization."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.sql.base import ExecutableOption

from app.models import DataSource, GrafanaConnection, LokiConnection, Project, Service


class ConnectionRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # --- Grafana ---------------------------------------------------------------------------
    async def get_grafana(
        self, organization_id: UUID, connection_id: UUID
    ) -> GrafanaConnection | None:
        result = await self._session.execute(
            select(GrafanaConnection)
            .join(Project, Project.id == GrafanaConnection.project_id)
            .where(
                GrafanaConnection.id == connection_id, Project.organization_id == organization_id
            )
            .options(selectinload(GrafanaConnection.secret))
        )
        return result.scalar_one_or_none()

    async def list_grafana(self, project_id: UUID) -> list[GrafanaConnection]:
        result = await self._session.execute(
            select(GrafanaConnection)
            .where(GrafanaConnection.project_id == project_id)
            .options(selectinload(GrafanaConnection.secret))
            .order_by(GrafanaConnection.name)
        )
        return list(result.scalars())

    # --- Loki ------------------------------------------------------------------------------
    @staticmethod
    def _loki_options() -> tuple[ExecutableOption, ...]:
        return (
            selectinload(LokiConnection.secret),
            selectinload(LokiConnection.grafana_connection).selectinload(GrafanaConnection.secret),
        )

    async def get_loki(self, organization_id: UUID, connection_id: UUID) -> LokiConnection | None:
        result = await self._session.execute(
            select(LokiConnection)
            .join(Project, Project.id == LokiConnection.project_id)
            .where(LokiConnection.id == connection_id, Project.organization_id == organization_id)
            .options(*self._loki_options())
        )
        return result.scalar_one_or_none()

    async def list_loki(self, project_id: UUID) -> list[LokiConnection]:
        result = await self._session.execute(
            select(LokiConnection)
            .where(LokiConnection.project_id == project_id)
            .options(*self._loki_options())
            .order_by(LokiConnection.is_default.desc(), LokiConnection.name)
        )
        return list(result.scalars())

    async def clear_default_loki(self, project_id: UUID, *, except_id: UUID | None = None) -> None:
        statement = update(LokiConnection).where(
            LokiConnection.project_id == project_id, LokiConnection.is_default.is_(True)
        )
        if except_id is not None:
            statement = statement.where(LokiConnection.id != except_id)
        await self._session.execute(statement.values(is_default=False))

    async def find_proxy_connection(
        self, grafana_connection_id: UUID, datasource_uid: str
    ) -> LokiConnection | None:
        result = await self._session.execute(
            select(LokiConnection).where(
                LokiConnection.grafana_connection_id == grafana_connection_id,
                LokiConnection.datasource_uid == datasource_uid,
            )
        )
        return result.scalars().first()

    # --- datasources & services --------------------------------------------------------------
    async def list_datasources(self, grafana_connection_id: UUID) -> list[DataSource]:
        result = await self._session.execute(
            select(DataSource)
            .where(DataSource.grafana_connection_id == grafana_connection_id)
            .order_by(DataSource.type, DataSource.name)
        )
        return list(result.scalars())

    async def list_services(self, project_id: UUID) -> list[Service]:
        result = await self._session.execute(
            select(Service)
            .where(Service.project_id == project_id)
            .order_by(Service.label_name, Service.label_value)
        )
        return list(result.scalars())

    async def upsert_services(
        self,
        *,
        project_id: UUID,
        loki_connection_id: UUID,
        label_name: str,
        values: Sequence[str],
        seen_at: datetime,
    ) -> list[Service]:
        result = await self._session.execute(
            select(Service).where(
                Service.loki_connection_id == loki_connection_id, Service.label_name == label_name
            )
        )
        existing = {service.label_value: service for service in result.scalars()}
        services = []
        for value in values:
            service = existing.get(value)
            if service is None:
                service = Service(
                    project_id=project_id,
                    loki_connection_id=loki_connection_id,
                    label_name=label_name,
                    label_value=value,
                )
                self._session.add(service)
            service.last_seen_at = seen_at
            services.append(service)
        return services

    def add(self, entity: object) -> None:
        self._session.add(entity)

    async def delete(self, entity: object) -> None:
        await self._session.delete(entity)

    async def flush(self) -> None:
        await self._session.flush()
