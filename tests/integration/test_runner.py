"""The investigation runner against a real database schema, a fake Loki and a scripted model."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx2
from sqlalchemy import select

from app.ai.providers.base import AssistantTurn, LLMUnavailableError
from app.core.runtime import Runtime
from app.integrations.factory import ConnectionClientFactory
from app.integrations.loki.client import to_ns
from app.investigations.runner import InvestigationRunner
from app.models import (
    Investigation,
    InvestigationReport,
    InvestigationStep,
    LogEvidence,
    UsageRecord,
)
from app.models.enums import InvestigationStatus, ReportOrigin, StepKind
from app.services.investigations import cancel_key
from tests.factories import seed_investigation, seed_tenant
from tests.fakes import FakeConversation, FakeLoki, FakeProvider, Step, text_turn, tool_turn

END = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=1)
START = END - timedelta(hours=1)


def fake_loki() -> FakeLoki:
    t = to_ns(START + timedelta(minutes=30))
    return FakeLoki(
        streams=[
            (
                {"app": "api", "pod": "api-1"},
                [
                    (
                        t,
                        (
                            'level=error msg="POST /orders failed" status=500 err="db: connection'
                            ' refused" password=hunter2'
                        ),
                    ),
                    (
                        t + 5_000_000_000,
                        (
                            'level=error msg="POST /orders failed" status=500 err="db: connection'
                            ' refused"'
                        ),
                    ),
                ],
            ),
            ({"app": "db"}, [(t - 1_000_000_000, 'level=error msg="too many connections"')]),
        ]
    )


def cite_db_error(conversation: FakeConversation) -> str:
    patterns = conversation.result_payloads()[0]["patterns"]
    db_refs = next(p["refs"] for p in patterns if p["service"] == "db")
    return json.dumps(
        {
            "summary": "The database rejects connections.",
            "evidence_sufficient": True,
            "confidence": "medium",
            "affected_services": ["api", "db"],
            "observations": [
                {"statement": "db has too many connections", "evidence_refs": db_refs}
            ],
            "hypotheses": [],
            "unknowns": [],
            "recommendations": [
                {
                    "action": "Raise max_connections",
                    "rationale": "pool saturation",
                    "priority": "high",
                }
            ],
        }
    )


def make_runner(runtime: Runtime, script: list[Step], loki: FakeLoki) -> InvestigationRunner:
    async def resolver(host: str, port: int) -> list[str]:
        return ["93.184.216.34"]

    clients = ConnectionClientFactory(
        runtime.settings,
        runtime.outbound_policy,
        runtime.secret_box,
        transport=httpx2.MockTransport(loki.handle),
        resolver=resolver,
    )
    provider = FakeProvider(script)
    return InvestigationRunner(
        runtime, provider_factory=lambda _s, _p: provider, client_factory=clients
    )


async def test_completed_investigation_persists_report_evidence_steps_and_usage(
    runtime: Runtime,
) -> None:
    tenant = await seed_tenant(runtime)
    investigation = await seed_investigation(runtime, tenant, start=START, end=END)
    runner = make_runner(
        runtime, [tool_turn(("filter_errors", {})), text_turn(cite_db_error)], fake_loki()
    )

    status = await runner.run(investigation.id)

    assert status is InvestigationStatus.COMPLETED
    async with runtime.session_factory() as session:
        row = await session.get(Investigation, investigation.id)
        report = await session.scalar(select(InvestigationReport))
        evidence = list(await session.scalars(select(LogEvidence)))
        steps = list(
            await session.scalars(select(InvestigationStep).order_by(InvestigationStep.sequence))
        )
        usage = await session.scalar(select(UsageRecord))
    assert row is not None and row.status is InvestigationStatus.COMPLETED
    assert (row.llm_turns, row.tool_calls_count, row.stop_reason) == (2, 1, "completed")
    assert row.started_at is not None and row.finished_at is not None
    assert report is not None and report.origin is ReportOrigin.AGENT
    assert report.content["queries_executed"][0]["tool"] == "filter_errors"
    assert [e.service for e in evidence] == ["db"]  # only cited evidence is stored
    assert report.content["timeline"][0]["ref"] == evidence[0].ref
    assert [s.kind for s in steps] == [StepKind.LLM_CALL, StepKind.TOOL_CALL, StepKind.LLM_CALL]
    assert usage is not None and usage.requests == 2
    # Configured model claude-opus-5-5:
    # (2500 input x $4 + 500 output x $20 + 500 cache reads x $0.20) / 1M
    assert usage.estimated_cost_usd == Decimal("0.020100") == row.estimated_cost_usd


async def test_provider_failure_produces_a_fallback_report_from_collected_evidence(
    runtime: Runtime,
) -> None:
    tenant = await seed_tenant(runtime)
    investigation = await seed_investigation(runtime, tenant, start=START, end=END)

    def fail(_conversation: FakeConversation) -> AssistantTurn:
        raise LLMUnavailableError("upstream overloaded", provider="fake")

    runner = make_runner(runtime, [tool_turn(("filter_errors", {})), fail], fake_loki())

    status = await runner.run(investigation.id)

    assert status is InvestigationStatus.FAILED
    async with runtime.session_factory() as session:
        row = await session.get(Investigation, investigation.id)
        report = await session.scalar(select(InvestigationReport))
        evidence = list(await session.scalars(select(LogEvidence)))
    assert row is not None and row.error_message == "upstream overloaded"
    assert report is not None and report.origin is ReportOrigin.FALLBACK
    assert report.content["observations"] and not report.content["hypotheses"]
    assert all("hunter2" not in e.line for e in evidence)


async def test_runner_only_claims_queued_investigations(runtime: Runtime) -> None:
    tenant = await seed_tenant(runtime)
    investigation = await seed_investigation(runtime, tenant, start=START, end=END)
    runner = make_runner(runtime, [text_turn(cite_db_error)], fake_loki())
    async with runtime.session_factory() as session:
        row = await session.get(Investigation, investigation.id)
        assert row is not None
        row.status = InvestigationStatus.CANCELLED
        await session.commit()

    assert await runner.run(investigation.id) is None


async def test_cancel_flag_stops_the_run_without_a_report(runtime: Runtime) -> None:
    tenant = await seed_tenant(runtime)
    investigation = await seed_investigation(runtime, tenant, start=START, end=END)
    await runtime.redis.set(cancel_key(investigation.id), "1")
    runner = make_runner(runtime, [text_turn(cite_db_error)], fake_loki())

    status = await runner.run(investigation.id)

    assert status is InvestigationStatus.CANCELLED
    async with runtime.session_factory() as session:
        assert await session.scalar(select(InvestigationReport)) is None
    assert not await runtime.redis.exists(cancel_key(investigation.id))
