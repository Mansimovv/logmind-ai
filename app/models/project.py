from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from sqlalchemy import ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from app.models.connection import GrafanaConnection, LokiConnection, Service
    from app.models.organization import Organization


class Project(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "projects"
    __table_args__ = (UniqueConstraint("organization_id", "slug"),)

    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str] = mapped_column(String(120))
    slug: Mapped[str] = mapped_column(String(64))
    description: Mapped[str | None] = mapped_column(Text)
    # Free-form technology hint given to the AI ("django on kubernetes", "node + docker").
    stack: Mapped[str | None] = mapped_column(String(200))

    organization: Mapped[Organization] = relationship(back_populates="projects")
    grafana_connections: Mapped[list[GrafanaConnection]] = relationship(
        back_populates="project", cascade="all, delete-orphan", passive_deletes=True
    )
    loki_connections: Mapped[list[LokiConnection]] = relationship(
        back_populates="project", cascade="all, delete-orphan", passive_deletes=True
    )
    services: Mapped[list[Service]] = relationship(
        back_populates="project", cascade="all, delete-orphan", passive_deletes=True
    )
