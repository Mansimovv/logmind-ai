"""The chat agent loop: a conversational reply that may use the log tools along the way, under
a tool-call and wall-clock budget."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field

from pydantic import BaseModel, ValidationError

from app.ai.prompts.chat import CHAT_SYSTEM_PROMPT
from app.ai.prompts.investigator import budget_notice
from app.ai.providers.base import (
    GenerationSettings,
    ImageInput,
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
from app.models.enums import StepStatus

REPLY_SCHEMA_NAME = "chat_reply"
_FINAL_TURN_GRACE_SECONDS = 60.0
_EXTRA_TURNS = 3  # turns allowed beyond one per tool call


class ChatReply(BaseModel):
    reply: str


@dataclass
class ChatResult:
    reply: str | None = None
    failure: str | None = None
    usage: TokenUsage = field(default_factory=TokenUsage)
    llm_turns: int = 0
    tool_calls: int = 0
    model: str | None = None


class ChatAgent:
    def __init__(
        self,
        provider: LLMProvider,
        settings: GenerationSettings,
        registry: ToolRegistry,
        *,
        max_tool_calls: int,
        max_duration_seconds: float,
        on_tool: Callable[[ToolExecution], Awaitable[None]],
    ) -> None:
        self._provider = provider
        self._settings = settings
        self._registry = registry
        self._max_tool_calls = max_tool_calls
        self._max_duration_seconds = max_duration_seconds
        self._on_tool = on_tool

    async def run(
        self, briefing: str, context: ToolContext | None, images: Sequence[ImageInput] = ()
    ) -> ChatResult:
        """`context` is None when there is nothing to query (the registry is then empty)."""
        conversation = self._provider.start_conversation(
            system=CHAT_SYSTEM_PROMPT,
            tools=self._registry.specs(),
            response_schema=strict_json_schema(ChatReply),
            response_schema_name=REPLY_SCHEMA_NAME,
            settings=self._settings,
        )
        conversation.add_user_message(briefing, images)
        try:
            return await self._loop(conversation, context)
        finally:
            await conversation.aclose()

    async def _loop(self, conversation: LLMConversation, context: ToolContext | None) -> ChatResult:
        result = ChatResult()
        started = time.monotonic()
        while result.llm_turns < self._max_tool_calls + _EXTRA_TURNS:
            remaining = self._max_duration_seconds - (time.monotonic() - started)
            exhausted = result.tool_calls >= self._max_tool_calls or remaining <= 0
            try:
                turn = await asyncio.wait_for(
                    conversation.generate(allow_tools=not exhausted),
                    timeout=max(remaining, _FINAL_TURN_GRACE_SECONDS),
                )
            except TimeoutError:
                result.failure = "the model did not answer within the time budget"
                return result
            except LLMError as exc:
                result.failure = exc.message
                return result
            result.llm_turns += 1
            result.usage = result.usage + turn.usage
            result.model = turn.model
            if turn.stop_reason is StopReason.REFUSAL:
                result.failure = turn.refusal_detail or "the model declined the request"
                return result

            if turn.tool_calls:
                executions: list[ToolExecution] = []
                for call in turn.tool_calls:
                    if context is None or exhausted or result.tool_calls >= self._max_tool_calls:
                        execution = ToolExecution(
                            call=call,
                            status=StepStatus.REJECTED,
                            content='{"error":"tool budget exhausted; answer now"}',
                            summary="rejected: tool budget exhausted",
                            error="tool budget exhausted",
                            duration_ms=0,
                        )
                    else:
                        execution = await self._registry.execute(call, context)
                        result.tool_calls += 1
                        await self._on_tool(execution)
                    executions.append(execution)
                over = result.tool_calls >= self._max_tool_calls
                conversation.add_tool_results(
                    [ToolResultMessage(e.call.id, e.content, e.is_error) for e in executions],
                    note=budget_notice("tool calls") if over else None,
                )
                continue

            try:
                result.reply = ChatReply.model_validate_json(turn.text).reply
            except ValidationError:
                result.reply = turn.text  # a plain-text answer is still an answer
            if not result.reply.strip():
                result.reply, result.failure = None, "the model returned an empty reply"
            return result
        result.failure = "the model did not finish within the turn budget"
        return result
