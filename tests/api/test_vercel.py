"""Serverless (Vercel) mode: internal endpoints, Telegram webhook, HTTP queue and settings."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx2
import pytest
from fakeredis import FakeAsyncRedis

from app.core.config import VERCEL_MAX_INVESTIGATION_SECONDS, normalize_database_url
from app.core.runtime import Runtime
from app.main import create_app
from app.models import Base
from app.workers.queue import HttpInvestigationQueue
from tests.api.conftest import API, FakeQueue
from tests.conftest import make_settings

SECRET = "cron-secret-with-enough-length"
AUTH = {"Authorization": f"Bearer {SECRET}"}
VERCEL = {"vercel": True, "cron_secret": SECRET, "public_base_url": "https://logmind.example/"}


class FakeDispatcher:
    def __init__(self) -> None:
        self.update_ids: list[int] = []

    async def feed_update(self, bot: Any, update: Any) -> None:
        self.update_ids.append(update.update_id)


@pytest.fixture
async def vercel_runtime(tmp_path: Path) -> AsyncIterator[Runtime]:
    settings = make_settings(f"sqlite+aiosqlite:///{tmp_path / 'test.db'}", **VERCEL)
    rt = Runtime.create(settings, redis=FakeAsyncRedis(decode_responses=True))
    async with rt.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield rt
    await rt.close()


@pytest.fixture
async def client(vercel_runtime: Runtime) -> AsyncIterator[httpx2.AsyncClient]:
    app = create_app(runtime=vercel_runtime, queue=FakeQueue())
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://testserver"
    ) as http:
        http.app = app  # type: ignore[attr-defined]
        yield http


async def test_internal_routes_exist_only_on_vercel(api: API) -> None:
    assert (await api.client.get("/internal/cron", headers=AUTH)).status_code == 404
    assert (await api.client.post("/telegram/webhook", json={})).status_code == 404


async def test_internal_routes_require_the_secret(client: httpx2.AsyncClient) -> None:
    run = f"/internal/investigations/{uuid4()}/run"
    assert (await client.get("/internal/cron")).status_code == 401
    assert (await client.post(run, headers={"Authorization": "Bearer nope"})).status_code == 401


async def test_cron_and_run_without_telegram(client: httpx2.AsyncClient) -> None:
    response = await client.get("/internal/cron", headers=AUTH)
    assert response.json() == {"reaped": 0, "telegram_webhook": False}
    # An unknown (or already claimed) investigation is skipped, not an error.
    response = await client.post(f"/internal/investigations/{uuid4()}/run", headers=AUTH)
    assert response.status_code == 200
    assert response.json() == {"status": None}


async def test_webhook_checks_secret_and_handles_each_update_once(
    client: httpx2.AsyncClient, vercel_runtime: Runtime
) -> None:
    update = {"update_id": 7001}
    assert (await client.post("/telegram/webhook", json=update)).status_code == 404

    dispatcher = FakeDispatcher()
    client.app.state.bot = object()  # type: ignore[attr-defined]
    client.app.state.dispatcher = dispatcher  # type: ignore[attr-defined]
    assert (await client.post("/telegram/webhook", json=update)).status_code == 401

    headers = {"X-Telegram-Bot-Api-Secret-Token": vercel_runtime.settings.telegram_webhook_secret}
    for _ in range(2):  # Telegram re-sends an update it considers timed out
        assert (await client.post("/telegram/webhook", json=update, headers=headers)).is_success
    assert dispatcher.update_ids == [7001]


async def test_http_queue_calls_the_run_endpoint() -> None:
    settings = make_settings("sqlite+aiosqlite:///:memory:", **VERCEL)
    investigation_id = uuid4()
    outcomes: list[Any] = [httpx2.Response(200, json={}), httpx2.ReadTimeout("still running")]
    seen: list[httpx2.Request] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    queue = HttpInvestigationQueue(settings, transport=httpx2.MockTransport(handle))
    await queue.enqueue(investigation_id)
    await queue.enqueue(investigation_id)  # no answer yet = accepted and running
    assert str(seen[0].url) == (
        f"https://logmind.example/internal/investigations/{investigation_id}/run"
    )
    assert seen[0].headers["authorization"] == f"Bearer {SECRET}"

    outcomes.append(httpx2.Response(401))
    with pytest.raises(httpx2.HTTPStatusError):
        await queue.enqueue(investigation_id)
    await queue.close()


def test_vercel_settings() -> None:
    settings = make_settings(
        "sqlite+aiosqlite:///:memory:", investigation_max_duration_seconds=900, **VERCEL
    )
    assert settings.investigation_max_duration_seconds == VERCEL_MAX_INVESTIGATION_SECONDS
    assert settings.base_url == "https://logmind.example"
    with pytest.raises(ValueError, match="CRON_SECRET"):
        make_settings("sqlite+aiosqlite:///:memory:", vercel=True)
    with pytest.raises(ValueError, match="claude_code"):
        make_settings("sqlite+aiosqlite:///:memory:", ai_provider="claude_code", **VERCEL)


def test_libpq_urls_are_rewritten_for_asyncpg() -> None:
    assert (
        normalize_database_url(
            "postgresql://u:p%40ss@db.example.com/app?sslmode=require&channel_binding=require"
        )
        == "postgresql+asyncpg://u:p%40ss@db.example.com/app?ssl=require"
    )
    untouched = "postgresql+asyncpg://u:p@localhost:5432/app"
    assert normalize_database_url(untouched) == untouched


def test_pasted_pooler_url_with_raw_password() -> None:
    assert (
        normalize_database_url(
            "postgresql://app.ref:pa!@#.@pooler.example.com:6543/db?pgbouncer=true"
        )
        == "postgresql+asyncpg://app.ref:pa%21%40%23.@pooler.example.com:6543/db"
        "?prepared_statement_cache_size=0"
    )


def test_upstash_kv_url_is_used_for_redis() -> None:
    settings = make_settings("sqlite+aiosqlite:///:memory:", kv_url="rediss://kv.example:6379")
    assert settings.redis_url == "rediss://kv.example:6379"
