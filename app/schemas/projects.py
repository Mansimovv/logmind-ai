from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field

from app.schemas.common import APIModel

SLUG_PATTERN = r"^[a-z0-9][a-z0-9-]{0,62}[a-z0-9]?$"


class ProjectCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    slug: str | None = Field(default=None, pattern=SLUG_PATTERN)
    description: str | None = Field(default=None, max_length=2000)
    stack: str | None = Field(default=None, max_length=200)


class ProjectUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=2000)
    stack: str | None = Field(default=None, max_length=200)


class ProjectRead(APIModel):
    id: UUID
    organization_id: UUID
    name: str
    slug: str
    description: str | None
    stack: str | None
    created_at: datetime
    updated_at: datetime
