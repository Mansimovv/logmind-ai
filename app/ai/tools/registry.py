"""Tool registration and safe execution. Every argument set is validated against the tool's
Pydantic model before anything runs; every failure becomes a message the model can act on."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ValidationError

from app.ai.providers.base import ToolCall, ToolSpec
from app.ai.providers.schema import tool_input_schema
from app.ai.tools.context import ToolContext, ToolInputError
from app.core.redaction import default_redactor
from app.integrations.errors import IntegrationError
from app.integrations.loki.logql import LogQLValidationError
from app.models.enums import StepStatus

logger = logging.getLogger(__name__)
_MAX_SHRINK_ROUNDS = 40
_SUMMARY_CHARS = 300


@dataclass(frozen=True)
class ToolOutput:
    data: dict[str, Any]
    summary: str


Handler = Callable[[ToolContext, Any], Awaitable[ToolOutput]]


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    args_model: type[BaseModel]
    handler: Handler

    def spec(self) -> ToolSpec:
        return ToolSpec(self.name, self.description, tool_input_schema(self.args_model))


@dataclass(frozen=True)
class ToolExecution:
    call: ToolCall
    status: StepStatus
    content: str
    summary: str
    error: str | None
    duration_ms: int

    @property
    def is_error(self) -> bool:
        return self.status is not StepStatus.OK


def _longest_list(node: Any) -> list[Any] | None:
    best: list[Any] | None = None
    best_size = 0
    stack = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            stack.extend(current.values())
        elif isinstance(current, list):
            size = len(json.dumps(current, default=str))
            if len(current) > 1 and size > best_size:
                best, best_size = current, size
            stack.extend(current)
    return best


def fit_to_budget(data: dict[str, Any], max_chars: int) -> str:
    """Serialize `data`, halving its largest lists until it fits. Results stay valid JSON."""
    text = json.dumps(data, default=str, ensure_ascii=False, separators=(",", ":"))
    rounds = 0
    while len(text) > max_chars and rounds < _MAX_SHRINK_ROUNDS:
        target = _longest_list(data)
        if target is None:
            break
        del target[max(1, len(target) // 2) :]
        data["truncated"] = "some lists were shortened to fit the result size budget"
        text = json.dumps(data, default=str, ensure_ascii=False, separators=(",", ":"))
        rounds += 1
    if len(text) > max_chars:
        text = json.dumps({"truncated_result": text[: max_chars - 100]}, ensure_ascii=False)
    return text


def _validation_message(exc: ValidationError) -> str:
    problems = []
    for error in exc.errors(include_input=False, include_url=False)[:8]:
        location = ".".join(str(part) for part in error["loc"]) or "arguments"
        problems.append(f"{location}: {error['msg']}")
    return "invalid arguments: " + "; ".join(problems)


class ToolRegistry:
    def __init__(self, tools: list[Tool], *, max_result_chars: int) -> None:
        self._tools = {tool.name: tool for tool in tools}
        self._max_result_chars = max_result_chars

    @property
    def names(self) -> list[str]:
        return sorted(self._tools)

    def specs(self) -> list[ToolSpec]:
        return [tool.spec() for tool in self._tools.values()]

    async def execute(self, call: ToolCall, context: ToolContext) -> ToolExecution:
        started = time.monotonic()

        def finish(
            status: StepStatus, payload: dict[str, Any], summary: str, error: str | None = None
        ) -> ToolExecution:
            return ToolExecution(
                call=call,
                status=status,
                content=fit_to_budget(payload, self._max_result_chars),
                summary=default_redactor.redact(summary)[:_SUMMARY_CHARS],
                error=error,
                duration_ms=int((time.monotonic() - started) * 1000),
            )

        tool = self._tools.get(call.name)
        if tool is None:
            message = f"unknown tool '{call.name[:64]}'; available tools: {', '.join(self.names)}"
            return finish(StepStatus.REJECTED, {"error": message}, message, message)
        if call.arguments is None:
            message = f"invalid arguments: {call.arguments_error or 'missing'}"
            return finish(StepStatus.REJECTED, {"error": message}, message, message)
        try:
            args = tool.args_model.model_validate(call.arguments)
        except ValidationError as exc:
            message = _validation_message(exc)
            return finish(StepStatus.REJECTED, {"error": message}, message, message)

        context.current_tool = tool.name
        try:
            output = await tool.handler(context, args)
        except (ToolInputError, LogQLValidationError) as exc:
            message = str(exc)
            return finish(StepStatus.REJECTED, {"error": message}, message, message)
        except IntegrationError as exc:
            message = default_redactor.redact(exc.message)
            hint = " (transient; retrying later may succeed)" if exc.retryable else ""
            return finish(StepStatus.ERROR, {"error": f"{message}{hint}"}, message, message)
        except Exception:
            logger.exception("tool %s failed unexpectedly", tool.name)
            message = "internal error while running the tool; try a different approach"
            return finish(StepStatus.ERROR, {"error": message}, message, message)
        return finish(StepStatus.OK, output.data, output.summary)
