"""Observability connections. Credentials live in `connection_secrets`, never on these rows."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    LargeBinary,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin, str_enum
from app.models.enums import ConnectionStatus, GrafanaAuthMethod, LokiAuthMethod, LokiMode

if TYPE_CHECKING:
    from app.models.project import Project


class GrafanaConnection(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "grafana_connections"
    __table_args__ = (UniqueConstraint("project_id", "name"),)

    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str] = mapped_column(String(120))
    base_url: Mapped[str] = mapped_column(String(2048))
    auth_method: Mapped[GrafanaAuthMethod] = mapped_column(str_enum(GrafanaAuthMethod))
    verify_tls: Mapped[bool] = mapped_column(Boolean, default=True)
    status: Mapped[ConnectionStatus] = mapped_column(
        str_enum(ConnectionStatus), default=ConnectionStatus.UNKNOWN
    )
    last_checked_at: Mapped[datetime | None]
    last_error: Mapped[str | None] = mapped_column(String(500))
    grafana_version: Mapped[str | None] = mapped_column(String(64))

    project: Mapped[Project] = relationship(back_populates="grafana_connections")
    secret: Mapped[ConnectionSecret | None] = relationship(
        foreign_keys="ConnectionSecret.grafana_connection_id",
        cascade="all, delete-orphan",
        passive_deletes=True,
        uselist=False,
    )
    datasources: Mapped[list[DataSource]] = relationship(
        back_populates="grafana_connection", cascade="all, delete-orphan", passive_deletes=True
    )


class LokiConnection(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """How to reach one Loki: directly, or through a Grafana datasource proxy."""

    __tablename__ = "loki_connections"
    __table_args__ = (
        UniqueConstraint("project_id", "name"),
        CheckConstraint(
            "(mode = 'direct' AND base_url IS NOT NULL) OR "
            "(mode = 'grafana_proxy' AND grafana_connection_id IS NOT NULL "
            "AND datasource_uid IS NOT NULL)",
            name="mode_target",
        ),
        Index(
            "uq_loki_connections_default_per_project",
            "project_id",
            unique=True,
            postgresql_where=text("is_default"),
            sqlite_where=text("is_default"),
        ),
    )

    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str] = mapped_column(String(120))
    mode: Mapped[LokiMode] = mapped_column(str_enum(LokiMode))
    base_url: Mapped[str | None] = mapped_column(String(2048))
    grafana_connection_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("grafana_connections.id", ondelete="CASCADE"), index=True
    )
    datasource_uid: Mapped[str | None] = mapped_column(String(128))
    auth_method: Mapped[LokiAuthMethod] = mapped_column(
        str_enum(LokiAuthMethod), default=LokiAuthMethod.NONE
    )
    tenant_id: Mapped[str | None] = mapped_column(String(128))
    verify_tls: Mapped[bool] = mapped_column(Boolean, default=True)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)
    # Label that identifies a service in this Loki (service_name, app, job, ...); discovered.
    service_label: Mapped[str | None] = mapped_column(String(128))
    status: Mapped[ConnectionStatus] = mapped_column(
        str_enum(ConnectionStatus), default=ConnectionStatus.UNKNOWN
    )
    last_checked_at: Mapped[datetime | None]
    last_error: Mapped[str | None] = mapped_column(String(500))
    loki_version: Mapped[str | None] = mapped_column(String(64))

    project: Mapped[Project] = relationship(back_populates="loki_connections")
    grafana_connection: Mapped[GrafanaConnection | None] = relationship()
    secret: Mapped[ConnectionSecret | None] = relationship(
        foreign_keys="ConnectionSecret.loki_connection_id",
        cascade="all, delete-orphan",
        passive_deletes=True,
        uselist=False,
    )


class ConnectionSecret(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Encrypted credentials for exactly one connection (AES-256-GCM, see app.core.crypto)."""

    __tablename__ = "connection_secrets"
    __table_args__ = (
        CheckConstraint(
            "(CASE WHEN grafana_connection_id IS NULL THEN 0 ELSE 1 END) + "
            "(CASE WHEN loki_connection_id IS NULL THEN 0 ELSE 1 END) = 1",
            name="single_owner",
        ),
    )

    grafana_connection_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("grafana_connections.id", ondelete="CASCADE"), unique=True
    )
    loki_connection_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("loki_connections.id", ondelete="CASCADE"), unique=True
    )
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary)
    key_id: Mapped[str] = mapped_column(String(32))

    @staticmethod
    def associated_data(owner_kind: str, owner_id: uuid.UUID) -> bytes:
        return f"logmind:connection-secret:{owner_kind}:{owner_id}".encode()


class DataSource(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A datasource discovered in Grafana. Non-Loki types are kept for future integrations
    (Prometheus metrics, Tempo traces)."""

    __tablename__ = "datasources"
    __table_args__ = (UniqueConstraint("grafana_connection_id", "uid"),)

    grafana_connection_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("grafana_connections.id", ondelete="CASCADE"), index=True
    )
    uid: Mapped[str] = mapped_column(String(128))
    name: Mapped[str] = mapped_column(String(255))
    type: Mapped[str] = mapped_column(String(100), index=True)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)
    access: Mapped[str | None] = mapped_column(String(20))

    grafana_connection: Mapped[GrafanaConnection] = relationship(back_populates="datasources")


class Service(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A service observed in Loki labels (e.g. service_name="auth-api")."""

    __tablename__ = "services"
    __table_args__ = (UniqueConstraint("loki_connection_id", "label_name", "label_value"),)

    project_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), index=True
    )
    loki_connection_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("loki_connections.id", ondelete="CASCADE")
    )
    label_name: Mapped[str] = mapped_column(String(128))
    label_value: Mapped[str] = mapped_column(String(255))
    last_seen_at: Mapped[datetime | None]

    project: Mapped[Project] = relationship(back_populates="services")
