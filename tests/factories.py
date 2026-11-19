"""Database seed helpers for service, runner and API tests."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime

from app.core.runtime import Runtime
from app.core.security import hash_password
from app.models import (
    Investigation,
    LokiConnection,
    Organization,
    Project,
    User,
)
from app.models.enums import (
    ConnectionStatus,
    InvestigationSource,
    InvestigationStatus,
    LokiAuthMethod,
    LokiMode,
    UserRole,
)

PASSWORD = "correct-horse-battery"


@dataclass
class Tenant:
    organization: Organization
    owner: User
    member: User
    viewer: User
    project: Project
    loki: LokiConnection


async def seed_tenant(runtime: Runtime, *, slug: str = "acme") -> Tenant:
    password_hash = hash_password(PASSWORD)
    async with runtime.session_factory() as session:
        org = Organization(id=uuid.uuid4(), name=slug.title(), slug=slug)
        users = {
            role: User(
                id=uuid.uuid4(),
                organization_id=org.id,
                email=f"{role.value}@{slug}.test",
                display_name=role.value.title(),
                role=role,
                password_hash=password_hash,
                is_active=True,
            )
            for role in (UserRole.OWNER, UserRole.MEMBER, UserRole.VIEWER)
        }
        project = Project(
            id=uuid.uuid4(),
            organization_id=org.id,
            name="Shop",
            slug="shop",
            stack="FastAPI, PostgreSQL",
        )
        loki = LokiConnection(
            id=uuid.uuid4(),
            project_id=project.id,
            name="prod-loki",
            mode=LokiMode.DIRECT,
            base_url="https://loki.example.com",
            auth_method=LokiAuthMethod.NONE,
            verify_tls=True,
            is_default=True,
            service_label="app",
            status=ConnectionStatus.HEALTHY,
        )
        session.add_all([org, *users.values(), project, loki])
        await session.commit()
    return Tenant(
        org, users[UserRole.OWNER], users[UserRole.MEMBER], users[UserRole.VIEWER], project, loki
    )


async def seed_investigation(
    runtime: Runtime,
    tenant: Tenant,
    *,
    start: datetime,
    end: datetime,
    question: str = "Why do orders fail?",
) -> Investigation:
    async with runtime.session_factory() as session:
        investigation = Investigation(
            organization_id=tenant.organization.id,
            project_id=tenant.project.id,
            created_by_user_id=tenant.member.id,
            source=InvestigationSource.API,
            question=question,
            status=InvestigationStatus.QUEUED,
            time_range_start=start,
            time_range_end=end,
            ai_provider="anthropic",
            ai_model="claude-opus-5-5",
        )
        session.add(investigation)
        await session.commit()
        return investigation
