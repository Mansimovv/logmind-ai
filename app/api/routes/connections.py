"""Grafana and Loki connections. Responses never include credentials: only `has_credentials`."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Response, status

from app.api.deps import SessionDep, connection_service
from app.schemas.connections import (
    ConnectionTestResult,
    DatasourceDiscoveryRequest,
    DatasourceDiscoveryResult,
    DataSourceRead,
    GrafanaConnectionCreate,
    GrafanaConnectionRead,
    GrafanaConnectionUpdate,
    LokiConnectionCreate,
    LokiConnectionRead,
    LokiConnectionUpdate,
    ServiceDiscoveryResult,
    ServiceRead,
)
from app.services.connections import ConnectionService, grafana_to_read, loki_to_read

router = APIRouter(tags=["connections"])
Connections = Annotated[ConnectionService, Depends(connection_service)]


# --- Grafana --------------------------------------------------------------------------------
@router.get(
    "/projects/{project_id}/grafana-connections", response_model=list[GrafanaConnectionRead]
)
async def list_grafana(project_id: UUID, connections: Connections) -> list[GrafanaConnectionRead]:
    return [grafana_to_read(c) for c in await connections.list_grafana(project_id)]


@router.post(
    "/projects/{project_id}/grafana-connections",
    response_model=GrafanaConnectionRead,
    status_code=status.HTTP_201_CREATED,
)
async def create_grafana(
    project_id: UUID, data: GrafanaConnectionCreate, connections: Connections, session: SessionDep
) -> GrafanaConnectionRead:
    connection = await connections.create_grafana(project_id, data)
    await session.commit()
    return grafana_to_read(await connections.get_grafana(connection.id))


@router.get("/grafana-connections/{connection_id}", response_model=GrafanaConnectionRead)
async def get_grafana(connection_id: UUID, connections: Connections) -> GrafanaConnectionRead:
    return grafana_to_read(await connections.get_grafana(connection_id))


@router.patch("/grafana-connections/{connection_id}", response_model=GrafanaConnectionRead)
async def update_grafana(
    connection_id: UUID,
    data: GrafanaConnectionUpdate,
    connections: Connections,
    session: SessionDep,
) -> GrafanaConnectionRead:
    await connections.update_grafana(connection_id, data)
    await session.commit()
    return grafana_to_read(await connections.get_grafana(connection_id))


@router.delete("/grafana-connections/{connection_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_grafana(
    connection_id: UUID, connections: Connections, session: SessionDep
) -> Response:
    await connections.delete_grafana(connection_id)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/grafana-connections/{connection_id}/test", response_model=ConnectionTestResult)
async def test_grafana(
    connection_id: UUID, connections: Connections, session: SessionDep
) -> ConnectionTestResult:
    result = await connections.test_grafana(connection_id)
    await session.commit()
    return result


@router.post(
    "/grafana-connections/{connection_id}/discover-datasources",
    response_model=DatasourceDiscoveryResult,
)
async def discover_datasources(
    connection_id: UUID,
    data: DatasourceDiscoveryRequest,
    connections: Connections,
    session: SessionDep,
) -> DatasourceDiscoveryResult:
    result = await connections.discover_datasources(
        connection_id, create_loki_connections=data.create_loki_connections
    )
    await session.commit()
    return result


@router.get("/grafana-connections/{connection_id}/datasources", response_model=list[DataSourceRead])
async def list_datasources(connection_id: UUID, connections: Connections) -> list[DataSourceRead]:
    return [
        DataSourceRead.model_validate(d) for d in await connections.list_datasources(connection_id)
    ]


# --- Loki -----------------------------------------------------------------------------------
@router.get("/projects/{project_id}/loki-connections", response_model=list[LokiConnectionRead])
async def list_loki(project_id: UUID, connections: Connections) -> list[LokiConnectionRead]:
    return [loki_to_read(c) for c in await connections.list_loki(project_id)]


@router.post(
    "/projects/{project_id}/loki-connections",
    response_model=LokiConnectionRead,
    status_code=status.HTTP_201_CREATED,
)
async def create_loki(
    project_id: UUID, data: LokiConnectionCreate, connections: Connections, session: SessionDep
) -> LokiConnectionRead:
    connection = await connections.create_loki(project_id, data)
    await session.commit()
    return loki_to_read(await connections.get_loki(connection.id))


@router.get("/loki-connections/{connection_id}", response_model=LokiConnectionRead)
async def get_loki(connection_id: UUID, connections: Connections) -> LokiConnectionRead:
    return loki_to_read(await connections.get_loki(connection_id))


@router.patch("/loki-connections/{connection_id}", response_model=LokiConnectionRead)
async def update_loki(
    connection_id: UUID, data: LokiConnectionUpdate, connections: Connections, session: SessionDep
) -> LokiConnectionRead:
    await connections.update_loki(connection_id, data)
    await session.commit()
    return loki_to_read(await connections.get_loki(connection_id))


@router.delete("/loki-connections/{connection_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_loki(
    connection_id: UUID, connections: Connections, session: SessionDep
) -> Response:
    await connections.delete_loki(connection_id)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/loki-connections/{connection_id}/test", response_model=ConnectionTestResult)
async def test_loki(
    connection_id: UUID, connections: Connections, session: SessionDep
) -> ConnectionTestResult:
    result = await connections.test_loki(connection_id)
    await session.commit()
    return result


@router.post(
    "/loki-connections/{connection_id}/discover-services", response_model=ServiceDiscoveryResult
)
async def discover_services(
    connection_id: UUID, connections: Connections, session: SessionDep
) -> ServiceDiscoveryResult:
    label, services = await connections.discover_services(connection_id)
    await session.commit()
    return ServiceDiscoveryResult(
        service_label=label, services=[ServiceRead.model_validate(s) for s in services]
    )


@router.get("/projects/{project_id}/services", response_model=list[ServiceRead])
async def list_services(project_id: UUID, connections: Connections) -> list[ServiceRead]:
    return [ServiceRead.model_validate(s) for s in await connections.list_services(project_id)]
