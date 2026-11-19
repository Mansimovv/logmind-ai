"""The agent loop with a scripted model and an in-memory Loki."""

import json
from typing import Any

from app.ai.agents.investigator import AgentBudgets, InvestigationAgent, StopCode
from app.ai.providers.base import AssistantTurn, GenerationSettings, LLMUnavailableError
from app.ai.tools.log_tools import TOOLS
from app.ai.tools.registry import ToolExecution, ToolRegistry
from app.investigations.report import validate_report
from tests.fakes import FakeConversation, FakeProvider, text_turn, tool_turn
from tests.integration.test_tools import make_context, scenario


class RecordingObserver:
    def __init__(self) -> None:
        self.turns: list[AssistantTurn] = []
        self.executions: list[ToolExecution] = []

    async def on_llm_turn(self, turn: AssistantTurn, *, duration_ms: int) -> None:
        self.turns.append(turn)

    async def on_tool_execution(self, execution: ToolExecution) -> None:
        self.executions.append(execution)


def budgets(**overrides: Any) -> AgentBudgets:
    values = {
        "max_tool_calls": 10,
        "max_llm_turns": 10,
        "max_duration_seconds": 300,
        "max_total_tokens": 1_000_000,
        "max_context_tokens": 150_000,
    }
    values.update(overrides)
    return AgentBudgets(**values)


def make_agent(
    provider: FakeProvider, observer: RecordingObserver, *, cancelled: bool = False, **budget: Any
) -> InvestigationAgent:
    async def is_cancelled() -> bool:
        return cancelled

    return InvestigationAgent(
        provider,
        GenerationSettings(model="fake-model", max_output_tokens=4000),
        ToolRegistry(TOOLS, max_result_chars=12_000),
        budgets(**budget),
        observer=observer,
        is_cancelled=is_cancelled,
    )


def report_citing_first_error(conversation: FakeConversation) -> str:
    """The scripted model cites the reference it actually received from filter_errors."""
    patterns = conversation.result_payloads()[0]["patterns"]
    db = next(p for p in patterns if p["service"] == "db-proxy")
    return json.dumps(
        {
            "summary": "Orders fail because db-proxy refuses connections.",
            "evidence_sufficient": True,
            "confidence": "high",
            "affected_services": ["api", "db-proxy"],
            "observations": [
                {"statement": "db-proxy pool exhausted", "evidence_refs": db["refs"]},
                {"statement": "an invented fact", "evidence_refs": ["E999"]},
            ],
            "hypotheses": [
                {
                    "statement": "pool too small",
                    "strength": "strong",
                    "reasoning": "r",
                    "evidence_refs": ["E998"],
                }
            ],
            "unknowns": [],
            "recommendations": [
                {"action": "Check pool size", "rationale": "r", "priority": "high"}
            ],
        }
    )


async def test_agent_investigates_and_returns_a_validated_report() -> None:
    provider = FakeProvider(
        [tool_turn(("filter_errors", {})), text_turn(report_citing_first_error)]
    )
    observer = RecordingObserver()
    ctx = make_context(scenario())

    result = await make_agent(provider, observer).run("Why do orders fail?", ctx)

    assert result.stop_reason == StopCode.COMPLETED and result.failure is None
    assert (result.llm_turns, result.tool_calls) == (2, 1)
    assert result.usage.total_tokens == 1000 + 100 + 1500 + 400 + 500
    conversation = provider.conversations[0]
    assert conversation.user_messages == ["Why do orders fail?"]
    assert conversation.allow_tools_history == [True, True]

    assert result.draft is not None
    validated = validate_report(result.draft, ctx.evidence)
    assert [o.statement for o in validated.draft.observations] == ["db-proxy pool exhausted"]
    assert any("an invented fact" in u for u in validated.draft.unknowns)
    assert validated.draft.hypotheses[0].strength == "weak"  # its only reference did not exist
    assert {item.service for item in validated.cited} == {"db-proxy"}


async def test_tool_budget_forces_a_final_answer_without_tools() -> None:
    final = text_turn(report_citing_first_error)
    provider = FakeProvider([tool_turn(("filter_errors", {}), ("discover_services", {})), final])
    observer = RecordingObserver()

    result = await make_agent(provider, observer, max_tool_calls=1).run(
        "q", make_context(scenario())
    )

    conversation = provider.conversations[0]
    assert result.stop_reason == StopCode.TOOL_CALLS and result.draft is not None
    assert result.tool_calls == 1
    assert observer.executions[1].summary == "rejected: tool budget exhausted"
    assert conversation.allow_tools_history == [True, False]
    assert "budget reached" in conversation.notes[0]


async def test_invalid_report_gets_one_repair_attempt() -> None:
    provider = FakeProvider(
        [
            tool_turn(("filter_errors", {})),
            text_turn("not json"),
            text_turn(report_citing_first_error),
        ]
    )

    result = await make_agent(provider, RecordingObserver()).run("q", make_context(scenario()))

    conversation = provider.conversations[0]
    assert result.draft is not None and result.stop_reason == StopCode.COMPLETED
    assert "not a valid report" in conversation.user_messages[-1]
    assert conversation.allow_tools_history[-1] is False


async def test_second_invalid_report_fails_without_a_draft() -> None:
    provider = FakeProvider([text_turn("{}"), text_turn("still bad")])

    result = await make_agent(provider, RecordingObserver()).run("q", make_context(scenario()))

    assert result.draft is None and result.stop_reason == StopCode.INVALID_REPORT


async def test_provider_errors_end_the_run_with_a_failure() -> None:
    def boom(_conversation: FakeConversation) -> AssistantTurn:
        raise LLMUnavailableError("Anthropic API unreachable", provider="fake")

    provider = FakeProvider([tool_turn(("filter_errors", {})), boom])

    result = await make_agent(provider, RecordingObserver()).run("q", make_context(scenario()))

    assert result.stop_reason == StopCode.PROVIDER_ERROR
    assert result.failure == "Anthropic API unreachable"
    assert result.tool_calls == 1


async def test_cancellation_stops_before_the_next_model_turn() -> None:
    provider = FakeProvider([text_turn("{}")])

    result = await make_agent(provider, RecordingObserver(), cancelled=True).run(
        "q", make_context(scenario())
    )

    assert result.stop_reason == StopCode.CANCELLED and result.llm_turns == 0
