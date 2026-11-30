"""The investigation agent loop: model turn -> validated tool calls -> results, under hard
budgets (tool calls, model turns, wall-clock time, total tokens, context size)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Protocol

from pydantic import ValidationError

from app.ai.prompts.investigator import SYSTEM_PROMPT, budget_notice, repair_notice
from app.ai.providers.base import (
    AssistantTurn,
    GenerationSettings,
    LLMConversation,
    LLMError,
    LLMProvider,
    StopReason,
    TokenUsage,
    ToolResultMessage,
)
from app.ai.providers.schema import strict_json_schema
from app.ai.tools.context import ToolContext
from app.ai.tools.registry import ToolExecution, ToolRegistry
from app.investigations.report import ReportDraft
from app.models.enums import StepStatus

REPORT_SCHEMA_NAME = "investigation_report"
_FINAL_TURN_GRACE_SECONDS = 90.0
_MAX_REPAIRS = 1
_DURATION_SOFT_LIMIT = 0.8
_TOKEN_SOFT_LIMIT = 0.9
_CONTEXT_SOFT_LIMIT = 0.85


class StopCode:
    COMPLETED = "completed"
    TOOL_CALLS = "budget_tool_calls"
    TURNS = "budget_turns"
    DURATION = "budget_duration"
    TOKENS = "budget_tokens"
    CONTEXT = "budget_context"
    CANCELLED = "cancelled"
    REFUSAL = "refusal"
    PROVIDER_ERROR = "provider_error"
    INVALID_REPORT = "invalid_report"


@dataclass(frozen=True)
class AgentBudgets:
    max_tool_calls: int
    max_llm_turns: int
    max_duration_seconds: float
    max_total_tokens: int
    max_context_tokens: int


class AgentObserver(Protocol):
    async def on_llm_turn(self, turn: AssistantTurn, *, duration_ms: int) -> None: ...
    async def on_tool_execution(self, execution: ToolExecution) -> None: ...


@dataclass
class AgentResult:
    draft: ReportDraft | None
    stop_reason: str
    failure: str | None = None
    usage: TokenUsage = field(default_factory=TokenUsage)
    llm_turns: int = 0
    tool_calls: int = 0
    models: list[str] = field(default_factory=list)


class InvestigationAgent:
    def __init__(
        self,
        provider: LLMProvider,
        settings: GenerationSettings,
        registry: ToolRegistry,
        budgets: AgentBudgets,
        *,
        observer: AgentObserver,
        is_cancelled: Callable[[], Awaitable[bool]],
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._provider = provider
        self._settings = settings
        self._registry = registry
        self._budgets = budgets
        self._observer = observer
        self._is_cancelled = is_cancelled
        self._monotonic = monotonic

    def _budget_reason(
        self, result: AgentResult, elapsed: float, last_prompt_tokens: int
    ) -> str | None:
        b = self._budgets
        if result.tool_calls >= b.max_tool_calls:
            return StopCode.TOOL_CALLS
        if result.llm_turns >= b.max_llm_turns - 1:
            return StopCode.TURNS
        if elapsed >= b.max_duration_seconds * _DURATION_SOFT_LIMIT:
            return StopCode.DURATION
        if result.usage.total_tokens >= b.max_total_tokens * _TOKEN_SOFT_LIMIT:
            return StopCode.TOKENS
        if last_prompt_tokens >= b.max_context_tokens * _CONTEXT_SOFT_LIMIT:
            return StopCode.CONTEXT
        return None

    async def run(self, briefing: str, context: ToolContext) -> AgentResult:
        conversation = self._provider.start_conversation(
            system=SYSTEM_PROMPT,
            tools=self._registry.specs(),
            response_schema=strict_json_schema(ReportDraft),
            response_schema_name=REPORT_SCHEMA_NAME,
            settings=self._settings,
        )
        conversation.add_user_message(briefing)
        try:
            return await self._loop(conversation, context)
        finally:
            await conversation.aclose()

    async def _loop(self, conversation: LLMConversation, context: ToolContext) -> AgentResult:
        result = AgentResult(draft=None, stop_reason=StopCode.COMPLETED)
        started = self._monotonic()
        finalize: str | None = None
        repairs = 0
        last_prompt_tokens = 0

        while True:
            if await self._is_cancelled():
                result.stop_reason = StopCode.CANCELLED
                return result
            elapsed = self._monotonic() - started
            finalize = finalize or self._budget_reason(result, elapsed, last_prompt_tokens)
            remaining = self._budgets.max_duration_seconds - elapsed
            if finalize is None:
                timeout = remaining
            elif finalize == StopCode.DURATION and remaining <= 0:
                timeout = _FINAL_TURN_GRACE_SECONDS  # one last chance to write the report
            else:
                timeout = max(remaining, _FINAL_TURN_GRACE_SECONDS)
            if result.llm_turns >= self._budgets.max_llm_turns + _MAX_REPAIRS:
                return self._fail(
                    result,
                    StopCode.TURNS,
                    "the model did not produce a report within the turn budget",
                )

            turn_started = self._monotonic()
            try:
                turn = await asyncio.wait_for(
                    conversation.generate(allow_tools=finalize is None), timeout=timeout
                )
            except TimeoutError:
                if finalize is None:
                    finalize = StopCode.DURATION
                    continue
                return self._fail(
                    result, StopCode.DURATION, "the model did not answer within the time budget"
                )
            except LLMError as exc:
                return self._fail(result, StopCode.PROVIDER_ERROR, exc.message)

            result.llm_turns += 1
            result.usage = result.usage + turn.usage
            last_prompt_tokens = turn.usage.prompt_tokens
            if turn.model not in result.models:
                result.models.append(turn.model)
            await self._observer.on_llm_turn(
                turn, duration_ms=int((self._monotonic() - turn_started) * 1000)
            )

            if turn.stop_reason is StopReason.REFUSAL:
                return self._fail(
                    result,
                    StopCode.REFUSAL,
                    turn.refusal_detail or "the model declined the request",
                )

            if turn.tool_calls:
                executions: list[ToolExecution] = []
                for call in turn.tool_calls:
                    if finalize is not None or result.tool_calls >= self._budgets.max_tool_calls:
                        execution = ToolExecution(
                            call=call,
                            status=StepStatus.REJECTED,
                            content='{"error":"tool budget exhausted; write the final report"}',
                            summary="rejected: tool budget exhausted",
                            error="tool budget exhausted",
                            duration_ms=0,
                        )
                    else:
                        execution = await self._registry.execute(call, context)
                        result.tool_calls += 1
                    await self._observer.on_tool_execution(execution)
                    executions.append(execution)
                if finalize is None:
                    elapsed = self._monotonic() - started
                    finalize = self._budget_reason(result, elapsed, last_prompt_tokens)
                conversation.add_tool_results(
                    [ToolResultMessage(e.call.id, e.content, e.is_error) for e in executions],
                    note=budget_notice(finalize) if finalize else None,
                )
                continue

            try:
                result.draft = ReportDraft.model_validate_json(turn.text)
            except ValidationError as exc:
                if repairs >= _MAX_REPAIRS:
                    return self._fail(
                        result,
                        StopCode.INVALID_REPORT,
                        "the model's report did not match the schema",
                    )
                repairs += 1
                finalize = finalize or StopCode.COMPLETED
                problem = (
                    "truncated output"
                    if turn.stop_reason is StopReason.MAX_TOKENS
                    else _short_error(exc)
                )
                conversation.add_user_message(repair_notice(problem))
                continue
            result.stop_reason = (
                finalize if finalize and finalize != StopCode.COMPLETED else StopCode.COMPLETED
            )
            return result

    @staticmethod
    def _fail(result: AgentResult, code: str, message: str) -> AgentResult:
        result.stop_reason = code
        result.failure = message
        return result


def _short_error(exc: ValidationError) -> str:
    errors = exc.errors(include_input=False, include_url=False)[:3]
    return "; ".join(f"{'.'.join(map(str, e['loc'])) or 'reply'}: {e['msg']}" for e in errors)
