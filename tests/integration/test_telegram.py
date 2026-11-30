"""Telegram bot behaviour (service layer, no Telegram API calls) and message formatting."""

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import httpx2
import pytest
from sqlalchemy import select

from app.core.errors import ValidationFailedError
from app.core.runtime import Runtime
from app.integrations.factory import ConnectionClientFactory
from app.integrations.loki.client import to_ns
from app.models import (
    ConnectionSecret,
    Investigation,
    InvestigationReport,
    Project,
    TelegramAccount,
    UsageRecord,
)
from app.models.enums import Confidence, InvestigationSource, InvestigationStatus, ReportOrigin
from app.services.actor import Actor
from app.services.users import TelegramLinkService
from app.telegram.formatting import TELEGRAM_LIMIT, format_report, split_message
from app.telegram.service import Reply, TelegramBotService
from tests.factories import Tenant, seed_tenant
from tests.fakes import FakeLoki, FakeProvider, text_turn, tool_turn

TG_USER = 424242


@dataclass
class FakeQueue:
    enqueued: list[UUID] = field(default_factory=list)

    async def enqueue(self, investigation_id: UUID) -> None:
        self.enqueued.append(investigation_id)


def client_factory(runtime: Runtime, loki: FakeLoki) -> ConnectionClientFactory:
    async def resolver(host: str, port: int) -> list[str]:
        return ["93.184.216.34"]

    return ConnectionClientFactory(
        runtime.settings,
        runtime.outbound_policy,
        runtime.secret_box,
        transport=httpx2.MockTransport(loki.handle),
        resolver=resolver,
    )


async def link(runtime: Runtime, tenant: Tenant) -> tuple[Actor, TelegramAccount]:
    async with runtime.session_factory() as session:
        links = TelegramLinkService(session, runtime.redis, runtime.settings)
        code, _ = await links.create_code(Actor.from_user(tenant.owner), tenant.owner.id)
        svc = TelegramBotService(session, runtime, FakeQueue())
        reply = await svc.link(code, telegram_user_id=TG_USER, chat_id=TG_USER, username="ops")
        await session.commit()
    assert "Linked to LogMind as <b>Owner</b>" in reply.text
    async with runtime.session_factory() as session:
        resolved = await TelegramLinkService(session, runtime.redis, runtime.settings).resolve(
            TG_USER
        )
    assert resolved is not None
    return resolved


async def test_link_codes_are_single_use(runtime: Runtime) -> None:
    tenant = await seed_tenant(runtime)
    async with runtime.session_factory() as session:
        links = TelegramLinkService(session, runtime.redis, runtime.settings)
        code, _ = await links.create_code(Actor.from_user(tenant.member), tenant.member.id)
        svc = TelegramBotService(session, runtime, FakeQueue())
        await svc.link(code, telegram_user_id=1, chat_id=1, username=None)
        with pytest.raises(ValidationFailedError):
            await svc.link(code, telegram_user_id=2, chat_id=2, username=None)


async def test_free_text_question_starts_an_investigation_for_the_only_project(
    runtime: Runtime,
) -> None:
    tenant = await seed_tenant(runtime)
    actor, account = await link(runtime, tenant)
    queue = FakeQueue()
    async with runtime.session_factory() as session:
        svc = TelegramBotService(session, runtime, queue)
        account = await session.merge(account)
        target = await svc.resolve_project_for_question(
            actor, account, "Checkout returns 502 since 14:00"
        )
        assert isinstance(target, Project) and target.id == tenant.project.id
        investigation = await svc.start_investigation(
            actor, target, "Checkout returns 502 since 14:00", chat_id=TG_USER, message_id=77
        )

    assert queue.enqueued == [investigation.id]
    assert (investigation.source, investigation.telegram_message_id) == (
        InvestigationSource.TELEGRAM,
        77,
    )


async def test_ambiguous_project_keeps_the_question_and_offers_buttons(runtime: Runtime) -> None:
    tenant = await seed_tenant(runtime)
    actor, account = await link(runtime, tenant)
    async with runtime.session_factory() as session:
        session.add(
            Project(
                id=uuid.uuid4(),
                organization_id=tenant.organization.id,
                name="Billing",
                slug="billing",
            )
        )
        await session.commit()
    async with runtime.session_factory() as session:
        svc = TelegramBotService(session, runtime, FakeQueue())
        account = await session.merge(account)
        named = await svc.resolve_project_for_question(actor, account, "billing api throws errors")
        ambiguous = await svc.resolve_project_for_question(actor, account, "something is slow")
        pending = await svc.pop_pending_question(account)

    assert isinstance(named, Project) and named.slug == "billing"
    assert isinstance(ambiguous, Reply) and len(ambiguous.buttons) == 2
    assert ambiguous.buttons[0][0][1].startswith("run:")
    assert pending == "something is slow"


async def test_errors_command_scans_without_ai(runtime: Runtime) -> None:
    tenant = await seed_tenant(runtime)
    actor, account = await link(runtime, tenant)
    now = datetime.now(UTC)
    loki = FakeLoki(
        streams=[
            (
                {"app": "api"},
                [
                    (
                        to_ns(now - timedelta(minutes=m)),
                        'level=error msg="db timeout" request_id=r' + str(m),
                    )
                    for m in (2, 3, 4)
                ],
            )
        ]
    )
    async with runtime.session_factory() as session:
        svc = TelegramBotService(session, runtime, FakeQueue(), client_factory(runtime, loki))
        reply = await svc.errors(actor, await session.merge(account), 30)

    assert "<b>3×</b> api" in reply.text
    assert "3 errors in 1 patterns" in reply.text


async def test_chat_answers_from_the_logs_and_remembers_the_conversation(
    runtime: Runtime,
) -> None:
    tenant = await seed_tenant(runtime)
    actor, account = await link(runtime, tenant)
    now = datetime.now(UTC)
    loki = FakeLoki(
        streams=[
            ({"app": "api"}, [(to_ns(now - timedelta(minutes=2)), 'level=error msg="db timeout"')])
        ]
    )
    provider = FakeProvider(
        [
            tool_turn(("filter_errors", {})),
            text_turn('{"reply": "<b>api</b>: db timeout"}'),
            text_turn("plain answer"),
        ]
    )
    stages: list[str] = []

    async def on_stage(stage: str) -> None:
        stages.append(stage)

    async with runtime.session_factory() as session:
        svc = TelegramBotService(
            session,
            runtime,
            FakeQueue(),
            client_factory(runtime, loki),
            provider_factory=lambda _settings, _name: provider,
        )
        account = await session.merge(account)
        # The inflected project name ("Shopda") selects the project.
        first = await svc.chat(actor, account, "Shopda niyə xəta var?", on_stage=on_stage)
        second = await svc.chat(actor, account, "bəs dünən?", on_stage=on_stage)
        await session.commit()
        usage = (await session.scalars(select(UsageRecord))).all()

    assert (first.text, second.text) == ("<b>api</b>: db timeout", "plain answer")
    assert stages == ["Filtering errors"]
    assert account.selected_project_id == tenant.project.id
    first_briefing, second_briefing = (c.user_messages[0] for c in provider.conversations)
    assert "Active project: Shop" in first_briefing and "<earlier_messages>" not in first_briefing
    assert "developer: Shopda niyə xəta var?" in second_briefing
    assert "assistant: <b>api</b>: db timeout" in second_briefing
    assert "db timeout" in provider.conversations[0].tool_results[0][0].content
    assert [(u.requests, u.investigation_id) for u in usage] == [(2, None), (1, None)]


async def test_chat_without_a_project_offers_no_tools_and_lists_projects(
    runtime: Runtime,
) -> None:
    tenant = await seed_tenant(runtime)
    actor, account = await link(runtime, tenant)
    async with runtime.session_factory() as session:
        session.add(
            Project(
                id=uuid.uuid4(),
                organization_id=tenant.organization.id,
                name="Billing",
                slug="billing",
            )
        )
        await session.commit()
    provider = FakeProvider([text_turn('{"reply": "Which project?"}')])

    async def on_stage(stage: str) -> None:
        raise AssertionError("no tool should run")

    async with runtime.session_factory() as session:
        svc = TelegramBotService(
            session, runtime, FakeQueue(), provider_factory=lambda _settings, _name: provider
        )
        reply = await svc.chat(actor, await session.merge(account), "salam", on_stage=on_stage)

    conversation = provider.conversations[0]
    assert reply.text == "Which project?"
    assert conversation.tools == []
    assert "Available projects: Billing, Shop" in conversation.user_messages[0]


async def test_connect_flow_stores_encrypted_token_and_never_echoes_it(runtime: Runtime) -> None:
    tenant = await seed_tenant(runtime)
    actor, account = await link(runtime, tenant)
    token = "loki-token-that-must-not-leak"
    loki = FakeLoki(
        streams=[
            (
                {"service_name": "checkout"},
                [(to_ns(datetime.now(UTC) - timedelta(minutes=1)), "ok")],
            )
        ]
    )
    async with runtime.session_factory() as session:
        svc = TelegramBotService(session, runtime, FakeQueue(), client_factory(runtime, loki))
        reply = await svc.connect(
            actor,
            await session.merge(account),
            kind="loki",
            url="https://logs.example.org",
            token=token,
        )
        await session.commit()
    async with runtime.session_factory() as session:
        secrets = list(await session.scalars(select(ConnectionSecret)))

    assert "Loki <b>loki-logs.example.org</b>: healthy" in reply.text
    assert "Discovered 1 services" in reply.text
    assert token not in reply.text
    assert len(secrets) == 1 and token.encode() not in secrets[0].ciphertext


async def test_members_cannot_add_connections(runtime: Runtime) -> None:
    tenant = await seed_tenant(runtime)
    _, account = await link(runtime, tenant)
    async with runtime.session_factory() as session:
        svc = TelegramBotService(session, runtime, FakeQueue())
        with pytest.raises(Exception, match="admin or owner"):
            await svc.connect(
                Actor.from_user(tenant.member),
                await session.merge(account),
                kind="loki",
                url="https://x.example.org",
                token=None,
            )


def make_report_pair() -> tuple[Investigation, InvestigationReport]:
    investigation = Investigation(
        id=uuid.uuid4(),
        question="Why <b>does</b> checkout fail?",
        status=InvestigationStatus.COMPLETED,
        started_at=datetime(2026, 11, 18, 10, 0, tzinfo=UTC),
        finished_at=datetime(2026, 11, 18, 10, 1, 30, tzinfo=UTC),
        tool_calls_count=4,
        input_tokens=1000,
        output_tokens=200,
        cache_read_tokens=0,
        cache_write_tokens=0,
        estimated_cost_usd=Decimal("0.012345"),
        ai_model="claude-opus-5-5",
    )
    report = InvestigationReport(
        investigation_id=investigation.id,
        origin=ReportOrigin.AGENT,
        summary="DB pool exhausted & requests time out.",
        confidence=Confidence.MEDIUM,
        evidence_sufficient=True,
        content={
            "affected_services": ["api"],
            "observations": [{"statement": "pool <full>", "evidence_refs": ["E1"]}],
            "hypotheses": [
                {
                    "statement": "too few connections",
                    "strength": "strong",
                    "reasoning": "r",
                    "evidence_refs": ["E1"],
                }
            ],
            "unknowns": [],
            "recommendations": [
                {"action": "Raise pool size", "rationale": "saturation", "priority": "high"}
            ],
            "timeline": [
                {
                    "ref": "E1",
                    "timestamp": "2026-11-18T09:58:00+00:00",
                    "service": "api",
                    "line": "<script>x</script>",
                }
            ],
            "window": {"start": "2026-11-18T09:00:00+00:00", "end": "2026-11-18T10:00:00+00:00"},
        },
    )
    return investigation, report


def test_report_formatting_escapes_html_and_renders_sections() -> None:
    investigation, report = make_report_pair()

    text = format_report(investigation, report)

    assert "<b>Completed</b> in 90s" in text
    assert "Why &lt;b&gt;does&lt;/b&gt; checkout fail?" in text
    assert "DB pool exhausted &amp; requests time out." in text
    assert "pool &lt;full&gt; <code>[E1]</code>" in text
    assert "&lt;script&gt;" in text and "<script>" not in text
    assert "~$0.0123" in text


def test_long_messages_are_split_within_telegram_limits() -> None:
    text = "\n".join(f"<code>line {i} {'x' * 100}</code>" for i in range(200))

    chunks = split_message(text)

    assert len(chunks) > 1
    assert all(len(c) <= TELEGRAM_LIMIT for c in chunks)
    assert all(c.count("<code>") == c.count("</code>") for c in chunks)
    assert "\n".join(chunks) == text
