"""Test configuration. Environment defaults are set before any app module reads settings."""

from __future__ import annotations

import os

os.environ.setdefault("APP_ENV", "test")
os.environ.setdefault(
    "CREDENTIALS_ENCRYPTION_KEYS", "test1:2lXgJ3wGmY0jA2pXzF3rM9sL0q8xR7tV6uW5yZ4aB3c="
)
os.environ.setdefault("JWT_SECRET_KEY", "test-jwt-secret-key-with-at-least-32-chars")
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
os.environ.setdefault("LOG_JSON", "false")

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from fakeredis import FakeAsyncRedis

from app.core.config import Settings
from app.core.runtime import Runtime
from app.models import Base


def make_settings(database_url: str, **overrides: object) -> Settings:
    values: dict[str, object] = {
        "database_url": database_url,
        "anthropic_api_key": "test-anthropic-key",
        "openai_api_key": "test-openai-key",
        "telegram_bot_token": None,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


@pytest.fixture
async def runtime(tmp_path: Path) -> AsyncIterator[Runtime]:
    """A runtime on a fresh database (SQLite file, or TEST_DATABASE_URL for PostgreSQL)."""
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path / 'test.db'}"
    rt = Runtime.create(make_settings(url), redis=FakeAsyncRedis(decode_responses=True))
    async with rt.engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)
        await connection.run_sync(Base.metadata.create_all)
    yield rt
    await rt.close()
